"""Zip extraction limit tests for _safe_extract_zip (handoff doc P0-4c)."""

import io
import zipfile

import pytest

import docy.services.agent.agent_package as agent_package
from docy.exceptions.exception import AgentPackageFormatError
from docy.services.agent.agent_package import _safe_extract_zip


def _make_zip(entries: dict[str, bytes], compress=zipfile.ZIP_STORED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compress) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_valid_zip_extracts(tmp_path):
    _safe_extract_zip(_make_zip({"a.txt": b"hello", "sub/b.txt": b"world"}), tmp_path)
    assert (tmp_path / "a.txt").read_bytes() == b"hello"
    assert (tmp_path / "sub" / "b.txt").read_bytes() == b"world"


def test_rejects_traversal_entry(tmp_path):
    data = _make_zip({"../evil.txt": b"x"})
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(data, tmp_path)
    assert not (tmp_path.parent / "evil.txt").exists()


def test_rejects_too_many_entries(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "MAX_ZIP_ENTRIES", 5)
    data = _make_zip({f"f{i}.txt": b"x" for i in range(6)})
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(data, tmp_path)


def test_rejects_oversized_single_file(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "MAX_ZIP_SINGLE_FILE", 10)
    data = _make_zip({"big.txt": b"x" * 11})
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(data, tmp_path)


def test_rejects_oversized_total(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "MAX_ZIP_TOTAL_UNCOMPRESSED", 20)
    data = _make_zip({f"f{i}.txt": b"x" * 10 for i in range(3)})
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(data, tmp_path)


def test_rejects_compression_ratio_bomb(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "ZIP_RATIO_BOMB_SIZE", 1024)
    monkeypatch.setattr(agent_package, "ZIP_MAX_COMPRESSION_RATIO", 10)
    data = _make_zip({"bomb.txt": b"\0" * (100 * 1024)}, compress=zipfile.ZIP_DEFLATED)
    assert len(data) < 10 * 1024
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(data, tmp_path)


def test_rejects_unsupported_compression(tmp_path):
    data = _make_zip({"a.txt": b"hello"}, compress=zipfile.ZIP_BZIP2)
    with pytest.raises(AgentPackageFormatError, match="compression method"):
        _safe_extract_zip(data, tmp_path)


def test_rejects_corrupt_crc(tmp_path):
    data = bytearray(_make_zip({"a.txt": b"hello"}))
    pos = data.index(b"hello")
    data[pos] ^= 0xFF
    with pytest.raises(AgentPackageFormatError):
        _safe_extract_zip(bytes(data), tmp_path)


def test_rejects_too_many_entries_before_zipfile(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "MAX_ZIP_ENTRIES", 5)
    data = _make_zip({f"f{i}.txt": b"x" for i in range(6)})

    def boom(*args, **kwargs):
        raise AssertionError("zipfile.ZipFile must not be reached")

    monkeypatch.setattr(agent_package.zipfile, "ZipFile", boom)
    with pytest.raises(AgentPackageFormatError, match="too many entries"):
        _safe_extract_zip(data, tmp_path)


def test_rejects_huge_central_directory(tmp_path, monkeypatch):
    monkeypatch.setattr(agent_package, "MAX_CENTRAL_DIRECTORY_BYTES", 10)
    data = _make_zip({"a.txt": b"hello"})
    with pytest.raises(AgentPackageFormatError, match="central directory"):
        _safe_extract_zip(data, tmp_path)


def test_json_breadth_budget_rejects_before_json_loads(monkeypatch):
    from docy.services.agent import package_safety as PS

    limits = PS.PackageLimits(
        max_json_containers_per_file=5,
        max_json_items_per_file=10,
        max_json_items_per_container=10,
    )
    data = b"[" + b",".join([b"{}"] * 6) + b"]"

    def boom(*args, **kwargs):
        raise AssertionError("json.loads must not be reached")

    monkeypatch.setattr(PS.json, "loads", boom)
    with pytest.raises(AgentPackageFormatError, match="too many JSON containers"):
        PS.load_json(data, "test.json", 64, PS.JsonBudget.for_file(limits))


def test_json_string_contents_are_not_counted():
    from docy.services.agent import package_safety as PS

    limits = PS.PackageLimits(
        max_json_containers_per_file=1,
        max_json_items_per_file=5,
        max_json_items_per_container=5,
    )
    value = PS.load_json(
        b'{"text":"[[[[{{{{ ,,,, ]]]]}}}}"}',
        "test.json",
        64,
        PS.JsonBudget.for_file(limits),
    )
    assert value["text"].startswith("[[[[")


def test_non_finite_json_number_rejected():
    from docy.services.agent import package_safety as PS

    with pytest.raises(AgentPackageFormatError, match="not valid JSON"):
        PS.load_json(b'{"n": 1e999}', "test.json")


def test_graph_complexity_limits():
    from docy.services.agent import package_safety as PS

    assert "too many nodes" in PS.graph_complexity_error(
        {"nodes": [{}] * 501, "connections": []}
    )
    assert "too many connections" in PS.graph_complexity_error(
        {"nodes": [], "connections": [{}] * 2001}
    )


def test_export_graph_checks_require_input_node():
    from docy.services.agent import package_safety as PS

    graph = {
        "nodes": [
            {
                "id": "cc1",
                "label": "CustomComponent",
                "title": "Custom Component",
                "variable": {},
                "input_values": {},
            }
        ],
        "connections": [],
    }
    # A lone CustomComponent has no verify_graph errors, so only the input-node
    # rule can stop the export.
    assert PS.run_verify_graph(graph) == ""
    assert PS.has_input_node(graph) is False

    graph["nodes"].append({"id": "in1", "label": "GroupInputFile", "title": "Group Input File"})
    assert PS.has_input_node(graph) is True


def test_export_verify_message_escapes_titles_and_uses_export_wording():
    from docy.services.agent import package_safety as PS

    graph = {
        "nodes": [
            {
                "id": "dt1",
                "uid": "3",
                "label": "DocumentTemplateNode",
                "title": "<img src=x onerror=alert(1)> Document Template",
                "variable": {"template_name": "tpl", "field_mapping": []},
                "input_values": {},
            }
        ],
        "connections": [],
    }
    message = PS.run_verify_graph(
        graph,
        error_intro="Validation failed. Please fix the following nodes before exporting:<br/>",
    )
    assert message.startswith(
        "Validation failed. Please fix the following nodes before exporting:<br/>"
    )
    assert "before saving or running" not in message
    assert "&lt;img src=x onerror=alert(1)&gt;" in message
    assert "<img" not in message


def test_clean_component_variable_values_accepts_list_input_values():
    graph = {
        "nodes": [
            {
                "id": "cc1",
                "label": "CustomComponent",
                "input_values": [{"component": [{"name": "token", "value": "secret"}]}],
                "component": [{"name": "token", "value": "secret"}],
            }
        ]
    }
    cleaned = agent_package._clean_component_variable_values(graph)
    # Must not raise on the list-shaped input_values (the old code called .get on it);
    # node-level component values are still blanked.
    assert cleaned["nodes"][0]["component"][0]["value"] is None
    assert graph["nodes"][0]["component"][0]["value"] == "secret"  # original untouched


def test_reference_sanitizer_maps_declared_and_blanks_undeclared():
    from docy.services.agent import package_safety as PS

    old_key = "audit/old-contract-ABCDEFGHIJKLMNOP.pdf"
    new_key = "audit/new-contract-ZYXWVUTSRQPONMLK.pdf"
    sanitizer = PS.ReferenceSanitizer({old_key: new_key})
    payload = {
        old_key: "declared dict key",
        "nested": {"file": old_key, "other": "audit/foreign-contract-ABCDEFGHIJKLMNOP.pdf"},
        "list": [old_key, "not a key"],
        "keep": new_key,
    }

    cleaned = sanitizer.sanitize(payload)

    assert new_key in cleaned and old_key not in cleaned
    assert cleaned["nested"]["file"] == new_key
    assert cleaned["nested"]["other"] == ""  # undeclared key blanked
    assert cleaned["list"] == [new_key, "not a key"]
    assert cleaned["keep"] == new_key  # a key this import created is kept
    assert "audit/foreign-contract-ABCDEFGHIJKLMNOP.pdf" in sanitizer.removed
    assert payload["nested"]["file"] == old_key  # original untouched


def test_reference_sanitizer_addition_key_fields_are_exact():
    from docy.services.agent import package_safety as PS

    old_key = "audit/contract-J. Smith"  # shape the storage regexes miss
    new_key = "audit/contract-J. Smith-new"
    sanitizer = PS.ReferenceSanitizer({old_key: new_key})
    addition = {
        "node": {
            "files": [old_key, "audit/foreign.pdf"],
            "extractor_files": old_key,
            "other": old_key,
        }
    }

    cleaned = sanitizer.sanitize_addition(addition)

    assert cleaned["node"]["files"] == [new_key, ""]
    assert cleaned["node"]["extractor_files"] == new_key
    # Outside ADDITION_KEY_FIELDS only key-shaped strings are treated as keys.
    assert cleaned["node"]["other"] == old_key


def test_reference_sanitizer_rewrites_template_ids_in_both_holders():
    from docy.services.agent import package_safety as PS

    sanitizer = PS.ReferenceSanitizer({})
    sanitizer.add_template_id("old-1", "new-1")
    graph = {
        "nodes": [
            {
                "id": "dt1",
                "label": "DocumentTemplateNode",
                "variable": {"template_id": "old-1"},
                "input_values": {"template_id": 42},
            }
        ]
    }

    sanitizer.rewrite_template_ids(graph)

    assert graph["nodes"][0]["variable"]["template_id"] == "new-1"
    # Ids the package did not declare are cleared.
    assert graph["nodes"][0]["input_values"]["template_id"] == ""


def test_clean_text_strips_controls_and_truncates():
    from docy.services.agent import package_safety as PS

    assert PS.clean_text("  a\x00b\nc  ", 10) == "ab\nc"
    assert len(PS.clean_text("x" * 200, 100)) == 100
    assert PS.clean_text(123, 10) == "123"
