"""Agent package export/import (.docy zip archive).

The package is a self-contained zip that captures an agent at full fidelity:
the raw graph JSON (agent.json), custom node rows with secret values blanked
(custom_nodes.json), document template files and metadata (templates/<index>/),
every other storage file referenced from the graph or addition (files/<index>/)
and the logo/preview images (assets/). Importing rebuilds the agent in the
target user's personal workspace, uploading all files and remapping every
storage key reference.
"""
import asyncio
import copy
import io
import json
import re
import shutil
import tempfile
import zipfile
import zlib
from datetime import datetime, UTC
from pathlib import Path
from uuid import uuid4

from botocore.exceptions import (
    ClientError,
    ConnectionError as BotoConnectionError,
    HTTPClientError,
)
from loguru import logger
from sqlalchemy import update

from docy import const
import docy.exceptions.exception as E
from docy.bases.base_manager import BaseManager
from docy.core.storage_drivers import default_s3_client
from docy.crud import custom_node_dao, template_dao
from docy.forms.agent import AgentUpdateForm
from docy.models.tb_agent import Agent, AgentStatus, CustomNode
from docy.models.tb_common import FileUpload
from docy.models.tb_template import DocumentTemplate
from docy.models.tb_workspace import WorkspaceType
from docy.schema.custom_node import CreateCustomComponent, VariableSchema
from docy.services.agent.custom_node import (
    CustomNodeManager,
    redact_custom_node_extra,
)
from docy.services.agent import package_safety as PS
from docy.services.agent.manager import AgentManager
from docy.services.common.manager import CommonManager
from docy.services.template.manager import DocumentTemplateManager
from docy.services.workspace.manager import WorkspaceManager
from docy.utils.enums import DocumentTemplateStatusEnum, FileExtEnum, InnerModelEnum
from docy.utils.sql_query import async_retrieve_object
from docy.utils.topology.graph import GraphProcessor

LOG = logger.bind(module="agent_package")

FORMAT_VERSION = 1
# Whitelisted category segment: storage keys across the whole system use only
# the audit/default/template prefixes; tightening avoids misclassifying free
# text like default/xxx.pdf as a file key.
_STORAGE_KEY_RE = re.compile(r"^(default|audit|template|knowledge|compliance)/.+\.[A-Za-z0-9]{2,10}$")
_INVALID_FILENAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_SIMPLE_CATEGORY_RE = re.compile(r"^[A-Za-z0-9_\-]+$")

# Storage-side failures that mean "storage is not answering" as opposed to "the
# key does not exist". ClientError covers S3 service errors on upload (5xx /
# quota / permissions); OSError covers the local driver.
_STORAGE_ERRORS = (BotoConnectionError, HTTPClientError, ClientError, OSError)


def get_sample_dir() -> Path:
    """Default sample directory: shared by the CLI default export directory and the user init import directory"""
    return Path("sample")


def get_sample_package_path() -> Path:
    """Sample package imported at user init: <sample dir>/sample.docy"""
    return get_sample_dir() / "sample.docy"


def _sanitize_filename(name: str) -> str:
    return _INVALID_FILENAME_CHARS.sub("_", name).strip().strip(".") or "agent"


def _ext_of_key(key: str) -> str:
    suffix = Path(key).suffix
    return suffix if suffix else ".bin"


def _template_upload_name(name: str, ext: str) -> str:
    """Upload name with the declared extension forced (template names may end like "v1.2")."""
    suffix = f".{ext.lower()}"
    return name if name.lower().endswith(suffix) else name + suffix


def _category_of_key(key: str) -> str:
    category = key.split("/", 1)[0]
    return category if _SIMPLE_CATEGORY_RE.match(category) else "default"


async def _download_or_raise(key: str) -> bytes:
    try:
        data = await asyncio.to_thread(
            default_s3_client.download_file_to_stream, key, raise_on_error=True
        )
    except FileNotFoundError:
        # Local driver: missing key. Same meaning as S3's ClientError -> None.
        data = None
    except _STORAGE_ERRORS as exc:
        raise E.AgentPackageStorageUnavailable() from exc
    if data is None:
        raise E.RequestError(f"Storage file missing for key: {key}")
    return data


async def _try_download(key: str) -> bytes | None:
    """Probe download; returns None when the key does not point to a real file.

    A storage outage is not a missing file: transport errors propagate so the
    export fails with a storage error instead of silently dropping the file.
    """
    try:
        return await asyncio.to_thread(
            default_s3_client.download_file_to_stream, key, raise_on_error=True
        )
    except FileNotFoundError:
        return None
    except _STORAGE_ERRORS as exc:
        raise E.AgentPackageStorageUnavailable() from exc


MAX_ZIP_ENTRIES = 10_000
MAX_CENTRAL_DIRECTORY_BYTES = 4 * 1024 * 1024
MAX_ZIP_TOTAL_UNCOMPRESSED = 1024 * 1024 * 1024
MAX_ZIP_SINGLE_FILE = 200 * 1024 * 1024
ZIP_RATIO_BOMB_SIZE = 10 * 1024 * 1024
ZIP_MAX_COMPRESSION_RATIO = 100
IMPORT_TIMEOUT_SECONDS = 300
EXPORT_TIMEOUT_SECONDS = 120
MAX_TEMPLATES = 50
MAX_FILES = 1000
MAX_CUSTOM_NODES = 100
MAX_EXPORT_BYTES = 200 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_GRAPH_BYTES = 16 * 1024 * 1024
MAX_CUSTOM_NODES_BYTES = 4 * 1024 * 1024
MAX_TEMPLATE_META_BYTES = 4 * 1024 * 1024
ALLOWED_ZIP_COMPRESSION = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)

# Export must refuse agents the open-source edition could not use after import:
# verify_graph catches half-configured nodes, the input-node rule matches the
# save/publish check (AgentManager.check_inputnode_before_commit).
EXPORT_VERIFY_INTRO = "Validation failed. Please fix the following nodes before exporting:<br/>"
NO_INPUT_NODE_MSG = (
    "This agent has no input node, so it cannot be used after importing. "
    "Add an input file node and try again."
)


def _safe_extract_zip(zip_bytes: bytes, target_dir: Path) -> None:
    # Reject a huge central directory before zipfile parses every entry into
    # a ZipInfo object. Size/path checks run before extraction; CRC is checked
    # while extracting (no full testzip() pre-pass).
    PS.precheck_zip_directory(
        io.BytesIO(zip_bytes), MAX_ZIP_ENTRIES, MAX_CENTRAL_DIRECTORY_BYTES
    )
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        OSError,
        ValueError,
    ) as exc:
        raise E.AgentPackageFormatError(
            "The file is not a valid agent package (.docy)."
        ) from exc
    with zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise E.AgentPackageFormatError(
                f"Archive has too many entries ({len(infos)} > {MAX_ZIP_ENTRIES})."
            )
        total_size = sum(info.file_size for info in infos)
        if total_size > MAX_ZIP_TOTAL_UNCOMPRESSED:
            raise E.AgentPackageFormatError(
                "Archive expands beyond the total uncompressed size limit."
            )
        for info in infos:
            if info.flag_bits & 0x1:
                raise E.AgentPackageFormatError(
                    f"Encrypted entries are not supported: {info.filename}."
                )
            if info.compress_type not in ALLOWED_ZIP_COMPRESSION:
                raise E.AgentPackageFormatError(
                    f"Unsupported compression method: {info.filename}."
                )
            if info.file_size > MAX_ZIP_SINGLE_FILE:
                raise E.AgentPackageFormatError(
                    f"Archive entry too large: {info.filename}."
                )
        archive_size = max(len(zip_bytes), 1)
        if total_size > ZIP_RATIO_BOMB_SIZE and total_size / archive_size > ZIP_MAX_COMPRESSION_RATIO:
            raise E.AgentPackageFormatError(
                "Archive compression ratio is suspicious (possible zip bomb)."
            )
        target_resolved = target_dir.resolve()
        for name in zf.namelist():
            member_path = (target_dir / name).resolve()
            if not member_path.is_relative_to(target_resolved):
                raise E.AgentPackageFormatError(f"Unsafe path in archive: {name}")
        target_dir.mkdir(parents=True, exist_ok=True)
        try:
            zf.extractall(target_dir)
        except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
            raise E.AgentPackageFormatError("Corrupt entry in archive.") from exc


def _iter_str_values(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _iter_str_values(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_str_values(item)
    elif isinstance(value, str):
        yield value


def _deep_collect_keys(payload) -> set:
    """Collect strings that look like storage keys from nested dict/list."""
    if not payload:
        return set()
    return {s for s in _iter_str_values(payload) if _STORAGE_KEY_RE.match(s)}


def _clean_component_variable_values(graph: dict) -> dict:
    """Blank custom-node component variable values (user-entered secrets)."""
    cleaned = copy.deepcopy(graph)
    for node in cleaned.get("nodes", []):
        for holder in (node.get("input_values") or {}, node):
            # input_values may be a list (see the online fix); a dict is expected
            component = holder.get("component") if isinstance(holder, dict) else None
            if isinstance(component, list):
                for item in component:
                    if isinstance(item, dict) and "value" in item:
                        item["value"] = None
    return cleaned


class AgentPackageManager(BaseManager):
    """Export/import agent packages (.docy zip archives)."""

    async def export_package(self, agent_id: str) -> tuple[bytes, str]:
        try:
            async with asyncio.timeout(EXPORT_TIMEOUT_SECONDS):
                return await self._export_package(agent_id)
        except TimeoutError as exc:
            raise E.AgentPackageFormatError(
                "Agent package export timed out. Try a smaller agent."
            ) from exc

    async def _export_package(self, agent_id: str) -> tuple[bytes, str]:
        agent = await async_retrieve_object(self.db, Agent, o_id=agent_id)
        if not agent:
            raise E.ObjectNotFound(f"Agent not found (id={agent_id})")

        # Bound the source graph before deepcopy/verify_graph. Import applies
        # the same node/connection limits, so a larger agent could not be
        # imported even if it were exported.
        limits = PS.DEFAULT_LIMITS
        export_bytes = 0

        def _add_export_bytes(size: int) -> None:
            nonlocal export_bytes
            export_bytes += size
            if export_bytes > MAX_EXPORT_BYTES:
                raise E.AgentPackageFormatError(
                    f"This agent is too large to export (limit: {MAX_EXPORT_BYTES // (1024 * 1024)} MB)."
                )

        complexity = await asyncio.to_thread(
            PS.graph_complexity_error, agent.template_json or {}, limits
        )
        if not complexity:
            complexity = await asyncio.to_thread(
                PS.json_complexity_error, agent.addition or {}, "manifest.addition", limits
            )
        if complexity:
            raise E.AgentPackageFormatError(
                "This agent is too complex to export. Reduce the number of nodes, "
                "connections, or nested settings and try again."
            )

        # Same two rules the online edition applies before exporting (R4/R4b):
        # the graph must pass verify_graph and must contain an input node.
        errors = await asyncio.to_thread(
            PS.run_verify_graph,
            agent.template_json or {},
            error_intro=EXPORT_VERIFY_INTRO,
        )
        if errors:
            raise E.AgentPackageFormatError(errors)
        if not PS.has_input_node(agent.template_json or {}):
            raise E.AgentPackageFormatError(NO_INPUT_NODE_MSG)

        graph_data = await asyncio.to_thread(
            _clean_component_variable_values, agent.template_json or {}
        )
        graph = GraphProcessor(graph_data)
        warnings: list[str] = []

        # 1. Templates: collect rows and file bytes, fail-fast on any miss.
        template_keys: set[str] = set()
        template_entries: list[dict] = []
        seen_template_ids: set[str] = set()
        template_nodes = graph.get_template_nodes()["nodes"]
        template_refs = set()
        for node in template_nodes:
            input_values = node.get("input_values") if isinstance(node.get("input_values"), dict) else {}
            variable = node.get("variable") if isinstance(node.get("variable"), dict) else {}
            ref = input_values.get("template_id") or variable.get("template_name") or node.get("id")
            template_refs.add(str(ref))
        if len(template_refs) > MAX_TEMPLATES:
            raise E.AgentPackageFormatError(
                f"This agent has too many templates to export ({len(template_refs)} > {MAX_TEMPLATES})."
            )
        for node in template_nodes:
            template_id = (node.get("input_values") or {}).get("template_id")
            if not template_id:
                template_name = (node.get("variable") or {}).get("template_name")
                row = (
                    await template_dao.select_model_by_column(
                        self.db, is_delete=False, area_file_path=template_name
                    )
                    if template_name
                    else None
                )
                if not row and template_name:
                    row = await template_dao.select_model_by_column(
                        self.db, is_delete=False, file_path=template_name
                    )
            else:
                row = await template_dao.select_model_by_column(
                    self.db, is_delete=False, id=template_id
                )
            if not row:
                raise E.RequestError(
                    f"Template row not found (template_id={template_id})"
                )
            if row.id in seen_template_ids:
                continue
            seen_template_ids.add(row.id)
            original_bytes = await _download_or_raise(row.file_path)
            _add_export_bytes(len(original_bytes))
            area_bytes = None
            if row.area_file_path and row.area_file_path != row.file_path:
                area_bytes = await _download_or_raise(row.area_file_path)
                _add_export_bytes(len(area_bytes))
            template_keys.add(row.file_path)
            if row.area_file_path:
                template_keys.add(row.area_file_path)
            index = len(template_entries)
            ext = _ext_of_key(row.file_path)
            template_entries.append(
                {
                    "index": index,
                    "meta": {
                        "index": index,
                        "template_id": row.id,
                        "name": row.name,
                        "ext": row.ext.value if hasattr(row.ext, "value") else str(row.ext),
                        "field_dict": await asyncio.to_thread(
                            copy.deepcopy, row.field_dict or {}
                        ),
                        "original_file": f"original{ext}",
                        "area_file": f"area{ext}" if area_bytes is not None else None,
                        "original_key": row.file_path,
                        "area_key": row.area_file_path,
                    },
                    "original_bytes": original_bytes,
                    "area_bytes": area_bytes,
                }
            )
        if len(template_entries) > MAX_TEMPLATES:
            raise E.AgentPackageFormatError(
                f"This agent has too many templates to export ({len(template_entries)} > {MAX_TEMPLATES})."
            )

        # 2. Custom nodes: blank variable values (secrets must not leak).
        custom_nodes: list[dict] = []
        node_manager = CustomNodeManager(self.db)
        custom_node_refs = graph.get_custom_nodes()
        if len(custom_node_refs) > MAX_CUSTOM_NODES:
            raise E.AgentPackageFormatError(
                f"This agent has too many custom nodes to export ({len(custom_node_refs)} > {MAX_CUSTOM_NODES})."
            )
        for node in custom_node_refs:
            row = await node_manager.get_custom_node(node["id"], agent_id)
            if not row:
                warnings.append(f"Custom node {node['id']} has no saved code; skipped")
                continue
            custom_nodes.append(
                {
                    "node_id": row.node_id,
                    "name": row.name,
                    "display_name": row.display_name,
                    "description": row.description,
                    "code": row.code,
                    # Never export user-entered variable values that may live
                    # in extra.variables[].value (P0-02).
                    "extra": redact_custom_node_extra(row.extra or {}),
                    "is_extract": bool(row.is_extract),
                    "variables": [
                        {
                            "name": v.get("name"),
                            "value": None,
                            "required": bool(v.get("required", False)),
                        }
                        for v in (row.variables or [])
                    ],
                }
            )
        if len(custom_nodes) > MAX_CUSTOM_NODES:
            raise E.AgentPackageFormatError(
                f"This agent has too many custom nodes to export ({len(custom_nodes)} > {MAX_CUSTOM_NODES})."
            )

        # 3. Logo / preview images.
        assets: dict[str, tuple[str, bytes]] = {}
        for asset_name, key in (("logo", agent.logo), ("preview", agent.preview_image)):
            if not key:
                continue
            data = await _try_download(key)
            if data is None:
                warnings.append(f"{asset_name} file missing in storage: {key}")
                continue
            _add_export_bytes(len(data))
            assets[asset_name] = (f"assets/{asset_name}{_ext_of_key(key)}", data)

        # 4. Generic file resources: every storage key referenced anywhere in
        #    the full graph or addition, excluding template keys (they are
        #    packed under templates/ and must not be remapped by file_map).
        candidates = await asyncio.to_thread(
            lambda: _deep_collect_keys(graph_data) | _deep_collect_keys(agent.addition)
        )
        candidates.difference_update(template_keys)
        if len(candidates) > MAX_FILES:
            raise E.AgentPackageFormatError(
                f"This agent has too many files to export ({len(candidates)} > {MAX_FILES})."
            )
        file_entries: list[dict] = []
        for index, key in enumerate(sorted(candidates)):
            data = await _try_download(key)
            if data is None:
                warnings.append(f"Referenced file missing in storage: {key}")
                continue
            _add_export_bytes(len(data))
            name = _sanitize_filename(Path(key).name)
            file_entries.append(
                {
                    "key": key,
                    "file": f"files/{index}/{name}",
                    "name": name,
                    "data": data,
                }
            )
        if len(file_entries) > MAX_FILES:
            raise E.AgentPackageFormatError(
                f"This agent has too many files to export ({len(file_entries)} > {MAX_FILES})."
            )

        manifest = {
            "format_version": FORMAT_VERSION,
            "exported_at": datetime.now(UTC).isoformat(),
            "source_agent_id": agent.id,
            "name": agent.name or "",
            "description": agent.description,
            "addition": await asyncio.to_thread(copy.deepcopy, agent.addition or {}),
            "edit_able": bool(agent.edit_able),
            "logo_asset": assets.get("logo", (None, None))[0],
            "preview_asset": assets.get("preview", (None, None))[0],
            "custom_node_count": len(custom_nodes),
            "template_count": len(template_entries),
            "files": [
                {"key": e["key"], "file": e["file"], "name": e["name"]}
                for e in file_entries
            ],
            "warnings": warnings,
        }

        def _pack_zip() -> bytes:
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("agent.json", json.dumps(graph_data, ensure_ascii=False))
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
                if custom_nodes:
                    zf.writestr(
                        "custom_nodes.json", json.dumps(custom_nodes, ensure_ascii=False)
                    )
                for entry in template_entries:
                    prefix = f"templates/{entry['index']}/"
                    zf.writestr(
                        prefix + "meta.json", json.dumps(entry["meta"], ensure_ascii=False)
                    )
                    zf.writestr(
                        prefix + entry["meta"]["original_file"], entry["original_bytes"]
                    )
                    if entry["area_bytes"] is not None:
                        zf.writestr(
                            prefix + entry["meta"]["area_file"], entry["area_bytes"]
                        )
                for entry in file_entries:
                    zf.writestr(entry["file"], entry["data"])
                for asset_name, (zip_path, data) in assets.items():
                    zf.writestr(zip_path, data)
            return buffer.getvalue()

        zip_bytes = await asyncio.to_thread(_pack_zip)
        if len(zip_bytes) > MAX_EXPORT_BYTES:
            raise E.AgentPackageFormatError(
                f"This agent is too large to export (limit: {MAX_EXPORT_BYTES // (1024 * 1024)} MB)."
            )
        file_name = f"{_sanitize_filename(agent.name or 'agent')}.docy"
        return zip_bytes, file_name

    async def import_package(self, file_bytes: bytes, name: str | None = None) -> dict:
        extract_dir = Path(tempfile.gettempdir()) / f"agent_pkg_{uuid4().hex}"
        tracker: dict = {
            "storage_keys": [],
            "fileupload_ids": [],
            "template_ids": [],
            "custom_node_ids": [],
            "agent_id": None,
        }
        try:
            async with asyncio.timeout(IMPORT_TIMEOUT_SECONDS):
                return await self._import_package(file_bytes, name, extract_dir, tracker)
        except TimeoutError as exc:
            await self._rollback(tracker)
            raise E.AgentPackageFormatError(
                "Agent package processing timed out. Try a smaller package."
            ) from exc
        except Exception:
            await self._rollback(tracker)
            raise
        finally:
            shutil.rmtree(extract_dir, ignore_errors=True)

    async def _import_package(
        self, file_bytes: bytes, name: str | None, extract_dir: Path, tracker: dict
    ) -> dict:
        await asyncio.to_thread(_safe_extract_zip, file_bytes, extract_dir)
        json_budget = PS.JsonBudget.for_package()

        async def _read_json(rel_path: str, max_bytes: int):
            path = extract_dir / rel_path
            if not path.exists():
                return None
            if path.stat().st_size > max_bytes:
                raise E.AgentPackageFormatError(f"{rel_path} is too large.")
            data = await asyncio.to_thread(path.read_bytes)
            return await asyncio.to_thread(
                PS.load_json,
                data,
                rel_path,
                PS.DEFAULT_LIMITS.max_json_depth,
                json_budget,
            )

        manifest = await _read_json("manifest.json", MAX_MANIFEST_BYTES)
        if not manifest:
            raise E.AgentPackageFormatError("manifest.json missing")
        if manifest.get("format_version") != FORMAT_VERSION:
            raise E.AgentPackageFormatError(
                f"Unsupported format_version: {manifest.get('format_version')}"
            )
        if not manifest.get("name"):
            raise E.AgentPackageFormatError("manifest.json: name is required")

        graph_data = await _read_json("agent.json", MAX_GRAPH_BYTES)
        if (
            not graph_data
            or "nodes" not in graph_data
            or "connections" not in graph_data
        ):
            raise E.AgentPackageFormatError("agent.json missing or not a graph")
        try:
            await asyncio.to_thread(GraphProcessor, graph_data)
        except Exception as exc:
            raise E.AgentPackageFormatError(f"agent.json is not a valid graph: {exc}")

        custom_nodes = (await _read_json("custom_nodes.json", MAX_CUSTOM_NODES_BYTES)) or []
        if len(custom_nodes) > MAX_CUSTOM_NODES:
            raise E.AgentPackageFormatError(
                f"custom_nodes.json has too many entries ({len(custom_nodes)} > {MAX_CUSTOM_NODES})."
            )
        for entry in custom_nodes:
            if not entry.get("node_id") or not entry.get("code"):
                raise E.AgentPackageFormatError(
                    "custom_nodes.json: entry requires node_id and code"
                )

        template_metas: list[dict] = []
        templates_dir = extract_dir / "templates"
        if templates_dir.exists():
            meta_paths = sorted(templates_dir.glob("*/meta.json"))
            if len(meta_paths) > MAX_TEMPLATES:
                raise E.AgentPackageFormatError(
                    f"Package has too many templates ({len(meta_paths)} > {MAX_TEMPLATES})."
                )
            for meta_path in meta_paths:
                index = meta_path.parent.name
                meta = await _read_json(f"templates/{index}/meta.json", MAX_TEMPLATE_META_BYTES)
                if meta is None:
                    continue
                for field in ("original_file", "area_file"):
                    if meta.get(field) and Path(meta[field]).name != meta[field]:
                        raise E.AgentPackageFormatError(
                            f"templates/{index}/meta.json: unsafe {field}"
                        )
                if not (meta_path.parent / meta["original_file"]).exists():
                    raise E.AgentPackageFormatError(
                        f"templates/{index}: original file missing in package"
                    )
                meta["index"] = index
                template_metas.append(meta)

        extract_resolved = extract_dir.resolve()

        def _safe_package_path(rel_path: str) -> Path:
            path = (extract_dir / rel_path).resolve()
            if not path.is_relative_to(extract_resolved) or not path.is_file():
                raise E.AgentPackageFormatError(
                    f"File missing in package: {rel_path}"
                )
            return path

        manifest_files = manifest.get("files") or []
        if len(manifest_files) > MAX_FILES:
            raise E.AgentPackageFormatError(
                f"manifest.json has too many files ({len(manifest_files)} > {MAX_FILES})."
            )
        for entry in manifest_files:
            _safe_package_path(entry["file"])
        for asset_name in ("logo", "preview"):
            asset_path = manifest.get(f"{asset_name}_asset")
            if asset_path:
                _safe_package_path(asset_path)

        space = await WorkspaceManager(
            self.db, request=self.request
        ).get_workspace(
            user_id=self.request.user.id, space_type=WorkspaceType.PERSONAL
        )
        if not space:
            raise E.ObjectNotFound("Personal workspace not found")

        common = CommonManager(self.db, request=self.request)

        async def _upload(file_name: str, category: str, data: bytes) -> str:
            info = await common.pre_signed_url(file_name, category)
            new_key = info["key"]
            try:
                await asyncio.to_thread(default_s3_client.upload_file, new_key, data)
            except _STORAGE_ERRORS as exc:
                raise E.AgentPackageStorageUnavailable() from exc
            tracker["storage_keys"].append(new_key)
            row = await async_retrieve_object(
                self.db, FileUpload, condition=[FileUpload.file_key == new_key]
            )
            if row:
                tracker["fileupload_ids"].append(row.id)
            return new_key

        # Upload phase: all files first, no agent/template rows created yet.
        key_map: dict = {}
        for meta in template_metas:
            prefix = extract_dir / "templates" / meta["index"]
            original_bytes = (prefix / meta["original_file"]).read_bytes()
            new_original_key = await _upload(
                _template_upload_name(meta["name"], meta["ext"]),
                InnerModelEnum.template.value,
                original_bytes,
            )
            if meta.get("original_key"):
                key_map[meta["original_key"]] = new_original_key
            new_area_key = None
            if meta.get("area_file"):
                area_bytes = (prefix / meta["area_file"]).read_bytes()
                new_area_key = await _upload(
                    _template_upload_name(meta["name"], meta["ext"]),
                    InnerModelEnum.template.value,
                    area_bytes,
                )
                if meta.get("area_key"):
                    key_map[meta["area_key"]] = new_area_key
            meta["_new_original_key"] = new_original_key
            meta["_new_area_key"] = new_area_key

        file_map: dict = {}
        for entry in manifest.get("files") or []:
            data = _safe_package_path(entry["file"]).read_bytes()
            upload_name = entry.get("name") or Path(entry["key"]).name
            new_key = await _upload(
                upload_name, _category_of_key(entry["key"]), data
            )
            file_map[entry["key"]] = new_key

        new_logo_key = None
        new_preview_key = None
        if manifest.get("logo_asset"):
            asset_bytes = _safe_package_path(manifest["logo_asset"]).read_bytes()
            new_logo_key = await _upload(
                f"logo{Path(manifest['logo_asset']).suffix}",
                InnerModelEnum.agent.value,
                asset_bytes,
            )
        if manifest.get("preview_asset"):
            asset_bytes = _safe_package_path(manifest["preview_asset"]).read_bytes()
            new_preview_key = await _upload(
                f"preview{Path(manifest['preview_asset']).suffix}",
                InnerModelEnum.agent.value,
                asset_bytes,
            )

        warnings = manifest.get("warnings") or []
        warnings = list(warnings) if isinstance(warnings, list) else []

        # Every storage key the package declared now maps to a key this import
        # created; anything else that looks like a key is blanked below.
        sanitizer = PS.ReferenceSanitizer({**file_map, **key_map})
        template_field_dicts = await asyncio.to_thread(
            lambda: [
                sanitizer.sanitize(meta.get("field_dict") or {})
                for meta in template_metas
            ]
        )

        # Template rows (files are all uploaded by now).
        # Package files come from a third party: never queue field extraction
        # (LibreOffice / PDF parsers) on import; an empty field_dict is left for
        # the user to fill in.
        template_manager = DocumentTemplateManager(self.db, request=self.request)
        for index, meta in enumerate(template_metas):
            template_id = await template_manager.create_template_record(
                space.id,
                meta["name"],
                FileExtEnum(meta["ext"]),
                meta["_new_original_key"],
                template_field_dicts[index],
                skip_extract=True,
            )
            tracker["template_ids"].append(template_id)
            update_data = {"status": DocumentTemplateStatusEnum.active.value}
            if meta["_new_area_key"]:
                update_data["area_file_path"] = meta["_new_area_key"]
            await template_dao.update_model(
                self.db, template_id, update_data, commit=True
            )
            if meta.get("template_id"):
                sanitizer.add_template_id(meta["template_id"], template_id)

        # Reference cleanup: declared keys map to the new ones, undeclared keys
        # (and template ids) are blanked so the imported agent cannot point at
        # objects this import did not create.
        def _sanitize_imported_payloads():
            graph = sanitizer.sanitize(graph_data)
            addition = sanitizer.sanitize_addition(manifest.get("addition") or {})
            sanitizer.rewrite_template_ids(graph)
            extras = {
                entry["node_id"]: redact_custom_node_extra(
                    sanitizer.sanitize(entry.get("extra") or {})
                )
                for entry in custom_nodes
            }
            return graph, addition, extras

        graph_data, addition, custom_extras = await asyncio.to_thread(
            _sanitize_imported_payloads
        )
        if sanitizer.removed:
            warnings.append(
                f"{len(sanitizer.removed)} reference(s) to files or templates that are not "
                "included in the package were removed."
            )

        errors = await asyncio.to_thread(PS.run_verify_graph, graph_data)
        if errors:
            raise E.AgentPackageFormatError(
                f"Graph validation failed after import: {errors}"
            )

        description = manifest.get("description")
        if description is not None:
            cleaned_description = PS.clean_text(description, 281)
            if len(cleaned_description) > 280:
                warnings.append(
                    "The agent description was longer than 280 characters and was truncated."
                )
            description = cleaned_description[:280]

        form = AgentUpdateForm(
            name=PS.clean_text(name or manifest["name"], 100) or "Imported agent",
            description=description,
            space_id=space.id,
            template_json=graph_data,
            addition=addition,
            # A package's edit_able protects nothing here, and False would stop
            # the importer from filling in custom node secrets.
            edit_able=True,
        )
        agent = await AgentManager(
            self.db, request=self.request
        ).add_or_update_agent(
            agent_id=None, agent=form, status=AgentStatus.active
        )
        tracker["agent_id"] = agent.id

        # Custom node rows.
        for entry in custom_nodes:
            node = await custom_node_dao.create_model(
                self.db,
                CreateCustomComponent(
                    node_id=entry["node_id"],
                    agent_id=agent.id,
                    code=entry["code"],
                    name=entry.get("name") or "CustomComponent",
                    display_name=entry.get("display_name"),
                    description=entry.get("description"),
                    extra=custom_extras[entry["node_id"]],
                    is_extract=bool(entry.get("is_extract", False)),
                    variables=[
                        VariableSchema(
                            name=v.get("name"),
                            value=None,
                            required=bool(v.get("required", False)),
                        )
                        for v in (entry.get("variables") or [])
                    ],
                    market_id=None,
                ),
                flush=True,
            )
            tracker["custom_node_ids"].append(node.id)
        await self.db.commit()

        # Write back logo/preview storage keys.
        if new_logo_key or new_preview_key:
            if new_logo_key:
                agent.logo = new_logo_key
            if new_preview_key:
                agent.preview_image = new_preview_key
            self.db.add(agent)
            await self.db.commit()

        unmarked_templates = sum(1 for meta in template_metas if not meta.get("field_dict"))
        if unmarked_templates:
            warnings.append(
                f"{unmarked_templates} template(s) have no fields. Fields are not extracted "
                "automatically on import; open the template to mark them or run extraction again."
            )

        return {
            "agent_id": agent.id,
            "name": agent.name,
            "template_count": len(template_metas),
            "custom_node_count": len(custom_nodes),
            "file_count": len(manifest.get("files") or []),
            "removed_reference_count": len(sanitizer.removed),
            "warnings": warnings,
        }

    async def _rollback(self, tracker: dict) -> None:
        """Best-effort cleanup matching how far the import got."""
        try:
            await self.db.rollback()
        except Exception:
            pass
        for key in tracker["storage_keys"]:
            try:
                await asyncio.to_thread(default_s3_client.delete_file, key)
            except Exception as exc:
                LOG.warning(f"rollback: delete storage key {key} failed: {exc}")
        try:
            now = datetime.now(UTC)
            if tracker["fileupload_ids"]:
                await self.db.execute(
                    update(FileUpload)
                    .where(FileUpload.id.in_(tracker["fileupload_ids"]))
                    .values(is_delete=True, delete_at=now)
                )
            for model, ids in (
                (DocumentTemplate, tracker["template_ids"]),
                (CustomNode, tracker["custom_node_ids"]),
                (Agent, [tracker["agent_id"]] if tracker["agent_id"] else []),
            ):
                if ids:
                    await self.db.execute(
                        update(model)
                        .where(model.id.in_(ids))
                        .values(is_delete=True, delete_at=now)
                    )
            await self.db.commit()
        except Exception as exc:
            LOG.warning(f"rollback: logical delete failed: {exc}")
