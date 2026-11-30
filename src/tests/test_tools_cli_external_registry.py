"""CLI tests for the external registry ``enclave tools`` commands."""

import json
from pathlib import Path

import yaml
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave.tools import image_presence
from enclave.tools.cli import cli

DIGEST = "sha256:" + "d" * 64

RENDER_INPUT = {
    "oc_mirror_version": "4.21.32",
    "openshift_versions": ["4.21.32"],
    "catalogs": {
        "rh_operator_catalog": "registry.redhat.io/redhat/redhat-operator-index",
        "rh_operator_catalog_version": "v4.21",
        "mirror_rh_operator_catalog": "redhat-operator-index",
    },
    "operators": [
        {"name": "quay-operator", "channel": "stable-3.18", "version": "3.18.2"}
    ],
    "plugins": [
        {
            "name": "lvms",
            "operators": [
                {"name": "lvms-operator", "channel": "stable-4.21", "version": "4.21.2"}
            ],
        }
    ],
}

IDMS = {
    "apiVersion": "config.openshift.io/v1",
    "kind": "ImageDigestMirrorSet",
    "metadata": {"name": "idms-operator-0"},
    "spec": {
        "imageDigestMirrors": [
            {"mirrors": ["reg.example.com/lvms4"], "source": "registry.redhat.io/lvms4"}
        ]
    },
}


def test_mirror_units(tmp_path: Path) -> None:
    """mirror-units prints units and writes imagesets."""
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(RENDER_INPUT), encoding="utf-8")
    result = CliRunner().invoke(
        cli,
        [
            "mirror-units",
            "--input",
            str(input_path),
            "--output-dir",
            str(tmp_path / "isc"),
        ],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [u["name"] for u in data["units"]] == [
        "ocp-4.21.32",
        "catalog-core",
        "catalog-lvms",
    ]
    imageset = yaml.safe_load((tmp_path / "isc" / "catalog-lvms.yaml").read_text())
    assert imageset["kind"] == "ImageSetConfiguration"


def test_mirror_units_plugin_and_error(tmp_path: Path) -> None:
    """mirror-units filters plugins and reports unknown ones."""
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(RENDER_INPUT), encoding="utf-8")
    result = CliRunner().invoke(
        cli, ["mirror-units", "--input", str(input_path), "--plugin", "lvms"]
    )
    assert result.exit_code == 0, result.output
    assert [u["name"] for u in json.loads(result.output)["units"]] == ["catalog-lvms"]
    result = CliRunner().invoke(
        cli, ["mirror-units", "--input", str(input_path), "--plugin", "nope"]
    )
    assert result.exit_code != 0
    assert "unknown plugins" in result.output


def test_check_images(tmp_path: Path, mocker: MockerFixture) -> None:
    """check-images exits 1 on missing or unmapped images."""
    sets = tmp_path / "idms.yaml"
    sets.write_text(yaml.safe_dump({"kind": "List", "items": [IDMS]}), encoding="utf-8")
    mapping = tmp_path / "mapping.txt"
    mapping.write_text(
        f"docker://registry.redhat.io/lvms4/op@{DIGEST}=docker://reg/lvms4/op:x\n",
        encoding="utf-8",
    )
    release = tmp_path / "release.json"
    release.write_text(
        json.dumps({
            "references": {
                "spec": {
                    "tags": [
                        {"from": {"name": f"registry.redhat.io/lvms4/rel@{DIGEST}"}}
                    ]
                }
            }
        }),
        encoding="utf-8",
    )
    mocker.patch.object(
        image_presence,
        "probe_manifest",
        side_effect=lambda loc, *_: (
            ("missing", "") if "rel" in loc else ("present", "")
        ),
    )
    result = CliRunner().invoke(
        cli,
        [
            "check-images",
            "--mirror-set",
            str(sets),
            "--mapping",
            str(mapping),
            "--release-info",
            str(release),
            "--reference",
            "quay.io/unmapped/x:1",
        ],
    )
    assert result.exit_code == 1
    assert "[UNMAPPED] quay.io/unmapped/x:1" in result.output
    assert f"[MISSING] registry.redhat.io/lvms4/rel@{DIGEST}" in result.output


def test_check_images_ok(tmp_path: Path, mocker: MockerFixture) -> None:
    """check-images exits 0 when every image is present."""
    sets = tmp_path / "idms.yaml"
    sets.write_text(yaml.safe_dump(IDMS), encoding="utf-8")
    mocker.patch.object(image_presence, "probe_manifest", return_value=("present", ""))
    result = CliRunner().invoke(
        cli,
        [
            "check-images",
            "--mirror-set",
            str(sets),
            "--reference",
            f"registry.redhat.io/lvms4/op@{DIGEST}",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output.strip().splitlines()[-1])["present"] == 1


def test_materialize_cluster_resources(tmp_path: Path) -> None:
    """materialize-cluster-resources writes plugin objects."""
    unit = tmp_path / "images-rhbk"
    (unit / "cluster-resources").mkdir(parents=True)
    (unit / "meta.json").write_text(
        json.dumps({"format_version": 1, "unit": "images-rhbk"})
    )
    (unit / "cluster-resources" / "idms-oc-mirror.yaml").write_text(
        yaml.safe_dump(IDMS)
    )
    existing = tmp_path / "existing.yaml"
    existing.write_text(yaml.safe_dump({"items": []}))
    result = CliRunner().invoke(
        cli,
        [
            "materialize-cluster-resources",
            "--unit-dir",
            str(unit),
            "--day2-plugin",
            f"{unit}=rhbk",
            "--endpoint",
            "reg.example.com",
            "--output",
            str(tmp_path / "out"),
            "--existing",
            str(existing),
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.split() == ["idms-oc-mirror-plugin-rhbk.yaml"]


def test_materialize_cluster_resources_bad_plugin(tmp_path: Path) -> None:
    """A malformed --day2-plugin fails."""
    result = CliRunner().invoke(
        cli,
        [
            "materialize-cluster-resources",
            "--unit-dir",
            str(tmp_path),
            "--day2-plugin",
            "noequals",
            "--endpoint",
            "e",
            "--output",
            str(tmp_path / "out"),
        ],
    )
    assert result.exit_code != 0
    assert "DIR=PLUGIN" in result.output


def test_mirror_registries_conf(tmp_path: Path) -> None:
    """mirror-registries-conf blocks sources by default."""
    sets = tmp_path / "idms.yaml"
    sets.write_text(yaml.safe_dump(IDMS), encoding="utf-8")
    output = tmp_path / "registries.conf"
    result = CliRunner().invoke(
        cli,
        ["mirror-registries-conf", "--mirror-set", str(sets), "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    assert "blocked = true" in output.read_text()


def test_unit_metadata_pack(tmp_path: Path) -> None:
    """unit-metadata-pack replaces the endpoint and prints the digest."""
    source = tmp_path / "unit"
    (source / "cluster-resources").mkdir(parents=True)
    (source / "meta.json").write_text(json.dumps({"format_version": 1}))
    (source / "cluster-resources" / "idms-oc-mirror.yaml").write_text(
        "mirrors: [reg.example.com/a]\n"
    )
    result = CliRunner().invoke(
        cli,
        [
            "unit-metadata-pack",
            "--source",
            str(source),
            "--layout",
            str(tmp_path / "layout"),
            "--placeholder-endpoint",
            "reg.example.com",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.startswith("sha256:")
    assert (
        "@@ENCLAVE_REGISTRY@@/a"
        in (source / "cluster-resources" / "idms-oc-mirror.yaml").read_text()
    )


def test_unit_metadata_pack_requires_meta(tmp_path: Path) -> None:
    """unit-metadata-pack needs meta.json."""
    (tmp_path / "unit").mkdir()
    result = CliRunner().invoke(
        cli,
        [
            "unit-metadata-pack",
            "--source",
            str(tmp_path / "unit"),
            "--layout",
            str(tmp_path / "l"),
        ],
    )
    assert result.exit_code != 0
