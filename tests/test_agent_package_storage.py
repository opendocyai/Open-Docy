"""Storage failure handling for agent package export/import.

A storage outage must not look like a missing file: the export should fail
fast with a clear "storage unavailable" error instead of reporting a dangling
reference, and the S3 client must not fall back to botocore's 60s connect
timeout with legacy retries.
"""

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from docy.core.storage_drivers.local_storage import LocalStorage
from docy.core.storage_drivers.s3 import S3Client
from docy.exceptions.exception import (
    AgentPackageStorageUnavailable,
    RequestError,
)
from docy.services.agent import agent_package

MISSING_KEY_ERROR = ClientError(
    {"Error": {"Code": "NoSuchKey", "Message": "The specified key does not exist."}},
    "GetObject",
)


def _transport_error() -> EndpointConnectionError:
    return EndpointConnectionError(endpoint_url="http://192.168.0.114:9000")


class _RaisingBotoClient:
    def __init__(self, exc):
        self.exc = exc

    def download_fileobj(self, **kwargs):
        raise self.exc


class _FakeStorage:
    """Stands in for default_s3_client; records how it was called."""

    def __init__(self, exc=None, data=None):
        self.exc = exc
        self.data = data
        self.calls = []

    def download_file_to_stream(self, key, raise_on_error=False):
        self.calls.append((key, raise_on_error))
        if self.exc is not None:
            raise self.exc
        return self.data


def test_s3_client_fails_fast_when_endpoint_unreachable():
    config = S3Client().client.meta.config
    assert config.connect_timeout == 10
    assert config.read_timeout == 60
    assert config.retries["total_max_attempts"] == 3


def test_s3_download_returns_none_for_missing_object():
    client = S3Client()
    client.client = _RaisingBotoClient(MISSING_KEY_ERROR)
    assert client.download_file_to_stream("default/missing.pdf", raise_on_error=True) is None


def test_s3_download_reraises_transport_error_only_when_asked():
    client = S3Client()
    client.client = _RaisingBotoClient(_transport_error())

    # Default stays lenient: existing callers keep getting None.
    assert client.download_file_to_stream("default/a.pdf") is None

    with pytest.raises(EndpointConnectionError):
        client.download_file_to_stream("default/a.pdf", raise_on_error=True)


class _NodeOpener:
    """LocalStorage.client stand-in whose node.open() raises ``exc``."""

    def __init__(self, exc):
        self.exc = exc

    def node(self, path):
        exc = self.exc

        class _Node:
            def open(self, mode):
                raise exc

        return _Node()


def test_local_download_returns_none_for_missing_file():
    storage = LocalStorage.__new__(LocalStorage)
    storage.client = _NodeOpener(FileNotFoundError("missing"))
    assert storage.download_file_to_stream("default/missing.pdf", raise_on_error=True) is None


def test_local_download_masks_io_error_unless_asked():
    storage = LocalStorage.__new__(LocalStorage)
    storage.client = _NodeOpener(PermissionError("denied"))

    assert storage.download_file_to_stream("default/a.pdf") is None

    with pytest.raises(PermissionError):
        storage.download_file_to_stream("default/a.pdf", raise_on_error=True)


async def test_try_download_missing_file_is_skipped(monkeypatch):
    storage = _FakeStorage(data=None)
    monkeypatch.setattr(agent_package, "default_s3_client", storage)

    assert await agent_package._try_download("default/missing.pdf") is None
    assert storage.calls == [("default/missing.pdf", True)]


async def test_try_download_transport_error_is_reported(monkeypatch):
    storage = _FakeStorage(exc=_transport_error())
    monkeypatch.setattr(agent_package, "default_s3_client", storage)

    with pytest.raises(AgentPackageStorageUnavailable) as info:
        await agent_package._try_download("default/a.pdf")
    assert isinstance(info.value.__cause__, EndpointConnectionError)


async def test_download_or_raise_missing_file_still_raises_request_error(monkeypatch):
    monkeypatch.setattr(
        agent_package, "default_s3_client", _FakeStorage(data=None)
    )

    with pytest.raises(RequestError, match="Storage file missing"):
        await agent_package._download_or_raise("default/missing.pdf")


async def test_download_or_raise_transport_error_is_reported(monkeypatch):
    monkeypatch.setattr(
        agent_package, "default_s3_client", _FakeStorage(exc=_transport_error())
    )

    with pytest.raises(AgentPackageStorageUnavailable) as info:
        await agent_package._download_or_raise("default/a.pdf")
    assert isinstance(info.value.__cause__, EndpointConnectionError)
