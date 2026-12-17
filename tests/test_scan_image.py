"""Tests for the pre-push Docker image scanner."""

import importlib.util
import io
import sys
import tarfile
import zipfile
from pathlib import Path

_SCANNER_PATH = Path(__file__).resolve().parents[1] / "docker" / "scan_image.py"
_SPEC = importlib.util.spec_from_file_location("docker_scan_image", _SCANNER_PATH)
assert _SPEC is not None and _SPEC.loader is not None
scan_image = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = scan_image
_SPEC.loader.exec_module(scan_image)


def _tar_buffer(files: dict[str, bytes]) -> io.BytesIO:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    buffer.seek(0)
    return buffer


def _scan_files(files: dict[str, bytes], deny_values=()):
    with tarfile.open(fileobj=_tar_buffer(files), mode="r") as archive:
        return scan_image.scan_tar(archive, deny_values)


def test_clean_image_tree_passes():
    findings, scanned = _scan_files(
        {
            "app/pyproject.toml": b"[project]\n",
            "app/src/backend/docy/__init__.py": b"",
            "app/src/backend/docy/ai/config.py": (
                b"# Pyarmor 9.2.7\nfrom pyarmor_runtime_006932 import __pyarmor__\n"
            ),
            "app/src/backend/docy/ai/pyarmor_runtime_006932/pyarmor_runtime.so": (
                b"\x7fELF"
            ),
            "app/src/frontend/dist-web/index.html": b"<html></html>",
            "app/sample/sample.docy": b"sample",
        }
    )
    assert findings == []
    assert scanned == 6


def test_legacy_dist_tree_is_rejected():
    findings, _ = _scan_files(
        {
            "app/src/backend/dist/ai/.env": b"SECRET_KEY=leaked-value\n",
            "app/src/backend/docy/docy.db": b"sqlite",
            "app/src/backend/docy/ai-bin/helper.py": b"",
        }
    )
    paths = {item.path for item in findings}
    assert "app/src/backend/dist/ai/.env" in paths
    assert "app/src/backend/docy/docy.db" in paths
    assert "app/src/backend/docy/ai-bin/helper.py" in paths


def test_plaintext_ai_file_is_rejected():
    findings, _ = _scan_files(
        {
            "app/src/backend/docy/ai/plain.py": b"def helper():\n    return 1\n",
        }
    )
    assert any(item.check == "pyarmor" for item in findings)


def test_secret_patterns_are_detected():
    aws_key = b"AKIA" + b"ABCDEFGHIJKLMNOP"
    google_key = b"AIza" + b"A" * 35
    internal_ip = b"192.168" + b".1.10"
    db_url = b"postgres" + b"ql://user:pass@host/db"
    findings, _ = _scan_files(
        {
            "app/src/backend/docy/utils.py": (
                b'aws = "' + aws_key + b'"\n'
                b'google = "' + google_key + b'"\n'
                b'ip = "' + internal_ip + b'"\n'
                b'db = "' + db_url + b'"\n'
            )
        }
    )
    checks = {item.check for item in findings}
    details = " ".join(item.detail for item in findings)
    assert "content" in checks
    assert "aws_access_key" in details
    assert "google_api_key" in details
    assert "internal_ip" in details
    assert "db_connection_string" in details


def test_deny_file_values_are_matched_without_echo(tmp_path):
    deny_file = tmp_path / "settings.ini"
    deny_file.write_text(
        "[Security]\napi_key = dummy-deny-value-123\n",
        encoding="utf-8",
    )
    deny_values = scan_image.load_deny_values([str(deny_file)])
    findings, _ = _scan_files(
        {
            "app/src/backend/docy/config.py": (
                b'API_KEY = "dummy-deny-value-123"\n'
            )
        },
        deny_values,
    )
    assert any(
        item.check == "content" and "api_key" in item.detail for item in findings
    )
    assert all("dummy-deny-value-123" not in item.detail for item in findings)


def test_deny_file_skips_non_secret_keys(tmp_path):
    deny_file = tmp_path / ".env"
    deny_file.write_text("DEBUG_MODE=verylongvalue123\n", encoding="utf-8")
    assert scan_image.load_deny_values([str(deny_file)]) == []


def test_deny_file_skips_well_known_defaults(tmp_path):
    deny_file = tmp_path / "settings.ini"
    deny_file.write_text(
        "[S3]\naws_access_key_id = minioadmin\n"
        "aws_secret_access_key = minioadmin\n",
        encoding="utf-8",
    )
    assert scan_image.load_deny_values([str(deny_file)]) == []


def test_wheel_artifact_rejects_ai_source(tmp_path):
    wheel = tmp_path / "open_docy-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("docy/__init__.py", b"")
        archive.writestr("docy/ai/config.py", b"# Pyarmor\n")
        archive.writestr("docy/storage/docy.db", b"sqlite")
    findings, _ = scan_image.scan_artifact(wheel)
    paths = {item.path for item in findings}
    assert "docy/ai/config.py" in paths
    assert "docy/storage/docy.db" in paths


def test_clean_wheel_artifact_passes(tmp_path):
    wheel = tmp_path / "open_docy-0.0.1-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("docy/__init__.py", b"")
        archive.writestr("docy/web/static/index.html", b"<html></html>")
        archive.writestr("open_docy-0.0.1.dist-info/METADATA", b"Name: open-docy")
    findings, scanned = scan_image.scan_artifact(wheel)
    assert findings == []
    assert scanned == 3


def test_sdist_artifact_rejects_env_and_ai_source(tmp_path):
    sdist = tmp_path / "open_docy-0.0.1.tar.gz"
    with tarfile.open(sdist, "w:gz") as archive:
        for name, data in {
            ".env": b"SECRET_KEY=leaked-value\n",
            "src/backend/docy/ai/config.py": b"# Pyarmor\n",
        }.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    findings, _ = scan_image.scan_artifact(sdist)
    paths = {item.path for item in findings}
    assert ".env" in paths
    assert "src/backend/docy/ai/config.py" in paths
