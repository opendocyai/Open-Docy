# -*- coding: utf-8 -*-
# @Time    : 2025/11/10 14:58
# @Author  : yanjia
# @File    : custom_node.py
# @Desc    : None
import ast
import importlib.util
import sys
from copy import deepcopy
from typing import Any, Dict, List

from fastapi import HTTPException, status

from loguru import logger

from docy.bases.base_manager import BaseManager
from docy import const
from docy.models.tb_agent import CustomNode
from docy.schema.custom_node import (
    CreateCustomComponent,
    Input,
    Output,
    Variable,
    VariableSchema,
)
from docy.crud import custom_node_dao

LOG = logger.bind(module="custom_node")


def redact_custom_node_extra(extra: Any) -> Dict[str, Any]:
    """Return a copy of ``extra`` with custom-node variable values blanked.

    ``extra`` is built from the parsed code and can contain a ``variables``
    list (top level or nested). Only ``value`` is a user-entered secret; keep
    ``name`` / ``required`` so the editor can still render the fields.
    """
    def scrub(value: Any) -> Any:
        if isinstance(value, dict):
            result = {}
            for key, child in value.items():
                if key == "variables" and isinstance(child, list):
                    result[key] = [scrub_variable(item) for item in child]
                else:
                    result[key] = scrub(child)
            return result
        if isinstance(value, list):
            return [scrub(item) for item in value]
        return value

    def scrub_variable(item: Any) -> Any:
        if isinstance(item, dict):
            cleaned = scrub(item)
            if isinstance(cleaned, dict) and "value" in cleaned:
                cleaned["value"] = None
            return cleaned
        return scrub(item)

    if not isinstance(extra, dict):
        return {}
    return scrub(extra)


_SAFE_MODEL_CONSTRUCTORS = {"Input": Input, "Output": Output, "Variable": Variable}
_SCHEMA_MODULE_NAMES = frozenset({"docy.schema.custom_node", "schema.custom_node"})
_CLASS_METADATA_FIELDS = frozenset(
    {"name", "display_name", "description", "variables", "inputs", "output"}
)
_MAX_LITERAL_DEPTH = 100


class _UnsupportedCode(ValueError):
    """Node metadata uses an expression that cannot be evaluated statically."""


def _safe_unparse(node: ast.AST) -> str:
    try:
        return ast.unparse(node)[:160]
    except Exception:
        return type(node).__name__


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _dotted_name(node.value)
        return f"{base}.{node.attr}" if base else None
    return None


_PROPERTY_DECORATOR_NAMES = frozenset(
    {"property", "cached_property", "functools.cached_property"}
)


def _is_property_decorated(stmt: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """property/cached_property and their setters are descriptors, not methods."""
    for decorator in stmt.decorator_list:
        name = _dotted_name(decorator)
        if name in _PROPERTY_DECORATOR_NAMES:
            return True
        if name and name.rsplit(".", 1)[-1] in {"setter", "getter", "deleter"}:
            return True
    return False


def _collect_import_aliases(tree: ast.Module) -> tuple[dict[str, type], set[str]]:
    """Map local aliases of ``docy.schema.custom_node`` models to the models."""
    model_aliases: dict[str, type] = {}
    module_aliases: set[str] = set()
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.ImportFrom)
            and not stmt.level
            and stmt.module in _SCHEMA_MODULE_NAMES
        ):
            for alias in stmt.names:
                if alias.name == "*":
                    model_aliases.update(_SAFE_MODEL_CONSTRUCTORS)
                elif alias.name in _SAFE_MODEL_CONSTRUCTORS:
                    model_aliases[alias.asname or alias.name] = _SAFE_MODEL_CONSTRUCTORS[alias.name]
        elif (
            isinstance(stmt, ast.ImportFrom)
            and not stmt.level
            and stmt.module in {"schema", "docy"}
        ):
            for alias in stmt.names:
                if alias.name == "custom_node":
                    module_aliases.add(alias.asname or "custom_node")
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.name in _SCHEMA_MODULE_NAMES:
                    module_aliases.add(alias.asname or alias.name.split(".", 1)[0])
    return model_aliases, module_aliases


def _resolve_constructor(
    func: ast.AST,
    model_aliases: dict[str, type],
    module_aliases: set[str],
    local_classes: set[str],
):
    """Return Input/Output/Variable for a safe constructor call, else None."""
    if isinstance(func, ast.Name):
        if func.id in model_aliases:
            return model_aliases[func.id]
        if func.id in _SAFE_MODEL_CONSTRUCTORS and func.id not in local_classes:
            return _SAFE_MODEL_CONSTRUCTORS[func.id]
        return None
    dotted = _dotted_name(func)
    if not dotted:
        return None
    parts = dotted.split(".")
    if parts[-1] not in _SAFE_MODEL_CONSTRUCTORS:
        return None
    prefix = ".".join(parts[:-1])
    if prefix in _SCHEMA_MODULE_NAMES or prefix in module_aliases:
        return _SAFE_MODEL_CONSTRUCTORS[parts[-1]]
    if len(parts) >= 3 and parts[-2] == "custom_node" and parts[0] in module_aliases:
        return _SAFE_MODEL_CONSTRUCTORS[parts[-1]]
    return None


def _json_safe(value: Any) -> Any:
    """Convert evaluated metadata to JSON-friendly data (DB ``extra`` is JSON)."""
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise _UnsupportedCode(f"unsupported value type: {type(value).__name__}")


def _eval_literal(
    node: ast.AST,
    env: dict[str, Any],
    model_aliases: dict[str, type],
    module_aliases: set[str],
    local_classes: set[str],
    depth: int = 0,
) -> Any:
    """Evaluate only literals, module constants and the three schema models.

    Nothing from the user's code is imported or executed. Calls are limited to
    ``Input`` / ``Output`` / ``Variable`` (pydantic validation only) and a
    small set of pure builtins.
    """
    if depth > _MAX_LITERAL_DEPTH:
        raise _UnsupportedCode("expression is nested too deeply")

    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bytes, complex)):
            raise _UnsupportedCode(f"unsupported literal type: {type(node.value).__name__}")
        return node.value

    if isinstance(node, ast.List):
        return [
            _eval_literal(item, env, model_aliases, module_aliases, local_classes, depth + 1)
            for item in node.elts
        ]
    if isinstance(node, ast.Tuple):
        return tuple(
            _eval_literal(item, env, model_aliases, module_aliases, local_classes, depth + 1)
            for item in node.elts
        )
    if isinstance(node, ast.Set):
        return [
            _eval_literal(item, env, model_aliases, module_aliases, local_classes, depth + 1)
            for item in node.elts
        ]
    if isinstance(node, ast.Dict):
        result: dict[Any, Any] = {}
        for key_node, value_node in zip(node.keys, node.values):
            if key_node is None:
                raise _UnsupportedCode("dict unpacking is not supported")
            key = _eval_literal(
                key_node, env, model_aliases, module_aliases, local_classes, depth + 1
            )
            try:
                hash(key)
            except TypeError as exc:
                raise _UnsupportedCode("dict keys must be hashable literals") from exc
            result[key] = _eval_literal(
                value_node, env, model_aliases, module_aliases, local_classes, depth + 1
            )
        return result

    if isinstance(node, ast.UnaryOp):
        value = _eval_literal(
            node.operand, env, model_aliases, module_aliases, local_classes, depth + 1
        )
        try:
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            if isinstance(node.op, ast.Not):
                return not value
            if isinstance(node.op, ast.Invert):
                return ~value
        except TypeError as exc:
            raise _UnsupportedCode(f"invalid unary expression: {exc}") from exc
        raise _UnsupportedCode(f"unsupported unary operator: {type(node.op).__name__}")

    if isinstance(node, ast.BinOp):
        left = _eval_literal(
            node.left, env, model_aliases, module_aliases, local_classes, depth + 1
        )
        right = _eval_literal(
            node.right, env, model_aliases, module_aliases, local_classes, depth + 1
        )
        try:
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
        except (TypeError, ZeroDivisionError) as exc:
            raise _UnsupportedCode(f"invalid binary expression: {exc}") from exc
        raise _UnsupportedCode(f"unsupported binary operator: {type(node.op).__name__}")

    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for value in node.values:
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                parts.append(value.value)
            elif (
                isinstance(value, ast.FormattedValue)
                and value.conversion == -1
                and value.format_spec is None
            ):
                parts.append(
                    str(
                        _eval_literal(
                            value.value,
                            env,
                            model_aliases,
                            module_aliases,
                            local_classes,
                            depth + 1,
                        )
                    )
                )
            else:
                raise _UnsupportedCode("only simple f-strings are supported")
        return "".join(parts)

    if isinstance(node, ast.Name):
        if node.id in env:
            return env[node.id]
        raise _UnsupportedCode(f"'{node.id}' is not a literal constant")

    if isinstance(node, ast.Call):
        constructor = _resolve_constructor(
            node.func, model_aliases, module_aliases, local_classes
        )
        args: list[Any] = []
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                expanded = _eval_literal(
                    arg.value, env, model_aliases, module_aliases, local_classes, depth + 1
                )
                if not isinstance(expanded, (list, tuple)):
                    raise _UnsupportedCode("* arguments must be a literal list or tuple")
                args.extend(expanded)
            else:
                args.append(
                    _eval_literal(
                        arg, env, model_aliases, module_aliases, local_classes, depth + 1
                    )
                )
        kwargs: dict[str, Any] = {}
        for keyword in node.keywords:
            if keyword.arg is None:
                expanded = _eval_literal(
                    keyword.value, env, model_aliases, module_aliases, local_classes, depth + 1
                )
                if not isinstance(expanded, dict):
                    raise _UnsupportedCode("** arguments must be a literal dict")
                for key, value in expanded.items():
                    if not isinstance(key, str):
                        raise _UnsupportedCode("** argument keys must be strings")
                    kwargs[key] = value
            else:
                kwargs[keyword.arg] = _eval_literal(
                    keyword.value, env, model_aliases, module_aliases, local_classes, depth + 1
                )
        if constructor is not None:
            try:
                return constructor(*args, **kwargs).model_dump()
            except Exception as exc:
                raise _UnsupportedCode(
                    f"invalid {constructor.__name__} definition: {exc}"
                ) from exc
        if isinstance(node.func, ast.Name) and node.func.id not in local_classes:
            builtin = {
                "dict": dict,
                "list": list,
                "tuple": tuple,
                "set": set,
                "str": str,
                "int": int,
                "float": float,
                "bool": bool,
            }.get(node.func.id)
            if builtin is not None:
                try:
                    return builtin(*args, **kwargs)
                except Exception as exc:
                    raise _UnsupportedCode(
                        f"invalid {node.func.id} definition: {exc}"
                    ) from exc
        raise _UnsupportedCode(f"unsupported call: {_safe_unparse(node.func)}")

    raise _UnsupportedCode(f"unsupported expression: {_safe_unparse(node)}")


def _module_literal_env(
    tree: ast.Module,
    model_aliases: dict[str, type],
    module_aliases: set[str],
    local_classes: set[str],
) -> dict[str, Any]:
    env: dict[str, Any] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            try:
                value = _eval_literal(
                    stmt.value, env, model_aliases, module_aliases, local_classes
                )
            except _UnsupportedCode:
                continue
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    env[target.id] = value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            try:
                env[stmt.target.id] = _eval_literal(
                    stmt.value, env, model_aliases, module_aliases, local_classes
                )
            except _UnsupportedCode:
                pass
    return env


def _class_attributes(
    class_node: ast.ClassDef,
    base_env: dict[str, Any],
    model_aliases: dict[str, type],
    module_aliases: set[str],
    local_classes: set[str],
) -> tuple[dict[str, Any], set[str], set[str], list[tuple[str, str]]]:
    env = dict(base_env)
    attrs: dict[str, Any] = {}
    methods: set[str] = set()
    async_methods: set[str] = set()
    skipped_metadata: list[tuple[str, str]] = []

    for stmt in class_node.body:
        if isinstance(stmt, ast.FunctionDef):
            if _is_property_decorated(stmt):
                continue
            methods.add(stmt.name)
        elif isinstance(stmt, ast.AsyncFunctionDef):
            if _is_property_decorated(stmt):
                continue
            methods.add(stmt.name)
            async_methods.add(stmt.name)
        elif isinstance(stmt, ast.Assign):
            targets = [target.id for target in stmt.targets if isinstance(target, ast.Name)]
            if isinstance(stmt.value, ast.Lambda):
                methods.update(targets)
                continue
            try:
                value = _eval_literal(
                    stmt.value, env, model_aliases, module_aliases, local_classes
                )
            except _UnsupportedCode as exc:
                for target in targets:
                    if target in _CLASS_METADATA_FIELDS:
                        skipped_metadata.append((target, str(exc)))
                continue
            for target in targets:
                attrs[target] = value
                env[target] = value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            target = stmt.target.id
            if isinstance(stmt.value, ast.Lambda):
                methods.add(target)
                continue
            try:
                value = _eval_literal(
                    stmt.value, env, model_aliases, module_aliases, local_classes
                )
            except _UnsupportedCode as exc:
                if target in _CLASS_METADATA_FIELDS:
                    skipped_metadata.append((target, str(exc)))
                continue
            attrs[target] = value
            env[target] = value

    return attrs, methods, async_methods, skipped_metadata


def _extract_component_class(
    tree: ast.Module,
    model_aliases: dict[str, type],
    module_aliases: set[str],
) -> Dict[str, Any]:
    local_classes = {
        stmt.name for stmt in tree.body if isinstance(stmt, ast.ClassDef)
    }
    if not local_classes:
        raise Exception("No classes have been defined")

    base_env = _module_literal_env(tree, model_aliases, module_aliases, local_classes)
    first_metadata_error: tuple[str, str] | None = None

    for class_node in tree.body:
        if not isinstance(class_node, ast.ClassDef):
            continue
        attrs, methods, async_methods, skipped = _class_attributes(
            class_node, base_env, model_aliases, module_aliases, local_classes
        )
        if skipped and first_metadata_error is None:
            first_metadata_error = skipped[0]

        output = attrs.get("output")
        inputs = attrs.get("inputs")
        if output is None or inputs is None:
            continue
        if not isinstance(output, dict):
            if first_metadata_error is None:
                first_metadata_error = ("output", "output must be an Output(...) definition")
            continue
        if not isinstance(inputs, (list, tuple)):
            if first_metadata_error is None:
                first_metadata_error = ("inputs", "inputs must be a list of Input(...) definitions")
            continue
        method = output.get("method")
        if not isinstance(method, str) or method not in methods:
            continue

        if skipped:
            attr, reason = skipped[0]
            raise Exception(f"Unable to evaluate class attribute '{attr}': {reason}")

        if async_methods:
            name = min(async_methods)
            raise Exception(
                f"Asynchronous functions '{name}' are not supported for the time being, "
                f"use 'def {name}' instead."
            )

        inputs = list(inputs)
        for item in inputs:
            if not isinstance(item, dict):
                raise Exception("The 'inputs' field must contain Input(...) definitions.")
            if item.get("socket") not in const.CUSTOM_NODE_SUPPORT_SOCKETS:
                raise Exception(
                    f"The 'socket' field of '{item.get('socket')}' is not supported. \n"
                    f"Support value: {const.CUSTOM_NODE_SUPPORT_SOCKETS}"
                )
            if item.get("multipleConnections") not in [True, False]:
                raise Exception(
                    f"The 'multipleConnections' field of '{item.get('name')}' is not supported. \n"
                    f"Support value: [True, False]"
                )
        if output.get("socket") not in const.CUSTOM_NODE_SUPPORT_SOCKETS:
            raise Exception(
                f"The 'socket' field of '{output.get('socket')}' is not supported. \n"
                f"Support value: {const.CUSTOM_NODE_SUPPORT_SOCKETS}"
            )

        names = [item.get("name") for item in inputs]
        if len(set(names)) < len(names):
            raise Exception(
                f"There is data with duplicate value of 'name' in 'inputs': {set(names)}"
            )

        class_vars: Dict[str, Any] = {"class_name": class_node.name}
        for attr_name, attr_value in attrs.items():
            if attr_name.startswith("_"):
                continue
            class_vars[attr_name] = _json_safe(attr_value)
        return class_vars

    if first_metadata_error is not None:
        attr, reason = first_metadata_error
        raise Exception(f"Unable to evaluate class attribute '{attr}': {reason}")
    raise Exception(
        "No valid custom component class was found. Define a class with literal "
        "'inputs' and 'output' attributes."
    )


def _ensure_importable(name: str) -> None:
    """Check a module exists without importing/executing it."""
    if name in sys.modules:
        return
    spec = None
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, AttributeError, ValueError):
        spec = None
    if spec is not None:
        return
    parent = name.split(".", 1)[0]
    if parent != name:
        try:
            if parent in sys.modules or importlib.util.find_spec(parent) is not None:
                return
        except (ImportError, AttributeError, ValueError):
            pass
    raise ModuleNotFoundError(f"No module named '{name}'", name=name)


def _validate_imported_names(stmt: ast.ImportFrom) -> None:
    """Check ``from module import name`` when the module is already loaded."""
    module = sys.modules.get(stmt.module) if stmt.module else None
    if module is None:
        return
    for alias in stmt.names:
        if alias.name == "*":
            continue
        if alias.name in vars(module):
            continue
        try:
            if importlib.util.find_spec(f"{stmt.module}.{alias.name}") is not None:
                continue
        except (ImportError, AttributeError, ValueError):
            pass
        raise ImportError(
            f"cannot import name '{alias.name}' from '{stmt.module}'"
        )


def _validate_top_level_imports(tree: ast.Module) -> None:
    """Match the old exec-time behavior for missing modules, without executing."""
    for stmt in tree.body:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                _ensure_importable(alias.name)
        elif isinstance(stmt, ast.ImportFrom):
            if stmt.level:
                raise ImportError("attempted relative import with no known parent package")
            if stmt.module in _SCHEMA_MODULE_NAMES:
                # Resolved to this edition's schema models by
                # _collect_import_aliases; the import path itself may differ
                # between the online and open-source editions.
                _validate_imported_names(stmt)  # no-op unless already loaded
                continue
            if stmt.module:
                _ensure_importable(stmt.module)
                _validate_imported_names(stmt)


class CustomNodeManager(BaseManager):

    model = CustomNode
    dao = custom_node_dao

    async def get_custom_node_by_filter(self, **kwargs) -> CustomNode:
        return await self.dao.select_model_by_column(self.db, is_delete=False, **kwargs)

    async def get_custom_node(self, node_id: str, agent_id: str) -> CustomNode:
        return await self.dao.select_model_by_column(self.db, is_delete=False, node_id=node_id, agent_id=agent_id)

    async def get_custom_node_list_by_filter(self, **kwargs) -> List[CustomNode]:
        return await self.dao.select_models(self.db, is_delete=False, **kwargs)

    @staticmethod
    async def check_syntax(code: str):
        """
        Return (valid or not, error info, AST tree).
        """
        try:
            return ast.parse(code)
        except Exception as exc:
            # Never return a traceback: it leaks local paths and internals.
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc

    @staticmethod
    async def validate_imports_and_extract_class_vars(code_str: str, ast_result) -> Dict[str, Any]:
        """Statically validate imports and extract class metadata.

        ``code_str`` comes from the node editor and, after an import, from an
        untrusted .docy package. It is **never executed**: top-level imports
        are only resolved (never imported), class attributes are evaluated from
        literals / module constants / the three schema models, and methods are
        inspected as AST nodes. The returned dict keeps the shape the frontend
        and ``save_or_update_node`` expect.
        """
        _validate_top_level_imports(ast_result)
        model_aliases, module_aliases = _collect_import_aliases(ast_result)
        return _extract_component_class(ast_result, model_aliases, module_aliases)

    async def delete_custom_nodes(self, custom_node_ids: List[str]):
        # Bulk logical-delete custom nodes
        return await self.dao.delete_model_by_column(
            self.db,
            allow_multiple=True,
            logical_deletion=True,
            deleted_flag_column="is_delete",
            deleted_at_column="delete_at",
            flush=True,
            is_delete=False,
            id__in=custom_node_ids
        )

    async def save_or_update_node(
            self,
            node: CreateCustomComponent,
            required_variables=None,
            code_result_variables=None
    ):
        """
        Save or update the custom node code.
        """
        if code_result_variables is None:
            code_result_variables = []
        else:
            # Never mutate the caller's dicts: they may be shared with extra.
            code_result_variables = deepcopy(code_result_variables)
        required_variable_dict = {r_variable.name: r_variable for r_variable in required_variables}
        update_variables = []
        if code_result_variables:
            for code_variable in code_result_variables:
                if required_variables:
                    for  r_variable in required_variables:
                        if r_variable.name == code_variable.get("name"):
                            code_variable.update(r_variable.model_dump())
                update_variables.append(code_variable)

        custom_node = await self.get_custom_node(node.node_id, node.agent_id)
        node.extra = redact_custom_node_extra(node.extra)
        if not custom_node:
            node.variables = [VariableSchema(**v) for v in update_variables]
            return await self.dao.create_model(self.db, node, flush=True)
        else:
            exists_variables = custom_node.variables
            if exists_variables:
                if update_variables:
                    for result_variable in update_variables:
                        for exists_variable in exists_variables:
                            if result_variable.get("name") == exists_variable.get("name"):
                                if not required_variables:
                                    result_variable.update(exists_variable)
                                else:
                                    if not required_variable_dict.get(result_variable.get("name")):
                                        result_variable.update(exists_variable)

            node.variables = [VariableSchema(**v) for v in update_variables]
            await self.dao.update_model(
                self.db,
                custom_node.id,
                node,
                flush=True
            )
            return custom_node

    async def add_custom_nodes(
            self,
            agent_id: str,
            custom_nodes: List[Dict],
            source_agent_id: str = None,
            market_id: str = None
    ):
        """
        Add custom nodes.

        Added according to the nodes in template_json.
        """
        for custom_node in custom_nodes:
            custom_node_instance = await self.get_custom_node_by_filter(
                node_id=custom_node["id"],
                agent_id=source_agent_id,
                market_id=None  # Unpublished node
            )  # Find the old custom node
            if custom_node_instance:
                # Handle the value fields in variables separately and set them
                # to empty
                new_variables = []
                if custom_node_instance.variables:
                    for variable in custom_node_instance.variables:
                        new_variable = deepcopy(variable)
                        if new_variable.get("value"):
                            new_variable["value"] = ""
                        new_variables.append(new_variable)

                await self.dao.create_model(self.db,
                    CreateCustomComponent(
                        node_id=custom_node["id"],
                        agent_id=agent_id,
                        code=custom_node_instance.code,
                        description=custom_node_instance.description,
                        display_name=custom_node_instance.display_name,
                        extra=redact_custom_node_extra(custom_node_instance.extra),
                        is_extract=custom_node_instance.is_extract,
                        name=custom_node_instance.name,
                        variables=new_variables,
                        market_id=market_id
                    ), flush=True
                )
