#!/usr/bin/env python3
"""Pre-push guard for the open-docy Docker image.

The scanner exports the image filesystem with ``docker export`` (it does not
start the container), inspects ``/app`` and fails closed when it finds files
or strings that must never ship in a public image.

It also scans local wheel/sdist artifacts so the same checks can run before a
package is published.

Limitations: an obfuscated AI package can hide strings from this scanner.
The pyarmor check only proves that the files look obfuscated; it cannot prove
that the plaintext values are absent. Rebuild the AI package when the source
cleanup must be reflected in the shipped artifact.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tarfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

APP_PREFIX = "app/"
VENV_PREFIX = "app/.venv/"

ALLOWED_EXACT = frozenset(
    {
        "app/pyproject.toml",
        "app/uv.lock",
        "app/build_hooks.py",
        "app/README.md",
        "app/LICENSE.md",
        "app/THIRD_PARTY_NOTICES.md",
        "app/settings.ini.template",
        "app/sample/sample.docy",
    }
)

ALLOWED_PREFIXES = (
    "app/src/backend/docy/",
    "app/src/frontend/dist-web/",
)

FORBIDDEN_IMAGE_DIRS = (
    "app/src/backend/dist/",
    "app/src/backend/docy/ai-bin/",
    "app/src/backend/docy/ai-old/",
    "app/src/backend/docy/dist/",
    "app/src/backend/docy/dist_all/",
    "app/src/backend/docy/storage/",
)

FORBIDDEN_BASENAMES = frozenset(
    {
        "test.py",
        "powershell.ps1",
        "pyarmor.bug.log",
    }
)

FORBIDDEN_SUFFIXES = (".db", ".db-wal", ".db-shm", ".log", ".pyc")

ARTIFACT_FORBIDDEN_PARTS = (
    "/.venv/",
    "/.venv-py",
    "/ai/",
    "/ai-bin/",
    "/ai-old/",
    "/dist/",
    "/dist_all/",
    "/storage/",
    "/__pycache__/",
)

ARTIFACT_FORBIDDEN_BASENAMES = frozenset(
    {
        ".env",
        "settings.ini",
        "settings_test.ini",
    }
)

PYARMOR_MARKERS = (b"__pyarmor__", b"# Pyarmor")
PYARMOR_RUNTIME_DIR = "pyarmor_runtime_"

SECRET_PATTERNS = (
    ("aws_access_key", re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(rb"AIza[0-9A-Za-z_-]{35}")),
    ("openai_key", re.compile(rb"\bsk-[A-Za-z0-9_-]{20,}\b")),
    (
        "private_key",
        re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    ),
    (
        "db_connection_string",
        re.compile(
            rb"(?:mysql|postgresql|postgres|mongodb(?:\+srv)?|redis)://"
            rb"[^\s:/@]+:[^\s@/]+@"
        ),
    ),
    (
        "presigned_url",
        re.compile(rb"X-Amz-Signature" rb"="),
    ),
    (
        "internal_ip",
        re.compile(
            rb"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
            rb"|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
            rb"|192\.168\.\d{1,3}\.\d{1,3})\b"
        ),
    ),
)

SECRET_KEY_HINTS = (
    "secret",
    "key",
    "token",
    "password",
    "passwd",
    "pwd",
    "credential",
    "dsn",
    "uri",
    "url",
)

CHUNK_SIZE = 1024 * 1024
OVERLAP_SIZE = 256
HEAD_SIZE = 4096
MIN_DENY_VALUE_LENGTH = 8
MAX_PRINTED_FINDINGS = 50

# Well-known sample/default values that are not secrets and appear in docs.
IGNORED_DENY_VALUES = frozenset(
    {
        b"minioadmin",
        b"changeme",
        b"change-me",
        b"password",
        b"admin",
    }
)


class ScannerError(RuntimeError):
    """Raised when the scanner itself cannot run (exit code 2)."""


@dataclass(frozen=True)
class Finding:
    path: str
    check: str
    detail: str


@dataclass(frozen=True)
class DenyValue:
    source: str
    key: str
    value: bytes


def _normalize(name: str) -> str:
    name = name.replace("\\", "/")
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


def _is_under(path: str, prefix: str) -> bool:
    return path == prefix.rstrip("/") or path.startswith(prefix)


def _check_image_path(name: str) -> list[Finding]:
    findings: list[Finding] = []
    if name in ALLOWED_EXACT:
        return findings
    if name.startswith("app/src/frontend/dist-web/"):
        return findings
    if not name.startswith("app/src/backend/docy/"):
        findings.append(
            Finding(name, "path", "path is not in the image allowlist")
        )
        return findings
    for prefix in FORBIDDEN_IMAGE_DIRS:
        if _is_under(name, prefix):
            findings.append(
                Finding(name, "path", f"forbidden directory: {prefix.rstrip('/')}")
            )
    base = name.rsplit("/", 1)[-1]
    if base == ".env" or base.startswith(".env."):
        findings.append(Finding(name, "path", "environment file"))
    if base in FORBIDDEN_BASENAMES:
        findings.append(Finding(name, "path", f"forbidden file: {base}"))
    if base.endswith(FORBIDDEN_SUFFIXES):
        findings.append(Finding(name, "path", f"forbidden file type: {base}"))
    if "/__pycache__/" in name:
        findings.append(Finding(name, "path", "python bytecode cache"))
    return findings


def _check_artifact_path(name: str) -> list[Finding]:
    findings: list[Finding] = []
    probe = "/" + name
    for part in ARTIFACT_FORBIDDEN_PARTS:
        if part in probe:
            findings.append(
                Finding(name, "path", f"forbidden path component: {part}")
            )
    base = name.rsplit("/", 1)[-1]
    if base == ".env" or base.startswith(".env."):
        findings.append(Finding(name, "path", "environment file"))
    if base in ARTIFACT_FORBIDDEN_BASENAMES:
        findings.append(Finding(name, "path", f"forbidden file: {base}"))
    if base.endswith((".db", ".db-wal", ".db-shm", ".log", ".pyc")):
        findings.append(Finding(name, "path", f"forbidden file type: {base}"))
    return findings


def _needs_pyarmor(name: str) -> bool:
    return (
        name.startswith("app/src/backend/docy/ai/")
        and name.endswith(".py")
        and PYARMOR_RUNTIME_DIR not in name
    )


def _has_pyarmor_marker(head: bytes) -> bool:
    return any(marker in head for marker in PYARMOR_MARKERS)


TEXT_SUFFIXES = (
    ".py",
    ".pyi",
    ".ini",
    ".cfg",
    ".conf",
    ".env",
    ".json",
    ".yaml",
    ".yml",
    ".md",
    ".txt",
    ".sh",
    ".toml",
    ".xml",
    ".html",
    ".js",
    ".ts",
)


def _is_obfuscated_ai_py(path: str) -> bool:
    lowered = path.lower()
    return (
        "/docy/ai/" in lowered
        and lowered.endswith(".py")
        and PYARMOR_RUNTIME_DIR not in lowered
    )


def _should_scan_content(path: str) -> bool:
    lowered = path.lower()
    if "/dist-web/" in lowered or "/web/static/" in lowered:
        return False
    if _is_obfuscated_ai_py(lowered):
        return False
    if lowered.endswith((".so", ".pyc", ".docy")):
        return False
    base = lowered.rsplit("/", 1)[-1]
    if base == ".env" or base.startswith(".env."):
        return True
    return lowered.endswith(TEXT_SUFFIXES)


def _check_internal_ip(path: str) -> bool:
    """Skip internal-IP matches in documentation, tests and built frontend.

    Those files legitimately contain example addresses (for instance a
    TEST-NET example or a numeric constant inside a minified bundle); the
    secret-bearing files are backend source and configuration.
    """
    lowered = path.lower()
    if "/web/static/" in lowered or "/dist-web/" in lowered:
        return False
    if "/frontend/" in lowered:
        return False
    if lowered.startswith("tests/") or "/tests/" in lowered:
        return False
    if lowered.startswith("docs/") or "/docs/" in lowered:
        return False
    base = lowered.rsplit("/", 1)[-1]
    return not base.endswith(
        (".md", ".sample", ".yml", ".yaml", ".js", ".html", ".css", ".json")
    )


def _scan_fileobj(
    path: str,
    fileobj: BinaryIO,
    deny_values: Iterable[DenyValue],
    scan_content: bool = True,
) -> tuple[list[Finding], bytes]:
    if not scan_content:
        return [], fileobj.read(HEAD_SIZE)

    findings: list[Finding] = []
    secret_hits: set[str] = set()
    deny_hits: set[str] = set()
    first = b""
    overlap = b""

    for chunk in iter(lambda: fileobj.read(CHUNK_SIZE), b""):
        if not first:
            first = chunk[:HEAD_SIZE]
        data = overlap + chunk
        for name, pattern in SECRET_PATTERNS:
            if name == "internal_ip" and not _check_internal_ip(path):
                continue
            if name not in secret_hits and pattern.search(data):
                secret_hits.add(name)
                findings.append(Finding(path, "content", f"matched {name}"))
        for item in deny_values:
            marker = f"{item.source}:{item.key}"
            if marker not in deny_hits and item.value in data:
                deny_hits.add(marker)
                findings.append(
                    Finding(
                        path,
                        "content",
                        f"matched configured value from {item.source}:{item.key}",
                    )
                )
        overlap = data[-OVERLAP_SIZE:] if len(data) > OVERLAP_SIZE else data

    return findings, first


def _iter_image_files(tf: tarfile.TarFile) -> Iterable[tuple[str, tarfile.TarInfo]]:
    for member in tf:
        name = _normalize(member.name)
        if not name.startswith(APP_PREFIX):
            continue
        if name == "app/.venv" or name.startswith(VENV_PREFIX):
            continue
        if member.isdir():
            continue
        yield name, member


def scan_tar(
    tf: tarfile.TarFile,
    deny_values: Iterable[DenyValue] = (),
) -> tuple[list[Finding], int]:
    """Scan an exported image tar stream; returns findings and file count."""
    findings: list[Finding] = []
    scanned = 0
    for name, member in _iter_image_files(tf):
        findings.extend(_check_image_path(name))
        if member.issym() or member.islnk():
            continue
        if not member.isfile():
            continue
        fileobj = tf.extractfile(member)
        if fileobj is None:
            continue
        with fileobj:
            file_findings, head = _scan_fileobj(
                name, fileobj, deny_values, _should_scan_content(name)
            )
        findings.extend(file_findings)
        if _needs_pyarmor(name) and not _has_pyarmor_marker(head):
            findings.append(
                Finding(name, "pyarmor", "AI .py file is not pyarmor-obfuscated")
            )
        scanned += 1
    return _dedupe(findings), scanned


def _iter_artifact_zip(zf: zipfile.ZipFile) -> Iterable[tuple[str, BinaryIO]]:
    for info in zf.infolist():
        if info.is_dir():
            continue
        yield _normalize(info.filename), zf.open(info)


def _iter_artifact_tar(tf: tarfile.TarFile) -> Iterable[tuple[str, BinaryIO]]:
    for member in tf:
        if not member.isfile():
            continue
        fileobj = tf.extractfile(member)
        if fileobj is not None:
            yield _normalize(member.name), fileobj


def scan_artifact(
    path: Path,
    deny_values: Iterable[DenyValue] = (),
) -> tuple[list[Finding], int]:
    """Scan a wheel (zip) or sdist (tar) using the artifact deny rules."""
    findings: list[Finding] = []
    scanned = 0
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            for name, fileobj in _iter_artifact_zip(zf):
                findings.extend(_check_artifact_path(name))
                with fileobj:
                    file_findings, _ = _scan_fileobj(
                        name, fileobj, deny_values, _should_scan_content(name)
                    )
                findings.extend(file_findings)
                scanned += 1
    elif tarfile.is_tarfile(path):
        with tarfile.open(path, "r:*") as tf:
            for name, fileobj in _iter_artifact_tar(tf):
                findings.extend(_check_artifact_path(name))
                with fileobj:
                    file_findings, _ = _scan_fileobj(
                        name, fileobj, deny_values, _should_scan_content(name)
                    )
                findings.extend(file_findings)
                scanned += 1
    else:
        raise ScannerError(f"unsupported artifact format: {path}")
    return _dedupe(findings), scanned


def _dedupe(findings: Iterable[Finding]) -> list[Finding]:
    seen: set[tuple[str, str, str]] = set()
    result: list[Finding] = []
    for finding in findings:
        key = (finding.path, finding.check, finding.detail)
        if key not in seen:
            seen.add(key)
            result.append(finding)
    return result


def _is_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(hint in lowered for hint in SECRET_KEY_HINTS)


def _parse_config_lines(path: Path) -> Iterable[DenyValue]:
    section = ""
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key or len(value) < MIN_DENY_VALUE_LENGTH:
            continue
        if value.lower().encode("utf-8") in IGNORED_DENY_VALUES:
            continue
        if not _is_secret_key(key):
            continue
        report_key = f"[{section}] {key}" if section else key
        yield DenyValue(str(path), report_key, value.encode("utf-8"))


def load_deny_values(paths: Iterable[str]) -> list[DenyValue]:
    values: list[DenyValue] = []
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            raise ScannerError(f"deny file not found: {path}")
        values.extend(_parse_config_lines(path))
    return values


def _docker(args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["docker", *args],
            capture_output=True,
            text=True,
            check=check,
        )
    except FileNotFoundError as exc:
        raise ScannerError("docker executable not found") from exc
    except subprocess.CalledProcessError as exc:
        raise ScannerError(
            f"docker {' '.join(args)} failed: {exc.stderr.strip()}"
        ) from exc


def scan_image(
    image: str,
    deny_values: Iterable[DenyValue] = (),
) -> tuple[list[Finding], int]:
    """Export ``image`` without starting it and scan its /app tree."""
    created = _docker(["create", image])
    container_id = created.stdout.strip()
    if not container_id:
        raise ScannerError(f"docker create returned no container id for {image}")
    try:
        process = subprocess.Popen(
            ["docker", "export", container_id],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        try:
            assert process.stdout is not None
            try:
                with tarfile.open(fileobj=process.stdout, mode="r|") as tf:
                    findings, scanned = scan_tar(tf, deny_values)
            except tarfile.TarError as exc:
                raise ScannerError(f"cannot read image tar: {exc}") from exc
        finally:
            return_code = process.wait()
        if return_code != 0:
            raise ScannerError(f"docker export failed for {image}")
        return findings, scanned
    finally:
        _docker(["rm", "-f", container_id], check=False)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Fail when an image or build artifact contains leaked files."
    )
    parser.add_argument(
        "--image",
        default="opendocy/open-docy:latest",
        help="image to scan (ignored when --artifact is given)",
    )
    parser.add_argument(
        "--artifact",
        action="append",
        default=[],
        help="wheel/sdist path to scan; repeatable",
    )
    parser.add_argument(
        "--deny-file",
        action="append",
        default=[],
        help="local settings.ini/.env whose values must not appear; repeatable",
    )
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        deny_values = load_deny_values(args.deny_file)
        findings: list[Finding] = []
        scanned = 0
        if args.artifact:
            for artifact in args.artifact:
                artifact_findings, artifact_scanned = scan_artifact(
                    Path(artifact), deny_values
                )
                findings.extend(artifact_findings)
                scanned += artifact_scanned
            target = "artifact"
        else:
            findings, scanned = scan_image(args.image, deny_values)
            target = args.image
    except ScannerError as exc:
        print(f"SCAN ERROR: {exc}", file=sys.stderr)
        return 2

    findings = _dedupe(findings)
    if args.json:
        print(
            json.dumps(
                {
                    "target": target,
                    "scanned": scanned,
                    "ok": not findings,
                    "findings": [
                        {
                            "path": item.path,
                            "check": item.check,
                            "detail": item.detail,
                        }
                        for item in findings
                    ],
                },
                indent=2,
            )
        )
    else:
        for item in findings[:MAX_PRINTED_FINDINGS]:
            print(f"FAIL [{item.check}] {item.path}: {item.detail}")
        if len(findings) > MAX_PRINTED_FINDINGS:
            remaining = len(findings) - MAX_PRINTED_FINDINGS
            print(f"... {remaining} more finding(s) omitted; use --json for the full list.")
        print(f"Scanned {scanned} file(s); {len(findings)} finding(s).")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
