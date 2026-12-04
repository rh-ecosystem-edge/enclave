"""Pack the metadata of a mirroring unit as a plain container image.

The image is an OCI image layout with a single layer holding the unit directory
(``meta.json``, ``imageset.yaml``, ``images.txt`` and ``cluster-resources/``). It
is pushed with ``skopeo copy oci:<layout> docker://<registry>/enclave-metadata/
<unit>:<key>`` and read back with ``oc image extract``, so no tool beyond what
enclave already ships is needed, and any registry accepts it.
"""

import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path
from typing import Any

METADATA_FORMAT_VERSION = 1
METADATA_REPOSITORY = "enclave-metadata"
OCI_LAYER = "application/vnd.oci.image.layer.v1.tar+gzip"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
# Fixed timestamps keep the image digest a function of the content only.
EPOCH = 0


class UnitMetadataError(RuntimeError):
    """Raised when the unit directory is incomplete."""


def _write_blob(blobs: Path, data: bytes) -> tuple[str, int]:
    digest = hashlib.sha256(data).hexdigest()
    (blobs / digest).write_bytes(data)
    return f"sha256:{digest}", len(data)


def _layer(source: Path) -> tuple[bytes, str]:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for path in sorted(source.rglob("*")):
            info = tar.gettarinfo(str(path), arcname=str(path.relative_to(source)))
            info.mtime = EPOCH
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            if path.is_file():
                with path.open("rb") as handle:
                    tar.addfile(info, handle)
            else:
                tar.addfile(info)
    uncompressed = raw.getvalue()
    compressed = io.BytesIO()
    with gzip.GzipFile(fileobj=compressed, mode="wb", mtime=EPOCH) as gz:
        gz.write(uncompressed)
    return compressed.getvalue(), f"sha256:{hashlib.sha256(uncompressed).hexdigest()}"


def pack(source: Path, layout: Path) -> str:
    """Write ``source`` as a one-layer OCI image layout to ``layout``.

    Returns the manifest digest.
    """
    if not (source / "meta.json").is_file():
        raise UnitMetadataError(f"{source} has no meta.json")
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True, exist_ok=True)

    layer, diff_id = _layer(source)
    layer_digest, layer_size = _write_blob(blobs, layer)
    config: dict[str, Any] = {
        "architecture": "amd64",
        "os": "linux",
        "config": {},
        "rootfs": {"type": "layers", "diff_ids": [diff_id]},
    }
    config_digest, config_size = _write_blob(
        blobs, json.dumps(config, sort_keys=True).encode("utf-8")
    )
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {
            "mediaType": OCI_CONFIG,
            "digest": config_digest,
            "size": config_size,
        },
        "layers": [
            {"mediaType": OCI_LAYER, "digest": layer_digest, "size": layer_size}
        ],
    }
    manifest_digest, manifest_size = _write_blob(
        blobs, json.dumps(manifest, sort_keys=True).encode("utf-8")
    )
    (layout / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"}), encoding="utf-8"
    )
    (layout / "index.json").write_text(
        json.dumps({
            "schemaVersion": 2,
            "manifests": [
                {
                    "mediaType": OCI_MANIFEST,
                    "digest": manifest_digest,
                    "size": manifest_size,
                }
            ],
        }),
        encoding="utf-8",
    )
    return manifest_digest


def write_meta(path: Path, meta: dict[str, Any]) -> None:
    """Write ``meta.json`` with the metadata format version."""
    path.write_text(
        json.dumps(
            {"format_version": METADATA_FORMAT_VERSION, **meta},
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def read_meta(path: Path) -> dict[str, Any]:
    """Read and check ``meta.json`` of an extracted metadata image."""
    try:
        meta: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise UnitMetadataError(f"cannot read {path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise UnitMetadataError(f"{path}: expected a JSON object")
    if meta.get("format_version") != METADATA_FORMAT_VERSION:
        raise UnitMetadataError(
            f"{path}: unsupported metadata format {meta.get('format_version')!r}"
        )
    return meta
