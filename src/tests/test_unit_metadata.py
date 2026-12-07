"""Tests for packing unit metadata as an OCI image layout."""

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path

import pytest

from enclave.tools.unit_metadata import (
    METADATA_FORMAT_VERSION,
    UnitMetadataError,
    pack,
    read_meta,
    write_meta,
)


def _source(root: Path) -> Path:
    source = root / "unit"
    (source / "cluster-resources").mkdir(parents=True)
    write_meta(source / "meta.json", {"unit": "catalog-core", "key": "k"})
    (source / "cluster-resources" / "cs-x.yaml").write_text("kind: CatalogSource\n")
    return source


def test_pack_layout(tmp_path: Path) -> None:
    """The layout holds one gzip layer with the unit files."""
    layout = tmp_path / "layout"
    digest = pack(_source(tmp_path), layout)
    index = json.loads((layout / "index.json").read_text())
    assert index["manifests"][0]["digest"] == digest
    blobs = layout / "blobs" / "sha256"
    manifest_bytes = (blobs / digest.removeprefix("sha256:")).read_bytes()
    assert hashlib.sha256(manifest_bytes).hexdigest() == digest.removeprefix("sha256:")
    manifest = json.loads(manifest_bytes)
    layer = (
        blobs / manifest["layers"][0]["digest"].removeprefix("sha256:")
    ).read_bytes()
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(layer))) as tar:
        assert sorted(tar.getnames()) == [
            "cluster-resources",
            "cluster-resources/cs-x.yaml",
            "meta.json",
        ]
    config = json.loads(
        (blobs / manifest["config"]["digest"].removeprefix("sha256:")).read_bytes()
    )
    assert config["rootfs"]["diff_ids"][0] == (
        "sha256:" + hashlib.sha256(gzip.decompress(layer)).hexdigest()
    )
    assert json.loads((layout / "oci-layout").read_text()) == {
        "imageLayoutVersion": "1.0.0"
    }


def test_pack_is_deterministic(tmp_path: Path) -> None:
    """Packing the same content gives the same digest."""
    source = _source(tmp_path)
    assert pack(source, tmp_path / "a") == pack(source, tmp_path / "b")


def test_pack_requires_meta(tmp_path: Path) -> None:
    """Packing needs meta.json."""
    (tmp_path / "empty").mkdir()
    with pytest.raises(UnitMetadataError, match=r"meta\.json"):
        pack(tmp_path / "empty", tmp_path / "layout")


def test_read_meta(tmp_path: Path) -> None:
    """meta.json round-trips with the format version."""
    path = tmp_path / "meta.json"
    write_meta(path, {"unit": "ocp-4.21.32"})
    assert read_meta(path) == {
        "format_version": METADATA_FORMAT_VERSION,
        "unit": "ocp-4.21.32",
    }


def test_read_meta_errors(tmp_path: Path) -> None:
    """Missing or unsupported metadata fails."""
    with pytest.raises(UnitMetadataError, match="cannot read"):
        read_meta(tmp_path / "missing.json")
    path = tmp_path / "meta.json"
    path.write_text(json.dumps({"format_version": 99}))
    with pytest.raises(UnitMetadataError, match="unsupported"):
        read_meta(path)


def test_read_meta_rejects_non_object(tmp_path: Path) -> None:
    """Metadata that is not a JSON object is rejected."""
    path = tmp_path / "meta.json"
    path.write_text("[]", encoding="utf-8")
    with pytest.raises(UnitMetadataError, match="JSON object"):
        read_meta(path)
