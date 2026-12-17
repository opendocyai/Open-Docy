"""P0-01/P0-02 regression tests for custom nodes.

P0-01: metadata extraction must never execute submitted code.
P0-02: user-entered variable values must never live in ``extra``.
"""
import ast
import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from docy.services.agent.custom_node import (
    CustomNodeManager,
    redact_custom_node_extra,
)

BASE_CODE = '''from docy.schema.custom_node import Input, Output, Variable


class CustomComponent:
    name = "CustomComponent"
    display_name = "Demo"
    description = "desc"
    variables = [Variable(name="OPENAI_KEY", required=True)]
    inputs = [
        Input(name="input", display_name="Input", socket="any", multipleConnections=False)
    ]
    output = Output(name="output", display_name="Output", socket="any", method="run")

    def run(self):
        return {"ok": True}
'''


def extract(code: str):
    tree = ast.parse(code)
    return asyncio.run(
        CustomNodeManager.validate_imports_and_extract_class_vars(code, tree)
    )


def test_extracts_generated_component_metadata():
    result = extract(BASE_CODE)

    assert result["class_name"] == "CustomComponent"
    assert result["name"] == "CustomComponent"
    assert result["display_name"] == "Demo"
    assert result["variables"] == [{"name": "OPENAI_KEY", "required": True}]
    assert result["inputs"][0]["socket"] == "any"
    assert result["output"]["method"] == "run"


def test_top_level_code_is_not_executed(tmp_path):
    marker = tmp_path / "executed.txt"
    code = f'open({str(marker)!r}, "w").write("executed")\n' + BASE_CODE

    result = extract(code)

    assert result["name"] == "CustomComponent"
    assert not marker.exists(), "top-level user code must never run"


def test_module_constants_and_alias_imports_are_supported():
    code = (
        'TITLE = "FromConstant"\n'
        + BASE_CODE.replace(
            "from docy.schema.custom_node import Input, Output, Variable",
            "from docy.schema.custom_node import Input as I, Output as O, Variable as V",
        )
        .replace("Input(", "I(")
        .replace("Output(", "O(")
        .replace("Variable(", "V(")
        .replace('display_name = "Demo"', "display_name = TITLE")
    )

    result = extract(code)

    assert result["display_name"] == "FromConstant"
    assert result["output"]["method"] == "run"


def test_documented_schema_import_path_is_supported():
    # The public helper page uses this path; the backend package is docy.schema,
    # so the static extractor resolves it without importing it.
    code = BASE_CODE.replace(
        "from docy.schema.custom_node import", "from schema.custom_node import"
    )

    assert extract(code)["output"]["method"] == "run"


def test_missing_import_is_rejected():
    with pytest.raises(ModuleNotFoundError):
        extract("import module_that_does_not_exist_xyz\n" + BASE_CODE)


def test_missing_imported_name_is_rejected():
    code = BASE_CODE.replace(
        "from docy.schema.custom_node import Input, Output, Variable",
        "from docy.schema.custom_node import Input, Output, Variable, DefinitelyMissing",
    )

    with pytest.raises(ImportError, match="DefinitelyMissing"):
        extract(code)


def test_async_method_is_rejected():
    code = BASE_CODE.replace("def run(self):", "async def run(self):")

    with pytest.raises(Exception, match="Asynchronous functions"):
        extract(code)


def test_property_is_not_treated_as_method():
    code = BASE_CODE.replace(
        "    def run(self):",
        "    @property\n    def run(self):",
    )

    with pytest.raises(Exception, match="No valid custom component class"):
        extract(code)


def test_lambda_assigned_method_is_supported():
    code = BASE_CODE.split("    def run(self):")[0] + (
        '    run = lambda self: {"ok": True}\n'
    )

    assert extract(code)["output"]["method"] == "run"


def test_non_literal_metadata_is_rejected_without_executing():
    code = 'import os\n' + BASE_CODE.replace(
        'name = "CustomComponent"', "name = os.getcwd()"
    )

    with pytest.raises(Exception, match="Unable to evaluate class attribute 'name'"):
        extract(code)


def test_syntax_error_does_not_leak_traceback():
    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(CustomNodeManager.check_syntax("class Broken(:\n    pass"))

    detail = str(exc_info.value.detail)
    assert "Traceback" not in detail
    assert "File " not in detail
    assert "SyntaxError" in detail


def test_redact_custom_node_extra_blanks_values():
    extra = {
        "variables": [
            {"name": "API_KEY", "value": "extra-secret", "required": True},
            {"name": "PLAIN", "required": False},
        ]
    }

    cleaned = redact_custom_node_extra(extra)

    assert cleaned["variables"][0]["value"] is None
    assert cleaned["variables"][1] == {"name": "PLAIN", "required": False}
    assert "extra-secret" not in json.dumps(cleaned)
    assert extra["variables"][0]["value"] == "extra-secret"


def test_redact_custom_node_extra_handles_nested_variables():
    extra = {
        "meta": {"variables": [{"name": "K", "value": "nested-secret"}]},
        "variables": [{"name": "V", "value": "top-secret"}],
    }

    cleaned = redact_custom_node_extra(extra)

    assert cleaned["meta"]["variables"][0]["value"] is None
    assert cleaned["variables"][0]["value"] is None
    assert "nested-secret" not in json.dumps(cleaned)
    assert "top-secret" not in json.dumps(cleaned)


def test_save_or_update_node_redacts_extra_but_keeps_variables(monkeypatch):
    from docy.schema.custom_node import CreateCustomComponent, VariableSchema

    captured = {}

    class FakeDao:
        async def create_model(self, db, node, flush=True):
            captured["node"] = node
            return node

    manager = CustomNodeManager(db=object(), request=None)
    manager.dao = FakeDao()

    async def no_node(self, node_id, agent_id):
        return None

    monkeypatch.setattr(CustomNodeManager, "get_custom_node", no_node)

    node = CreateCustomComponent(
        node_id="n1",
        agent_id="a1",
        name="CustomComponent",
        display_name="D",
        description="d",
        code="class C:\n    pass\n",
        extra={"variables": [{"name": "API_KEY", "value": None, "required": True}]},
        is_extract=False,
        variables=[],
    )
    variable = VariableSchema(name="API_KEY", value="top-secret", required=True)
    asyncio.run(
        manager.save_or_update_node(
            node,
            required_variables=[variable],
            code_result_variables=[{"name": "API_KEY", "required": True}],
        )
    )

    saved = captured["node"]
    assert saved.extra["variables"][0]["value"] is None
    assert saved.variables[0].value == "top-secret"


def test_add_custom_nodes_redacts_copied_extra(monkeypatch):
    captured = {}

    class FakeDao:
        async def create_model(self, db, node, flush=True):
            captured["node"] = node
            return node

    manager = CustomNodeManager(db=object(), request=None)
    manager.dao = FakeDao()

    async def source_node(self, **kwargs):
        return SimpleNamespace(
            code="class C:\n    pass\n",
            description="d",
            display_name="D",
            extra={
                "variables": [
                    {"name": "KEY", "value": "copy-secret", "required": True}
                ]
            },
            is_extract=False,
            name="C",
            variables=[
                {"name": "KEY", "value": "copy-secret", "required": True}
            ],
        )

    monkeypatch.setattr(CustomNodeManager, "get_custom_node_by_filter", source_node)

    asyncio.run(
        manager.add_custom_nodes(
            "agent-new", [{"id": "n1"}], source_agent_id="agent-src"
        )
    )

    saved = captured["node"]
    assert saved.extra["variables"][0]["value"] is None
    assert saved.variables[0].value == ""
