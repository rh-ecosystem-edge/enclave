"""Tests for mirroring selected units from the external registry to Quay Enterprise."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner

from enclave.tools.cli import cli
from enclave.tools.cluster_resources import ENDPOINT_PLACEHOLDER
from enclave.tools.quay_mirror import (
    QuayMirrorError,
    internal_imageset,
    release_copies,
    release_mirror_sets,
)

ENDPOINT = "reg.example.com:8443/enclave"
QUAY = "registry-quay-quay-enterprise.apps.mgmt.example.com"
D1 = "sha256:" + "1" * 64
D2 = "sha256:" + "2" * 64
D3 = "sha256:" + "3" * 64


def _unit(
    root: Path, name: str, meta: dict[str, Any], files: dict[str, Any] | None = None
) -> Path:
    directory = root / name / "key"
    (directory / "cluster-resources").mkdir(parents=True)
    (directory / "meta.json").write_text(
        json.dumps({"format_version": 1, "unit": name, **meta})
    )
    for file_name, doc in (files or {}).items():
        (directory / "cluster-resources" / file_name).write_text(yaml.safe_dump(doc))
    return directory


def _selected(root: Path, directories: list[Path]) -> Path:
    path = root / "selected.json"
    path.write_text(
        json.dumps([{"unit": d.parent.name, "directory": str(d)} for d in directories])
    )
    return path


@pytest.fixture
def selected(tmp_path: Path) -> Path:
    """Selected catalog, image and OCP units."""
    catalog = _unit(
        tmp_path,
        "catalog-core",
        {
            "kind": "catalog",
            "catalog": {
                "target_catalog": "redhat/redhat-operator-index",
                "source_tag": "v4.21",
                "digest": D1,
            },
            "imageset": {
                "mirror": {
                    "operators": [
                        {"catalog": "x", "packages": [{"name": "quay-operator"}]}
                    ],
                    "blockedImages": [
                        {"name": "registry.redhat.io/quay/quay-builder-rhel8"}
                    ],
                }
            },
        },
    )
    images = _unit(
        tmp_path,
        "images-core",
        {
            "kind": "images",
            "imageset": {
                "mirror": {
                    "additionalImages": [{"name": "registry.redhat.io/ubi8/ubi:latest"}]
                }
            },
        },
    )
    ocp = _unit(
        tmp_path,
        "ocp-4.21.32",
        {
            "kind": "ocp",
            "imageset": {"mirror": {}},
            "release": {"version": "4.21.32", "digest": D2},
            "graph_image_digest": D3,
        },
        {
            "idms-oc-mirror.yaml": {
                "kind": "ImageDigestMirrorSet",
                "metadata": {"name": "idms-release-0"},
                "spec": {
                    "imageDigestMirrors": [
                        {
                            "source": "quay.io/openshift-release-dev/ocp-release",
                            "mirrors": [
                                f"{ENDPOINT_PLACEHOLDER}/openshift/release-images"
                            ],
                        },
                        {
                            "source": "quay.io/openshift-release-dev/ocp-v4.0-art-dev",
                            "mirrors": [f"{ENDPOINT_PLACEHOLDER}/openshift/release"],
                        },
                    ]
                },
            }
        },
    )
    Path(f"{ocp}.check").mkdir()
    Path(f"{ocp}.check/release-info.json").write_text(
        json.dumps({
            "references": {
                "spec": {
                    "tags": [
                        {
                            "from": {
                                "name": f"quay.io/openshift-release-dev/ocp-v4.0-art-dev@{D1}"
                            }
                        }
                    ]
                }
            }
        }),
        encoding="utf-8",
    )
    return _selected(tmp_path, [catalog, images, ocp])


def test_internal_imageset(selected: Path) -> None:
    """Catalogs by digest under their source tag, plus the listed images."""
    imageset = internal_imageset(selected, ENDPOINT)
    mirror = imageset["mirror"]
    assert mirror["operators"] == [
        {
            "catalog": f"{ENDPOINT}/redhat/redhat-operator-index@{D1}",
            "targetCatalog": "redhat/redhat-operator-index",
            "targetTag": "v4.21",
            "packages": [{"name": "quay-operator"}],
        }
    ]
    assert mirror["additionalImages"] == [
        {"name": "registry.redhat.io/ubi8/ubi:latest"}
    ]
    assert mirror["blockedImages"] == [
        {"name": "registry.redhat.io/quay/quay-builder-rhel8"}
    ]
    assert "platform" not in mirror


def test_internal_imageset_units_filter(selected: Path) -> None:
    """Only the requested units are mirrored."""
    mirror = internal_imageset(selected, ENDPOINT, ["images-core"])["mirror"]
    assert set(mirror) == {"additionalImages"}


def test_release_copies(selected: Path, tmp_path: Path) -> None:
    """Release, components and graph image are copied to the LZ mode Quay paths."""
    copies = release_copies(selected, ENDPOINT, QUAY, tmp_path / "work")
    assert copies == sorted([
        (
            f"{ENDPOINT}/openshift/release-images@{D2}",
            f"{QUAY}/openshift/release-images:4.21.32-x86_64",
        ),
        (
            f"{ENDPOINT}/openshift/release@{D1}",
            f"{QUAY}/openshift/release:sha256-{'1' * 64}",
        ),
        (
            f"{ENDPOINT}/openshift/graph-image@{D3}",
            f"{QUAY}/openshift/graph-image:latest",
        ),
    ])


def test_release_copies_unmapped(tmp_path: Path) -> None:
    """A release the unit mirror sets do not map fails."""
    ocp = _unit(
        tmp_path,
        "ocp-4.21.32",
        {
            "kind": "ocp",
            "imageset": {},
            "release": {"version": "4.21.32", "digest": D2},
        },
    )
    Path(f"{ocp}.check").mkdir()
    Path(f"{ocp}.check/release-info.json").write_text(json.dumps({}), encoding="utf-8")
    with pytest.raises(QuayMirrorError, match="no mirror"):
        release_copies(_selected(tmp_path, [ocp]), ENDPOINT, QUAY, tmp_path / "work")


def test_selected_errors(tmp_path: Path) -> None:
    """Unreadable or unselected outcomes fail."""
    with pytest.raises(QuayMirrorError, match="cannot read"):
        internal_imageset(tmp_path / "missing.json", ENDPOINT)
    path = tmp_path / "selected.json"
    path.write_text(json.dumps([{"unit": "catalog-core", "directory": None}]))
    with pytest.raises(QuayMirrorError, match="no selected metadata"):
        internal_imageset(path, ENDPOINT)


def test_release_mirror_sets() -> None:
    """Release mirror sets keep oc-mirror's names and point at Quay."""
    sets = release_mirror_sets(QUAY)
    assert sets["idms"]["metadata"]["name"] == "idms-release-0"
    assert sets["itms"]["spec"]["imageTagMirrors"][0]["mirrors"] == [
        f"{QUAY}/openshift/release-images"
    ]


def test_quay_cli(selected: Path, tmp_path: Path) -> None:
    """The CLI writes the imageset, the copy list and the release mirror sets."""
    output = tmp_path / "isc.yaml"
    result = CliRunner().invoke(
        cli,
        [
            "quay-imageset",
            "--selected",
            str(selected),
            "--endpoint",
            ENDPOINT,
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    assert yaml.safe_load(output.read_text())["kind"] == "ImageSetConfiguration"

    sets_dir = tmp_path / "sets"
    sets_dir.mkdir()
    (sets_dir / "idms-oc-mirror.yaml").write_text(
        yaml.safe_dump_all([
            {"kind": "ImageDigestMirrorSet", "metadata": {"name": "idms-operator-0"}},
            {"kind": "ImageDigestMirrorSet", "metadata": {"name": "idms-release-0"}},
        ])
    )
    copies = tmp_path / "copies.txt"
    result = CliRunner().invoke(
        cli,
        [
            "quay-release-copies",
            "--selected",
            str(selected),
            "--endpoint",
            ENDPOINT,
            "--quay",
            QUAY,
            "--work-dir",
            str(tmp_path / "work"),
            "--output",
            str(copies),
            "--mirror-sets-dir",
            str(sets_dir),
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(copies.read_text().splitlines()) == 3
    idms = list(yaml.safe_load_all((sets_dir / "idms-oc-mirror.yaml").read_text()))
    assert [d["metadata"]["name"] for d in idms] == [
        "idms-operator-0",
        "idms-release-0",
    ]
    assert idms[1]["spec"]["imageDigestMirrors"][0]["mirrors"] == [
        f"{QUAY}/openshift/release"
    ]
    assert (sets_dir / "itms-oc-mirror.yaml").is_file()


def test_quay_cli_errors(tmp_path: Path) -> None:
    """The CLI reports unreadable selections."""
    bad = tmp_path / "selected.json"
    bad.write_text("[")
    for command in (
        [
            "quay-imageset",
            "--selected",
            str(bad),
            "--endpoint",
            "e",
            "--output",
            str(tmp_path / "o"),
        ],
        [
            "quay-release-copies",
            "--selected",
            str(bad),
            "--endpoint",
            "e",
            "--quay",
            "q",
            "--work-dir",
            str(tmp_path / "w"),
            "--output",
            str(tmp_path / "o"),
            "--mirror-sets-dir",
            str(tmp_path / "s"),
        ],
    ):
        result = CliRunner().invoke(cli, command)
        assert result.exit_code != 0
        assert "cannot read" in result.output


def test_release_copies_single_graph(selected: Path, tmp_path: Path) -> None:
    """Several OCP units publish exactly one graph image, the newest build's."""
    outcomes = json.loads(selected.read_text(encoding="utf-8"))
    ocp = Path(next(o["directory"] for o in outcomes if o["unit"] == "ocp-4.21.32"))
    meta = json.loads((ocp / "meta.json").read_text(encoding="utf-8"))
    newer = _unit(
        tmp_path,
        "ocp-4.21.33",
        {
            **{k: v for k, v in meta.items() if k not in {"unit", "format_version"}},
            "release": {"version": "4.21.33", "digest": D2},
            "graph_image_digest": D1,
            "built_at": "2026-12-01T00:00:00Z",
        },
        {
            "idms-oc-mirror.yaml": yaml.safe_load(
                (ocp / "cluster-resources" / "idms-oc-mirror.yaml").read_text(
                    encoding="utf-8"
                )
            )
        },
    )
    Path(f"{newer}.check").mkdir()
    Path(f"{newer}.check/release-info.json").write_text("{}", encoding="utf-8")
    meta["built_at"] = "2026-11-01T00:00:00Z"
    (ocp / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    outcomes.append({"unit": "ocp-4.21.33", "directory": str(newer)})
    selected.write_text(json.dumps(outcomes), encoding="utf-8")
    graphs = [
        c
        for c in release_copies(selected, ENDPOINT, QUAY, tmp_path / "work")
        if "graph-image" in c[1]
    ]
    assert graphs == [
        (
            f"{ENDPOINT}/openshift/graph-image@{D1}",
            f"{QUAY}/openshift/graph-image:latest",
        )
    ]
