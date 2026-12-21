"""Upload agent packages to S3 and generate the published catalog.

Maintainer tool: this script and agents/packages/ are git-ignored. The files it
writes are published: agents/index.json for programs, agents/README.md for people
and agents/logos/.

Packages live in agents/packages/<Category>/*.docy; the folder name becomes the
category in the catalog. Each package is hashed, uploaded with the [S3]
credentials of an ini file (settings.ini by default) and downloaded back without
credentials. Its url, sha256 and size enter the catalog only after that check
passes.

A package's logo is the image next to it with the same name (Foo.docy, Foo.png),
or else the logo inside the package. Agents without one show logos/default.svg.

Usage, from the repository root:

    python agents/upload_packages.py --dry-run
    python agents/upload_packages.py --bucket my-public-bucket
    python agents/upload_packages.py --conf-file other.ini

Object keys are agents/<Category>/<id>/<hash>/<id>.docy, with spaces in the category
replaced by underscores. The hash means the content behind a published URL never
changes, so a catalog shipped in an older release stays valid. Moving a package to
another folder uploads it again under a new URL; the old URL keeps working. Catalog
entries without a local package are kept; delete them from index.json by hand and
rerun. README.md is regenerated on every run.
"""

import argparse
import configparser
import hashlib
import html
import io
import ipaddress
import json
import os
import re
import sys
import urllib.request
import zipfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import boto3
import requests
from boto3.exceptions import S3UploadFailedError
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image, ImageOps

AGENTS_DIR = Path(__file__).resolve().parent
PACKAGES_DIR = AGENTS_DIR / "packages"
INDEX_PATH = AGENTS_DIR / "index.json"
README_PATH = AGENTS_DIR / "README.md"
LOGOS_DIR = AGENTS_DIR / "logos"
DEFAULT_CONF_FILE = AGENTS_DIR.parent / "settings.ini"

SCHEMA_VERSION = 1
FORMAT_VERSION = 1  # .docy manifest version the open-source importer accepts
MAX_PACKAGE_BYTES = 200 * 1024 * 1024  # same cap as the package format
KEY_PREFIX = "agents"
LOGO_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp", ".gif")  # raster only, like the importer
LOGO_PIXELS = 256
DESCRIPTION_CHARS = 300  # in the README; index.json keeps the full text
CHUNK_BYTES = 1024 * 1024

README_INTRO = """\
<!-- Generated from index.json. Changes made here are overwritten. -->

# Agent catalog

Ready-made agents exported from Docy AI. Download a package, then import it into Open Docy:

```bash
uv run docy agent import --file my-agent.docy --email user@example.com
```

The agent appears in that user's personal workspace. See
[what an import keeps](../README.md#open-docy-vs-docy-ai). To check a download, compare its
SHA-256 with the `sha256` in [index.json](index.json).
"""


class UploadError(Exception):
    """A problem the maintainer has to fix; printed without a traceback."""


@dataclass(frozen=True)
class S3Target:
    bucket: str
    region: str
    endpoint_url: str | None  # None means AWS
    public_base_url: str
    access_key_id: str = field(repr=False)
    secret_access_key: str = field(repr=False)


@dataclass(frozen=True)
class Package:
    path: Path
    category: str
    id: str
    name: str
    description: str
    updated_at: str
    size: int
    sha256: str
    logo_png: bytes | None = field(repr=False)

    @property
    def key(self) -> str:
        category = "_".join(self.category.split())
        return f"{KEY_PREFIX}/{category}/{self.id}/{self.sha256[:12]}/{self.id}.docy"


# ── configuration ───────────────────────────────────────────────


def load_target(args: argparse.Namespace) -> S3Target:
    if not args.conf_file.is_file():
        raise UploadError(f"Config file not found: {args.conf_file}")
    parser = configparser.ConfigParser()  # same parser as the server, so % is read alike
    parser.read(args.conf_file, encoding="utf-8-sig")
    if not parser.has_section("S3"):
        raise UploadError(f"No [S3] section in {args.conf_file}")

    def setting(name: str, default: str = "") -> str:
        return parser.get("S3", name, fallback=default).strip()

    # Same rule as the server: the endpoint only applies to S3-compatible drivers.
    driver = setting("driver_type", "s3").lower()
    if driver == "local":
        raise UploadError(f"[S3] driver_type is local in {args.conf_file}; no S3 is configured")
    endpoint_url = "" if driver == "s3" else setting("endpoint_url").rstrip("/")

    bucket = args.bucket or setting("bucket")
    region = args.region or setting("aws_default_region")
    access_key_id = setting("aws_access_key_id")
    secret_access_key = setting("aws_secret_access_key")
    if not (bucket and region and access_key_id and secret_access_key):
        raise UploadError(
            f"[S3] in {args.conf_file} needs bucket, aws_default_region, "
            "aws_access_key_id and aws_secret_access_key"
        )
    return S3Target(
        bucket=bucket,
        region=region,
        endpoint_url=endpoint_url or None,
        public_base_url=(
            args.public_base_url.rstrip("/")
            if args.public_base_url
            else default_public_base_url(bucket, region, endpoint_url)
        ),
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
    )


def default_public_base_url(bucket: str, region: str, endpoint_url: str) -> str:
    if endpoint_url:
        return f"{endpoint_url}/{bucket}"
    domain = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    if "." in bucket:  # the wildcard TLS certificate does not cover dotted bucket names
        return f"https://s3.{region}.{domain}/{bucket}"
    return f"https://{bucket}.s3.{region}.{domain}"


def is_private_url(url: str) -> bool:
    """True when users outside this network cannot open the URL."""
    host = urlsplit(url).hostname or ""
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return "." not in host or host.endswith((".local", ".lan", ".internal", ".localhost"))


def proxies_for(url: str) -> dict[str, str]:
    """System proxies for public hosts; none for LAN hosts, which a proxy cannot reach."""
    if is_private_url(url):
        return {}
    return {k: v for k, v in urllib.request.getproxies().items() if k in ("http", "https")}


# ── packages ────────────────────────────────────────────────────


def package_id(manifest: dict[str, Any]) -> str:
    """URL-safe id from the agent name; names with non-ASCII letters use the agent id."""
    name = manifest["name"]
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    if not slug or any(ch.isalnum() and not ch.isascii() for ch in name):
        return f"agent-{manifest['source_agent_id']}"
    return slug


def read_logo(
    path: Path, archive: zipfile.ZipFile, manifest: dict[str, Any]
) -> bytes | None:
    """Logo as a small PNG: the image next to the package, else the one inside it."""
    beside = next((p for s in LOGO_SUFFIXES if (p := path.with_suffix(s)).is_file()), None)
    if beside:
        source, data = beside.name, beside.read_bytes()
    elif manifest.get("logo_asset"):
        source, data = manifest["logo_asset"], archive.read(manifest["logo_asset"])
    else:
        return None
    try:
        with Image.open(io.BytesIO(data)) as image:
            logo = ImageOps.exif_transpose(image).convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise UploadError(f"logo {source} is not a readable image") from exc
    logo.thumbnail((LOGO_PIXELS, LOGO_PIXELS))
    buffer = io.BytesIO()
    logo.save(buffer, "PNG", optimize=True)
    return buffer.getvalue()


def read_package(path: Path) -> Package:
    size = path.stat().st_size
    if size > MAX_PACKAGE_BYTES:
        raise UploadError(f"{size:,} bytes, over the 200 MB package limit")
    try:
        with zipfile.ZipFile(path) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            archive.getinfo("agent.json")
            logo_png = read_logo(path, archive, manifest)
        if manifest["format_version"] != FORMAT_VERSION:
            raise UploadError(f"unsupported format_version {manifest['format_version']}")
        exported_at = datetime.fromisoformat(manifest["exported_at"]).astimezone(UTC)
        with path.open("rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        return Package(
            path=path,
            category=path.parent.name,
            id=package_id(manifest),
            name=manifest["name"],
            description=manifest.get("description") or "",
            updated_at=exported_at.date().isoformat(),
            size=size,
            sha256=sha256,
            logo_png=logo_png,
        )
    except (zipfile.BadZipFile, KeyError, TypeError, ValueError) as exc:
        raise UploadError(f"not a valid .docy package ({type(exc).__name__}: {exc})") from exc


def read_packages() -> list[Package]:
    """Read and check every package before anything is uploaded."""
    packages: dict[str, Package] = {}
    problems: list[str] = []
    for path in sorted(PACKAGES_DIR.rglob("*.docy")):
        label = path.relative_to(PACKAGES_DIR).as_posix()
        if path.parent.parent != PACKAGES_DIR:
            problems.append(f"{label}: move it to agents/packages/<Category>/")
            continue
        try:
            package = read_package(path)
        except UploadError as exc:
            problems.append(f"{label}: {exc}")
            continue
        if package.id in packages:
            other = packages[package.id].path.relative_to(PACKAGES_DIR).as_posix()
            problems.append(f"{label}: same agent as {other} ({package.id}); keep one")
            continue
        packages[package.id] = package
    if problems:
        raise UploadError("Nothing uploaded. Fix these packages first:\n  " + "\n  ".join(problems))
    if not packages:
        raise UploadError(f"No .docy files in {PACKAGES_DIR}")
    return list(packages.values())


# ── S3 ──────────────────────────────────────────────────────────


def make_client(target: S3Target) -> Any:
    return boto3.client(
        "s3",
        region_name=target.region,
        endpoint_url=target.endpoint_url,
        aws_access_key_id=target.access_key_id,
        aws_secret_access_key=target.secret_access_key,
        config=Config(
            signature_version="s3v4",
            s3=None if target.endpoint_url else {"addressing_style": "virtual"},
            connect_timeout=10,
            read_timeout=60,
            retries={"mode": "standard", "max_attempts": 3},
            proxies=proxies_for(target.endpoint_url or "https://amazonaws.com"),
            # Checksum trailers break some S3-compatible services; every package is
            # hashed again after download instead.
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


def in_bucket(client: Any, bucket: str, package: Package) -> bool:
    try:
        head = client.head_object(Bucket=bucket, Key=package.key)
    except ClientError as exc:
        # S3 answers 403 for a missing key when the user may not list the bucket.
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] in (403, 404):
            return False
        raise
    return (
        head["ContentLength"] == package.size
        and head["Metadata"].get("sha256") == package.sha256
    )


def upload(client: Any, bucket: str, package: Package) -> bool:
    """Upload the package unless the bucket has it. Returns True when it was uploaded."""
    try:
        if in_bucket(client, bucket, package):
            return False
        client.upload_file(
            str(package.path),
            bucket,
            package.key,
            ExtraArgs={
                "ContentType": "application/octet-stream",
                "ContentDisposition": f'attachment; filename="{package.id}.docy"',
                "CacheControl": "public, max-age=31536000, immutable",
                "Metadata": {"sha256": package.sha256},
            },
        )
    except (BotoCoreError, ClientError, S3UploadFailedError) as exc:
        raise UploadError(f"upload to bucket {bucket} failed: {exc}") from exc
    return True


def make_public_session(target: S3Target) -> requests.Session:
    session = requests.Session()
    session.trust_env = False  # no .netrc credentials: the check must be anonymous
    session.proxies = proxies_for(target.public_base_url)
    session.headers["Accept-Encoding"] = "identity"
    return session


def verify_public(
    session: requests.Session, url: str, target: S3Target, package: Package, *, full: bool
) -> None:
    """Fetch the URL the way a user would. ``full`` also hashes the downloaded bytes."""
    try:
        with session.get(url, stream=True, timeout=(10, 60)) as response:
            if response.status_code != 200:
                raise UploadError(
                    f"uploaded, but anonymous download returned HTTP {response.status_code}. "
                    "The bucket must allow public s3:GetObject on "
                    f"arn:aws:s3:::{target.bucket}/{KEY_PREFIX}/* (that prefix only). URL: {url}"
                )
            if not full:
                if response.headers.get("Content-Length") != str(package.size):
                    raise UploadError(f"wrong size behind {url}")
                return
            digest = hashlib.sha256()
            for chunk in response.iter_content(CHUNK_BYTES):
                digest.update(chunk)
    except requests.RequestException as exc:
        raise UploadError(f"uploaded, but anonymous download failed: {exc}") from exc
    if digest.hexdigest() != package.sha256:
        raise UploadError(f"sha256 mismatch behind {url}; delete the object and run again")


# ── catalog ─────────────────────────────────────────────────────


def load_index() -> dict[str, Any]:
    if not INDEX_PATH.is_file():
        return {"schema_version": SCHEMA_VERSION, "updated_at": None, "agents": []}
    try:
        index = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise UploadError(f"{INDEX_PATH} is not valid JSON: {exc}") from exc
    if index.get("schema_version") != SCHEMA_VERSION:
        raise UploadError(f"{INDEX_PATH} has an unsupported schema_version")
    return index


def catalog_entry(current: dict[str, Any], package: Package, url: str) -> dict[str, Any]:
    generated = {
        "id": package.id,
        "name": package.name,
        "description": package.description,
        "category": package.category,
        "logo": f"logos/{package.id}.png" if package.logo_png else current.get("logo"),
        "file": f"{package.id}.docy",
        "url": url,
        "sha256": package.sha256,
        "size": package.size,
        "format_version": FORMAT_VERSION,
        "updated_at": package.updated_at,
    }
    return generated | {key: value for key, value in current.items() if key not in generated}


def save_index(index: dict[str, Any], entries: dict[str, dict[str, Any]]) -> bool:
    """Write the catalog if an entry changed. Returns True when the file was written."""
    agents = [entries[agent_id] for agent_id in sorted(entries)]
    if agents == index["agents"]:
        return False
    index["agents"] = agents
    index["updated_at"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    text = json.dumps(index, ensure_ascii=False, indent=2) + "\n"
    return write_if_changed(INDEX_PATH, text.encode())


def write_if_changed(path: Path, data: bytes) -> bool:
    """Replace the file in one step. Returns False when it already had this content."""
    if path.is_file() and path.read_bytes() == data:
        return False
    path.parent.mkdir(exist_ok=True)
    temp_path = path.with_name(path.name + ".tmp")
    temp_path.write_bytes(data)
    os.replace(temp_path, path)
    return True


def one_line(text: str, limit: int) -> str:
    """HTML-escaped single line. A blank line would end the HTML table in the README."""
    text = " ".join(text.split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return html.escape(text)


def format_size(size: int) -> str:
    return f"{size / 1024:.0f} KB" if size < 1024**2 else f"{size / 1024**2:.1f} MB"


def render_readme(agents: list[dict[str, Any]]) -> str:
    """The page GitHub shows for the agents/ folder, grouped by category.

    The tables are HTML because names and descriptions are free text: escaping covers
    them completely, while Markdown cells would still interpret |, [ and *.
    """
    parts = [README_INTRO]
    categories = {agent["category"] for agent in agents}
    for category in sorted(categories, key=lambda name: (name == "Others", name.lower())):
        parts.append(f"\n## {category}\n\n<table>\n")
        members = [agent for agent in agents if agent["category"] == category]
        for agent in sorted(members, key=lambda agent: agent["name"].lower()):
            logo = html.escape(agent["logo"] or "logos/default.svg")
            parts.append(
                f'<tr>\n<td width="76"><img src="{logo}" width="48" alt=""></td>\n'
                f"<td><b>{one_line(agent['name'], 100)}</b><br>"
                f"{one_line(agent['description'], DESCRIPTION_CHARS)}</td>\n"
                f'<td width="110"><a href="{html.escape(agent["url"])}">Download</a><br>'
                f"{format_size(agent['size'])}</td>\n</tr>\n"
            )
        parts.append("</table>\n")
    return "".join(parts)


# ── command line ────────────────────────────────────────────────


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upload agents/packages/<Category>/*.docy to S3 and update the catalog."
    )
    parser.add_argument(
        "--conf-file", type=Path, default=DEFAULT_CONF_FILE,
        help="ini file with an [S3] section (default: settings.ini)",
    )
    parser.add_argument("--bucket", help="target bucket (default: [S3] bucket)")
    parser.add_argument("--region", help="bucket region (default: [S3] aws_default_region)")
    parser.add_argument(
        "--public-base-url", help="download URL prefix, e.g. a CDN domain (default: bucket URL)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print URLs and hashes, upload and write nothing"
    )
    parser.add_argument(
        "--allow-private-url", action="store_true",
        help="accept a LAN or localhost download URL (testing only)",
    )
    return parser.parse_args(argv)


def report(package: Package, entry: dict[str, Any], status: str) -> None:
    print(f"{package.id}  [{status}]")
    print(f"  category  {package.category}")
    print(f"  logo      {entry['logo'] or f'default (no {package.path.stem}.png)'}")
    print(f"  url       {entry['url']}")
    print(f"  sha256    {package.sha256}")
    print(f"  size      {package.size:,} bytes", flush=True)


def run(args: argparse.Namespace) -> None:
    target = load_target(args)
    packages = read_packages()
    index = load_index()
    entries = {entry["id"]: entry for entry in index["agents"]}
    urls = {
        package.id: f"{target.public_base_url}/{quote(package.key)}" for package in packages
    }

    if is_private_url(target.public_base_url) and not args.allow_private_url:
        message = f"{target.public_base_url} cannot be opened from the internet"
        if not args.dry_run:
            raise UploadError(
                f"Nothing uploaded: {message}. Use --conf-file or --public-base-url for a public "
                "bucket, or --allow-private-url to test."
            )
        print(f"WARNING: {message}.")
    if args.dry_run:
        for package in packages:
            entry = catalog_entry(entries.get(package.id, {}), package, urls[package.id])
            report(package, entry, "dry run")
        return

    client = make_client(target)
    session = make_public_session(target)
    uploaded = 0
    failure: UploadError | None = None
    for package in packages:
        url = urls[package.id]
        current = entries.get(package.id, {})
        published = current.get("url") == url and current.get("sha256") == package.sha256
        try:
            is_new = upload(client, target.bucket, package)
            verify_public(session, url, target, package, full=not published)
        except UploadError as exc:
            # Stop here but keep the finished packages: a rerun skips them.
            failure = UploadError(f"{package.id}: {exc}")
            break
        uploaded += is_new
        entry = entries[package.id] = catalog_entry(current, package, url)
        if package.logo_png:
            write_if_changed(LOGOS_DIR / f"{package.id}.png", package.logo_png)
        report(package, entry, "uploaded" if is_new else "already in bucket")

    changed = save_index(index, entries)
    if index["agents"]:
        write_if_changed(README_PATH, render_readme(index["agents"]).encode())
    print(
        f"\n{uploaded} uploaded, {len(entries)} agents in {INDEX_PATH.name} "
        f"({'updated' if changed else 'unchanged'})"
    )
    if failure:
        raise failure


def main(argv: list[str] | None = None) -> int:
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")
    args = parse_args(argv)
    try:
        run(args)
    except UploadError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    except configparser.Error as exc:
        # Its message can quote the raw value, which may be the secret key.
        print(f"ERROR: cannot parse {args.conf_file}: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
