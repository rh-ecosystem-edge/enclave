"""Integration tests of external registry validation against a real registry.

They need a throwaway registry with TLS and skopeo, provided by
``ci/verification/test_external_registry.sh`` through environment variables, and
are skipped otherwise:

- ``ENCLAVE_TEST_REGISTRY``: registry host:port
- ``ENCLAVE_TEST_REGISTRY_CERT_DIR``: directory holding the registry CA as ca.crt
- ``ENCLAVE_TEST_REGISTRY_BAD_CERT_DIR``: directory holding an unrelated CA

Every image is built locally (one random layer), so no upstream registry is
contacted.
"""

import json
import os
import secrets
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from enclave.tools.cli import cli
from enclave.tools.cluster_resources import ENDPOINT_PLACEHOLDER
from enclave.tools.unit_metadata import pack, write_meta

REGISTRY = os.environ.get("ENCLAVE_TEST_REGISTRY", "")
CERT_DIR = os.environ.get("ENCLAVE_TEST_REGISTRY_CERT_DIR", "")
BAD_CERT_DIR = os.environ.get("ENCLAVE_TEST_REGISTRY_BAD_CERT_DIR", "")
SOURCE = "registry.example.com/fixture"

pytestmark = pytest.mark.skipif(
    not (REGISTRY and CERT_DIR),
    reason="needs ENCLAVE_TEST_REGISTRY (see module docstring)",
)


def _push(layout: Path, reference: str) -> None:
    subprocess.run(
        [
            "skopeo",
            "copy",
            "--dest-cert-dir",
            CERT_DIR,
            f"oci:{layout}",
            f"docker://{reference}",
        ],
        check=True,
        capture_output=True,
    )


def _image(tmp_path: Path, reference: str) -> None:
    """Push a tiny image with random content to ``reference``."""
    source = tmp_path / f"image-{secrets.token_hex(4)}"
    source.mkdir()
    write_meta(source / "meta.json", {"random": secrets.token_hex(8)})
    pack(source, source.with_suffix(".layout"))
    _push(source.with_suffix(".layout"), reference)


def _metadata(
    tmp_path: Path,
    endpoint: str,
    unit: str,
    key: str,
    built_at: str,
    images: list[str],
    *,
    mapped: bool = True,
) -> None:
    """Publish image unit metadata mapping SOURCE to ``endpoint``/fixture."""
    source = tmp_path / f"meta-{unit}-{key}"
    resources = source / "cluster-resources"
    resources.mkdir(parents=True)
    meta: dict[str, Any] = {
        "unit": unit,
        "kind": "images",
        "key": key,
        "built_at": built_at,
        "imageset": {"mirror": {"additionalImages": [{"name": i} for i in images]}},
    }
    write_meta(source / "meta.json", meta)
    if mapped:
        (resources / "itms-oc-mirror.yaml").write_text(
            yaml.safe_dump({
                "apiVersion": "config.openshift.io/v1",
                "kind": "ImageTagMirrorSet",
                "metadata": {"name": "itms-generic-0"},
                "spec": {
                    "imageTagMirrors": [
                        {
                            "source": SOURCE,
                            "mirrors": [f"{ENDPOINT_PLACEHOLDER}/fixture"],
                        }
                    ]
                },
            }),
            encoding="utf-8",
        )
    pack(source, source.with_suffix(".layout"))
    _push(source.with_suffix(".layout"), f"{endpoint}/enclave-metadata/{unit}:{key}")


def _validate(
    tmp_path: Path, endpoint: str, unit: str, key: str, cert_dir: str = CERT_DIR
) -> tuple[int, str, list[dict[str, Any]]]:
    units = tmp_path / f"units-{secrets.token_hex(4)}.json"
    units.write_text(
        json.dumps({"units": [{"name": unit, "kind": "images", "key": key}]}),
        encoding="utf-8",
    )
    authfile = tmp_path / "auth.json"
    authfile.write_text('{"auths": {}}', encoding="utf-8")
    output = tmp_path / f"out-{secrets.token_hex(4)}.json"
    result = CliRunner().invoke(
        cli,
        [
            "validate-units",
            "--units",
            str(units),
            "--endpoint",
            endpoint,
            "--authfile",
            str(authfile),
            "--cert-dir",
            cert_dir,
            "--work-dir",
            str(tmp_path / "work"),
            "--output",
            str(output),
        ],
    )
    outcomes = json.loads(output.read_text(encoding="utf-8")) if output.exists() else []
    return result.exit_code, result.output, outcomes


@pytest.fixture
def endpoint() -> str:
    """A fresh repository prefix per test, so tests never see each other's content."""
    return f"{REGISTRY}/t{secrets.token_hex(4)}"


def test_exact_hit(tmp_path: Path, endpoint: str) -> None:
    """Exact key with every image present is valid."""
    _image(tmp_path, f"{endpoint}/fixture/app:1")
    _metadata(
        tmp_path,
        endpoint,
        "images-core",
        "k1",
        "2026-11-01T00:00:00Z",
        [f"{SOURCE}/app:1"],
    )
    code, output, outcomes = _validate(tmp_path, endpoint, "images-core", "k1")
    assert code == 0, output
    assert outcomes[0]["exact"] is True


def test_other_key_selected(tmp_path: Path, endpoint: str) -> None:
    """Without the exact key, the newest candidate whose images are present is selected."""
    _image(tmp_path, f"{endpoint}/fixture/app:1")
    _metadata(
        tmp_path,
        endpoint,
        "images-core",
        "old",
        "2026-10-01T00:00:00Z",
        [f"{SOURCE}/app:1"],
    )
    _metadata(
        tmp_path,
        endpoint,
        "images-core",
        "new",
        "2026-11-01T00:00:00Z",
        [f"{SOURCE}/app:2"],
    )
    code, output, outcomes = _validate(tmp_path, endpoint, "images-core", "wanted")
    assert code == 0, output
    assert outcomes[0]["selected_key"] == "old"
    assert "not available" in outcomes[0]["rejected"]["new"]


def test_missing_image_fails(tmp_path: Path, endpoint: str) -> None:
    """A unit whose image is not in the registry fails, naming the unit."""
    _metadata(tmp_path, endpoint, "images-core", "k1", "t", [f"{SOURCE}/never:1"])
    code, output, _ = _validate(tmp_path, endpoint, "images-core", "k1")
    assert code == 1
    assert "[FAIL] images-core" in output


def test_unmapped_image_fails(tmp_path: Path, endpoint: str) -> None:
    """A candidate without a mirror for an image is rejected."""
    _image(tmp_path, f"{endpoint}/fixture/app:1")
    _metadata(
        tmp_path, endpoint, "images-core", "k1", "t", [f"{SOURCE}/app:1"], mapped=False
    )
    code, output, _ = _validate(tmp_path, endpoint, "images-core", "k1")
    assert code == 1
    assert "unmapped" in output


def test_no_metadata_fails(tmp_path: Path, endpoint: str) -> None:
    """A unit never built fails before anything changes."""
    code, output, _ = _validate(tmp_path, endpoint, "images-core", "k1")
    assert code == 1
    assert "external-registry.sh build" in output


@pytest.mark.skipif(not BAD_CERT_DIR, reason="needs ENCLAVE_TEST_REGISTRY_BAD_CERT_DIR")
def test_wrong_ca_fails(tmp_path: Path, endpoint: str) -> None:
    """A registry the configured CA does not trust is never accepted."""
    _image(tmp_path, f"{endpoint}/fixture/app:1")
    _metadata(tmp_path, endpoint, "images-core", "k1", "t", [f"{SOURCE}/app:1"])
    code, output, _ = _validate(tmp_path, endpoint, "images-core", "k1", BAD_CERT_DIR)
    assert code == 1
    assert "[FAIL] images-core" in output
