"""Integrity tests for the pinned oc-mirror download."""

import hashlib
import tarfile
from collections.abc import Iterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest

from enclave_ci.oc_mirror import resolve_oc_mirror


@pytest.fixture
def archive_url(tmp_path: Path) -> Iterator[str]:
    """Serve a test archive over HTTP without using any external registry."""
    handler = partial(SimpleHTTPRequestHandler, directory=tmp_path)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/oc-mirror.tar.gz"
        finally:
            server.shutdown()
            thread.join()


def test_rejects_download_with_wrong_checksum(tmp_path: Path, archive_url: str) -> None:
    """A corrupt download never reaches the executable or archive cache."""
    (tmp_path / "oc-mirror.tar.gz").write_bytes(b"unexpected archive contents")
    cache = tmp_path / "cache"
    checksum = hashlib.sha256(b"expected archive contents").hexdigest()

    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        resolve_oc_mirror(archive_url, checksum, None, cache, tmp_path, lambda _: None)

    assert list(cache.iterdir()) == []
    assert not (tmp_path / "oc-mirror").exists()


def test_replaces_cached_archive_with_wrong_checksum(
    tmp_path: Path, archive_url: str
) -> None:
    """Download and verify the archive again if its cached copy is corrupt."""
    payload = tmp_path / "test-executable"
    payload.write_bytes(b"verified executable")
    archive = tmp_path / "oc-mirror.tar.gz"
    with tarfile.open(archive, "w:gz") as distribution:
        distribution.add(payload, arcname="oc-mirror")
    data = archive.read_bytes()
    checksum = hashlib.sha256(data).hexdigest()
    cache = tmp_path / "cache"
    cache.mkdir()
    cached = cache / f"{checksum}.tar.gz"
    cached.write_bytes(b"corrupt cache entry")

    binary = resolve_oc_mirror(
        archive_url, checksum, None, cache, tmp_path, lambda _: None
    )

    assert cached.read_bytes() == data
    assert binary.read_bytes() == payload.read_bytes()
