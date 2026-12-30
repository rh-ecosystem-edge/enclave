"""Regression coverage for the PR operator catalog check."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from textwrap import dedent
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from jinja2 import FileSystemLoader

from enclave_ci.catalog_upgrade import (
    CORE_IMAGESET,
    PLUGIN_IMAGESET,
    Pin,
    _changed_catalogs,
    _check_pin,
    _dropped_packages,
    _imageset,
    _pins,
    _range_matches,
    _templates,
)
from enclave_ci.cli import cli
from enclave_ci.verify.common import Report

REPO = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> None:
    """Run Git in the test checkout and raise on failure."""
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _write_yaml(path: Path, data: object) -> None:
    """Write fixture data as YAML, creating parent directories as needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a checkout with the LVMS base pin and an unchanged core CSV alias."""
    repo = tmp_path / "enclave"
    shutil.copytree(REPO / "templates", repo / "templates")
    _write_yaml(
        repo / "defaults/operators.yaml",
        {
            "operators": [
                {
                    "name": "cincinnati-operator",
                    "version": "5.0.3",
                    "channel": "v1",
                    "csvNames": ["update-service-operator"],
                }
            ]
        },
    )
    shutil.copyfile(REPO / "defaults/catalogs.yaml", repo / "defaults/catalogs.yaml")
    _write_yaml(
        repo / "plugins/lvms/plugin.yaml",
        {
            "name": "lvms",
            "operators": [
                {"name": "lvms-operator", "version": "4.21.2", "channel": "stable-4.21"}
            ],
        },
    )
    _write_yaml(
        repo / "plugins/cnv/plugin.yaml",
        {
            "name": "cnv",
            "operators": [
                {
                    "name": "kubevirt-hyperconverged",
                    "csvNames": ["kubevirt-hyperconverged-operator"],
                    "version": "4.20.14",
                    "init_version": "4.20.14",
                    "channel": "stable",
                }
            ],
        },
    )
    _git(repo, "init", "-q")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "Base operator pins",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return repo


@pytest.fixture
def pinned_binary(tmp_path: Path, checkout: Path) -> Path:
    """Stage an executable that emits representative oc-mirror dry-run artifacts."""
    binary = tmp_path / "bin/oc-mirror"
    binary.parent.mkdir()
    binary.write_text(
        f"#!{sys.executable}\n"
        + dedent("""\
            import json
            import os
            import sys
            from pathlib import Path

            import yaml

            assert "--v2" in sys.argv and "--dry-run" in sys.argv
            assert "PULL_SECRET" not in os.environ
            assert json.loads(Path(sys.argv[sys.argv.index("--authfile") + 1]).read_text()) == {"auths": {}}
            mirror = yaml.safe_load(Path(sys.argv[sys.argv.index("-c") + 1]).read_text())["mirror"]
            assert set(mirror) == {"operators"}
            selection, = mirror["operators"]
            output = Path(sys.argv[-1].removeprefix("file://")) / (
                "working-dir/operator-catalogs/index/digest/filtered-catalogs/filter/catalog-config"
            )
            for package in selection["packages"]:
                name = package["name"]
                channel, = package["channels"]
                version = channel["maxVersion"]
                csv_name = {
                    "cincinnati-operator": "update-service-operator",
                    "kubevirt-hyperconverged": "kubevirt-hyperconverged-operator",
                }.get(name, name)
                entries = [{"name": f"{csv_name}.v{version}"}]
                if name == "lvms-operator":
                    assert channel["name"] == "stable-4.22"
                    assert channel["minVersion"] == "4.22.0"
                    if version == "4.22.1":
                        entries.insert(0, {"name": "lvms-operator.v4.22.0"})
                        entries[1].update({
                            "replaces": "lvms-operator.v4.21.2",
                            "skips": ["lvms-operator.v4.21.0", "lvms-operator.v4.21.1", "lvms-operator.v4.22.0"],
                            "skipRange": ">=4.2.0 <4.22.1",
                        })
                if name == "kubevirt-hyperconverged":
                    entries[0].update({
                        "replaces": f"{csv_name}.v4.21.17",
                        "skipRange": ">=4.20.35 <4.21.24",
                    })
                    if channel["minVersion"] == "4.20.14":
                        entries.append({
                            "name": f"{csv_name}.v4.21.8",
                            "replaces": f"{csv_name}.v4.21.6",
                            "skipRange": ">=4.20.14 <4.21.8",
                        })
                if name.startswith("certified-"):
                    assert "/certified-operator-index:" in selection["catalog"]
                catalog = output / name / "catalog.json"
                catalog.parent.mkdir(parents=True)
                catalog.write_text(
                    json.dumps({"schema": "olm.package", "name": name}) + "\\n" +
                    json.dumps({
                        "schema": "olm.channel", "package": name,
                        "name": channel["name"], "entries": entries,
                    }, indent=4) + "\\n" +
                    "\\n".join(json.dumps({
                        "schema": "olm.bundle", "package": name, "name": f"{csv_name}.v{version}",
                        "properties": [{"type": "olm.package", "value": {"version": version}}],
                    }) for version in (entry["name"].rsplit(".v", 1)[1] for entry in entries))
                )
            """),
        encoding="utf-8",
    )
    binary.chmod(0o700)
    archive = tmp_path / "dist/oc-mirror.tar.gz"
    archive.parent.mkdir()
    with tarfile.open(archive, "w:gz") as distribution:
        distribution.add(binary, arcname="oc-mirror")
    _write_yaml(
        checkout / "defaults/control_binaries.yaml",
        {
            "control_binaries": {
                "oc_mirror": {
                    "url": "https://unused.example.test/oc-mirror.tar.gz",
                    "checksum": f"sha256:{hashlib.sha256(archive.read_bytes()).hexdigest()}",
                }
            }
        },
    )
    return binary


@pytest.mark.parametrize(
    ("target", "exit_code", "finding", "reuse"),
    [
        ("4.22.0", 1, "no upgrade path", True),
        ("4.22.1", 0, "upgrade path via replaces or skips", False),
    ],
)
def test_checks_lvms_core_and_certified_catalogs(
    checkout: Path,
    pinned_binary: Path,
    target: str,
    exit_code: int,
    finding: str,
    reuse: bool,
) -> None:
    """Detect the missing LVMS edge while checking the rest of the inventory."""
    _write_yaml(
        checkout / "plugins/lvms/plugin.yaml",
        {
            "name": "lvms",
            "operators": [
                {
                    "name": "lvms-operator",
                    "version": target,
                    "init_version": "4.22.0",
                    "channel": "stable-4.22",
                }
            ],
        },
    )
    _write_yaml(
        checkout / "plugins/certified/plugin.yaml",
        {
            "name": "certified",
            "catalog": "certified",
            "installOperators": False,
            "operators": [
                {
                    "name": "certified-operator",
                    "version": "1.0.0",
                    "channel": "stable",
                    "csvMirror": True,
                    "csvNames": ["certified-operator", "certified-secondary"],
                }
            ],
        },
    )
    if not reuse:
        pinned_binary.write_text("#!/bin/sh\nexit 42\n", encoding="utf-8")
    args = [
        "operator-upgrade-check",
        "--base-sha",
        "HEAD",
        "--oc-mirror",
        str(pinned_binary),
    ]
    if not hasattr(os, "memfd_create"):
        authfile = checkout / "auth.json"
        authfile.write_text('{"auths": {}}', encoding="utf-8")
        args.extend(["--authfile", str(authfile)])
    result = CliRunner().invoke(cli, args, env={"PULL_SECRET": '{"auths": {}}'})
    assert result.exit_code == exit_code, result.output
    assert f"lvms-operator (4.21.2 → {target}, stable-4.22): {finding}" in result.output
    assert (
        "SKIP: defaults/operators.yaml: pins and catalog selection unchanged"
        in result.output
    )
    assert (
        "PASS: certified-secondary (1.0.0, stable): new pin; target CSV present"
        in result.output
    )
    assert ("matches the pinned oc-mirror archive" in result.output) is reuse


@pytest.mark.parametrize(
    ("init_version", "exit_code", "status", "finding"),
    [
        ("4.21.24", 1, "FAIL", "no upgrade path; target skipRange: >=4.20.35 <4.21.24"),
        (
            "4.20.14",
            0,
            "PASS",
            (
                "one feasible catalog route via skipRange: 4.20.14 → 4.21.8 → 4.21.24. "
                "OLM may select different hops."
            ),
        ),
    ],
)
def test_cnv_range_requires_a_retained_intermediate(
    checkout: Path,
    pinned_binary: Path,
    init_version: str,
    exit_code: int,
    status: str,
    finding: str,
) -> None:
    """Reject the CNV target-only filter when its skipRange excludes the base version."""
    plugin = checkout / "plugins/cnv/plugin.yaml"
    descriptor = yaml.safe_load(plugin.read_text(encoding="utf-8"))
    descriptor["operators"][0].update(version="4.21.24", init_version=init_version)
    _write_yaml(plugin, descriptor)
    authfile = checkout / "auth.json"
    authfile.write_text('{"auths": {}}', encoding="utf-8")
    result = CliRunner().invoke(
        cli,
        [
            "operator-upgrade-check",
            "--base-sha",
            "HEAD",
            "--oc-mirror",
            str(pinned_binary),
            "--authfile",
            str(authfile),
        ],
    )
    assert result.exit_code == exit_code, result.output
    assert (
        f"{status}: kubevirt-hyperconverged (4.20.14 → 4.21.24, stable): {finding}"
        in result.output
    )


@pytest.mark.usefixtures("checkout")
def test_unchanged_catalogs_do_not_need_credentials() -> None:
    """A source-only PR does not test the availability of unchanged upstream pins."""
    result = CliRunner().invoke(
        cli, ["operator-upgrade-check", "--base-sha", "HEAD"], env={"PULL_SECRET": None}
    )
    assert result.exit_code == 0, result.output
    assert (
        "SKIP: plugins/lvms/plugin.yaml: pins and catalog selection unchanged"
        in result.output
    )
    assert "No operator catalog upgrades to check." in result.output


def test_catalog_tag_change_checks_unchanged_pins(checkout: Path) -> None:
    """A different catalog selection still requires validating the same version pins."""
    path = checkout / "defaults/catalogs.yaml"
    catalogs = yaml.safe_load(path.read_text(encoding="utf-8"))
    catalogs["rh_operator_catalog_version"] += "-test"
    _write_yaml(path, catalogs)
    selections = list(_changed_catalogs(checkout, "HEAD", Report(None, lambda _: None)))
    assert [selection.source for selection in selections] == [
        "defaults/operators.yaml",
        "plugins/cnv/plugin.yaml",
        "plugins/lvms/plugin.yaml",
    ]
    assert all(selection.old_pins == selection.pins for selection in selections)


@pytest.mark.parametrize(
    ("skip_range", "expected"),
    [
        (
            ">=4.2.0 <4.22.1",
            (
                "PASS",
                (
                    "one feasible catalog route via skipRange: 4.21.2 → 4.22.1. "
                    "OLM may select different hops."
                ),
            ),
        ),
        (
            "4.21.x",
            (
                "WARNING",
                "upgrade path inconclusive: could not evaluate skipRange: 4.21.x",
            ),
        ),
    ],
)
def test_path_found_by_a_skip_range_or_left_inconclusive(
    tmp_path: Path, skip_range: str, expected: tuple[str, str]
) -> None:
    """Distinguish a complete range-based path from an unhandled expression."""
    package = tmp_path / "lvms-operator"
    package.mkdir()
    (package / "catalog.json").write_text(
        json.dumps({
            "schema": "olm.channel",
            "package": "lvms-operator",
            "name": "stable-4.22",
            "entries": [{"name": "lvms-operator.v4.22.1", "skipRange": skip_range}],
        })
        + "\n"
        + json.dumps({
            "schema": "olm.bundle",
            "package": "lvms-operator",
            "name": "lvms-operator.v4.22.1",
            "properties": [{"type": "olm.package", "value": {"version": "4.22.1"}}],
        }),
        encoding="utf-8",
    )
    old = Pin("stable-4.21", "4.21.2", "lvms-operator")
    new = Pin("stable-4.22", "4.22.1", "lvms-operator")
    assert _check_pin(tmp_path, "lvms-operator", old, new) == expected


def test_skip_ranges_use_semver_ordering_and_disjunctions() -> None:
    """Compare prereleases and ignore build metadata when applying OLM bounds."""
    versions = {
        "older": "4.20.14",
        "z-stream": "4.20.35+build.1",
        "candidate": "4.21.0-rc.2",
        "release": "4.21.0",
    }
    assert _range_matches(">= 4.21.0-rc.1 <4.21.0 || =4.20.35", versions) == {
        "candidate",
        "z-stream",
    }


@pytest.mark.parametrize(
    ("package", "csv_prefix", "version"),
    [
        ("nfd", "nfd.", "4.21.0-202610241344"),
        ("rhods-operator", "rhods-operator.", "3.5.0"),
        (
            "openshift-custom-metrics-autoscaler-operator",
            "custom-metrics-autoscaler.v",
            "2.19.0-4",
        ),
    ],
)
def test_bundle_metadata_identifies_nonstandard_csv_names(
    tmp_path: Path, package: str, csv_prefix: str, version: str
) -> None:
    """Use catalog version metadata when the CSV name differs from the package pin."""
    directory = tmp_path / package
    directory.mkdir()
    (directory / "catalog.json").write_text(
        json.dumps({
            "schema": "olm.channel",
            "package": package,
            "name": "stable",
            "entries": [
                {"name": f"{csv_prefix}{version}", "replaces": f"{package}.v1.2.3"}
            ],
        })
        + "\n"
        + json.dumps({
            "schema": "olm.bundle",
            "package": package,
            "name": f"{csv_prefix}{version}",
            "properties": [{"type": "olm.package", "value": {"version": version}}],
        }),
        encoding="utf-8",
    )
    old = Pin("stable", "1.2.3", package)
    new = _pins({
        "installOperators": False,
        "operators": [{"name": package, "channel": "stable", "version": version}],
    })[package]
    assert _check_pin(tmp_path, package, old, new) == (
        "PASS",
        "upgrade path via replaces or skips",
    )
    assert _check_pin(tmp_path, package, new, new) == (
        "PASS",
        "unchanged fleet pin; target bundle present",
    )


@pytest.mark.parametrize("retained_predecessor", [False, True])
def test_catalog_prefix_change_requires_an_edge_from_the_baseline_csv(
    tmp_path: Path, retained_predecessor: bool
) -> None:
    """The target catalog cannot override the configured installed CSV."""
    directory = tmp_path / "operator"
    directory.mkdir()
    entries = [{"name": "modern.v2.0.0", "replaces": "modern.v1.0.0"}]
    bundles = {"modern.v2.0.0": "2.0.0"}
    if retained_predecessor:
        entries.append({"name": "modern.v1.0.0"})
        bundles["modern.v1.0.0"] = "1.0.0"
    records = [
        {
            "schema": "olm.channel",
            "package": "operator",
            "name": "stable",
            "entries": entries,
        },
        *(
            {
                "schema": "olm.bundle",
                "package": "operator",
                "name": name,
                "properties": [{"type": "olm.package", "value": {"version": version}}],
            }
            for name, version in bundles.items()
        ),
    ]
    (directory / "catalog.json").write_text(
        "\n".join(map(json.dumps, records)), encoding="utf-8"
    )
    base = Pin("stable", "1.0.0", "legacy")
    target = Pin("stable", "2.0.0", "modern")
    assert _check_pin(tmp_path, "operator", base, target) == ("FAIL", "no upgrade path")


@pytest.mark.parametrize("installed_version", [None, "1.0.0"])
def test_hub_pin_rejects_reachable_bundle_with_wrong_csv(
    tmp_path: Path, installed_version: str | None
) -> None:
    """A same-version bundle cannot stand in for the CSV requested on the hub."""
    directory = tmp_path / "operator"
    directory.mkdir()
    (directory / "catalog.json").write_text(
        json.dumps({
            "schema": "olm.channel",
            "package": "operator",
            "name": "stable",
            "entries": [{"name": "legacy.v2.0.0", "replaces": "legacy.v1.0.0"}],
        })
        + "\n"
        + json.dumps({
            "schema": "olm.bundle",
            "package": "operator",
            "name": "legacy.v2.0.0",
            "properties": [{"type": "olm.package", "value": {"version": "2.0.0"}}],
        }),
        encoding="utf-8",
    )
    base = Pin("stable", installed_version, "legacy") if installed_version else None
    target = _pins({
        "operators": [
            {
                "name": "operator",
                "channel": "stable",
                "version": "2.0.0",
                "csvNames": ["modern"],
            }
        ]
    })["operator"]
    assert _check_pin(tmp_path, "operator", base, target) == (
        "FAIL",
        "configured target CSV modern.v2.0.0 for bundle version 2.0.0 is missing from channel stable",
    )


ODF_DESCRIPTOR: dict[str, Any] = {
    "name": "odf",
    "operators": [
        {
            "name": "odf-operator",
            "version": "4.22.9-rhodf",
            "channel": "stable-4.22",
            "init_version": "4.22.0-rhodf",
            "upgradeFrom": {"channel": "stable-4.21", "version": "4.21.18-rhodf"},
            "csvMirror": True,
            "csvNames": ["odf-operator", "odf-dependencies"],
        }
    ],
}

MISSING_UPGRADE_FROM = (
    "channel changes from stable-4.21; upgradeFrom must cover this package with "
    "channel stable-4.21 and version 4.21.18-rhodf so that Subscriptions still "
    "on stable-4.21 stay resolvable"
)


def _write_channels(
    catalog: Path, package: str, channels: dict[str, list[str]]
) -> None:
    """Write a filtered catalog whose channels each list the given versions."""
    directory = catalog / package
    directory.mkdir(parents=True)
    records: list[dict[str, object]] = []
    versions: set[str] = set()
    for channel, channel_versions in channels.items():
        entries: list[dict[str, object]] = []
        for version in channel_versions:
            entry: dict[str, object] = {"name": f"{package}.v{version}"}
            if entries:
                entry["replaces"] = entries[-1]["name"]
            else:
                entry["skipRange"] = f">=4.2.0 <{version}"
            entries.append(entry)
            versions.add(version)
        records.append({
            "schema": "olm.channel",
            "package": package,
            "name": channel,
            "entries": entries,
        })
    records.extend(
        {
            "schema": "olm.bundle",
            "package": package,
            "name": f"{package}.v{version}",
            "properties": [{"type": "olm.package", "value": {"version": version}}],
        }
        for version in sorted(versions)
    )
    (directory / "catalog.json").write_text(
        "\n".join(map(json.dumps, records)), encoding="utf-8"
    )


def test_upgrade_from_applies_to_every_mirrored_csv_package() -> None:
    """Each package of a csvMirror set carries the previous channel and version."""
    pins = _pins(ODF_DESCRIPTOR)
    assert set(pins) == {"odf-operator", "odf-dependencies"}
    for pin in pins.values():
        assert pin.upgrade_from == ("stable-4.21", "4.21.18-rhodf")
        assert pin.requires_upgrade_from


@pytest.mark.parametrize("fresh", [False, True])
def test_imageset_keeps_the_previous_channel_only_for_upgrades(fresh: bool) -> None:
    """Non-fresh mirrors add the previous channel pinned to the previous version."""
    templates = _templates(FileSystemLoader(REPO / "templates"))
    if fresh:
        imageset = yaml.safe_load(
            templates.get_template(PLUGIN_IMAGESET).render(
                plugin=ODF_DESCRIPTOR,
                catalog_image="registry.example.test/index",
                catalog_version="v4.22",
                catalog_mirror="index-odf",
                fresh=True,
            )
        )
    else:
        catalogs = yaml.safe_load(
            (REPO / "defaults/catalogs.yaml").read_text(encoding="utf-8")
        )
        imageset = _imageset(
            templates, "plugins/odf/plugin.yaml", ODF_DESCRIPTOR, catalogs
        )
    (selection,) = imageset["mirror"]["operators"]
    expected = [
        {
            "name": "stable-4.22",
            "minVersion": "4.22.9-rhodf" if fresh else "4.22.0-rhodf",
            "maxVersion": "4.22.9-rhodf",
        }
    ]
    if not fresh:
        expected.append({
            "name": "stable-4.21",
            "minVersion": "4.21.18-rhodf",
            "maxVersion": "4.21.18-rhodf",
        })
    assert [package["name"] for package in selection["packages"]] == [
        "odf-operator",
        "odf-dependencies",
    ]
    for package in selection["packages"]:
        assert package["defaultChannel"] == "stable-4.22"
        assert package["channels"] == expected


def test_core_imageset_keeps_the_previous_channel_for_foundation_plugins() -> None:
    """The core template renders foundation plugin operators with upgradeFrom."""
    templates = _templates(FileSystemLoader(REPO / "templates"))
    catalogs = yaml.safe_load(
        (REPO / "defaults/catalogs.yaml").read_text(encoding="utf-8")
    )
    imageset = yaml.safe_load(
        templates.get_template(CORE_IMAGESET).render(
            **catalogs,
            catalog_operators={
                "odf": {"operators": ODF_DESCRIPTOR["operators"], "catalog": "redhat"}
            },
            openshift_versions=[],
            fresh=False,
        )
    )
    (selection,) = imageset["mirror"]["operators"]
    for package in selection["packages"]:
        assert [channel["name"] for channel in package["channels"]] == [
            "stable-4.22",
            "stable-4.21",
        ]
        assert package["channels"][1]["minVersion"] == "4.21.18-rhodf"
        assert package["channels"][1]["maxVersion"] == "4.21.18-rhodf"


def test_imageset_ignores_upgrade_from_on_the_target_channel() -> None:
    """An upgradeFrom channel equal to the target channel adds no entry."""
    descriptor = {
        "name": "odf",
        "operators": [
            {
                **ODF_DESCRIPTOR["operators"][0],
                "upgradeFrom": {"channel": "stable-4.22", "version": "4.22.0-rhodf"},
            }
        ],
    }
    templates = _templates(FileSystemLoader(REPO / "templates"))
    catalogs = yaml.safe_load(
        (REPO / "defaults/catalogs.yaml").read_text(encoding="utf-8")
    )
    imageset = _imageset(templates, "plugins/odf/plugin.yaml", descriptor, catalogs)
    for package in imageset["mirror"]["operators"][0]["packages"]:
        assert [channel["name"] for channel in package["channels"]] == ["stable-4.22"]


@pytest.mark.parametrize(
    ("upgrade_from", "finding"),
    [
        (
            None,
            MISSING_UPGRADE_FROM,
        ),
        (
            ("stable-4.21", "4.21.15-rhodf"),
            MISSING_UPGRADE_FROM,
        ),
    ],
)
def test_csv_mirror_channel_change_requires_the_baseline_upgrade_from(
    tmp_path: Path, upgrade_from: tuple[str, str] | None, finding: str
) -> None:
    """A csvMirror channel change must keep the baseline pin in the old channel."""
    _write_channels(
        tmp_path,
        "odf-dependencies",
        {"stable-4.22": ["4.22.9-rhodf"], "stable-4.21": ["4.21.18-rhodf"]},
    )
    base = Pin("stable-4.21", "4.21.18-rhodf", "odf-dependencies")
    target = Pin(
        "stable-4.22",
        "4.22.9-rhodf",
        "odf-dependencies",
        upgrade_from=upgrade_from,
        requires_upgrade_from=True,
    )
    assert _check_pin(tmp_path, "odf-dependencies", base, target) == ("FAIL", finding)


@pytest.mark.parametrize(
    ("upgrade_from", "result"),
    [
        (None, ("FAIL", MISSING_UPGRADE_FROM)),
        (
            ("stable-4.21", "4.21.18-rhodf"),
            (
                "PASS",
                (
                    "one feasible catalog route via skipRange: "
                    "4.21.18-rhodf → 4.22.9-rhodf. OLM may select different hops."
                ),
            ),
        ),
    ],
)
def test_standalone_pin_replacing_a_csv_mirror_package_requires_upgrade_from(
    tmp_path: Path, upgrade_from: tuple[str, str] | None, result: tuple[str, str]
) -> None:
    """A channel change from a csvMirror baseline pin needs upgradeFrom."""
    _write_channels(
        tmp_path,
        "odf-dependencies",
        {"stable-4.22": ["4.22.9-rhodf"], "stable-4.21": ["4.21.18-rhodf"]},
    )
    base = Pin(
        "stable-4.21",
        "4.21.18-rhodf",
        "odf-dependencies",
        requires_upgrade_from=True,
    )
    target = Pin(
        "stable-4.22", "4.22.9-rhodf", "odf-dependencies", upgrade_from=upgrade_from
    )
    assert _check_pin(tmp_path, "odf-dependencies", base, target) == result


def test_single_package_channel_change_does_not_require_upgrade_from(
    tmp_path: Path,
) -> None:
    """Pins outside a csvMirror set switch channels without upgradeFrom."""
    _write_channels(tmp_path, "lvms-operator", {"stable-4.22": ["4.22.1"]})
    base = Pin("stable-4.21", "4.21.2", "lvms-operator")
    target = Pin("stable-4.22", "4.22.1", "lvms-operator")
    assert _check_pin(tmp_path, "lvms-operator", base, target)[0] == "PASS"


@pytest.mark.parametrize(
    ("previous_versions", "result"),
    [
        (
            ["4.21.18-rhodf"],
            (
                "PASS",
                (
                    "one feasible catalog route via skipRange: "
                    "4.21.18-rhodf → 4.22.9-rhodf. OLM may select different hops."
                ),
            ),
        ),
        (
            ["4.21.15-rhodf"],
            (
                "FAIL",
                "upgradeFrom version 4.21.18-rhodf is missing from channel stable-4.21",
            ),
        ),
        (
            [],
            (
                "FAIL",
                "upgradeFrom version 4.21.18-rhodf is missing from channel stable-4.21",
            ),
        ),
    ],
)
def test_upgrade_from_version_must_be_in_the_previous_channel(
    tmp_path: Path, previous_versions: list[str], result: tuple[str, str]
) -> None:
    """The filtered catalog must serve upgradeFrom.version in upgradeFrom.channel."""
    channels = {"stable-4.22": ["4.22.9-rhodf"]}
    if previous_versions:
        channels["stable-4.21"] = previous_versions
    _write_channels(tmp_path, "odf-operator", channels)
    base = Pin("stable-4.21", "4.21.18-rhodf", "odf-operator")
    target = Pin(
        "stable-4.22",
        "4.22.9-rhodf",
        "odf-operator",
        upgrade_from=("stable-4.21", "4.21.18-rhodf"),
        requires_upgrade_from=True,
    )
    assert _check_pin(tmp_path, "odf-operator", base, target) == result


def test_unchanged_channel_accepts_upgrade_from_for_an_earlier_release(
    tmp_path: Path,
) -> None:
    """upgradeFrom may name an older channel while the target channel is unchanged."""
    _write_channels(
        tmp_path,
        "odf-operator",
        {"stable-4.21": ["4.21.18-rhodf"], "stable-4.20": ["4.20.7-rhodf"]},
    )
    base = Pin("stable-4.21", "4.21.18-rhodf", "odf-operator")
    target = Pin(
        "stable-4.21",
        "4.21.18-rhodf",
        "odf-operator",
        upgrade_from=("stable-4.20", "4.20.7-rhodf"),
        requires_upgrade_from=True,
    )
    assert _check_pin(tmp_path, "odf-operator", base, target) == (
        "PASS",
        "already at target; target CSV present",
    )


def test_upgrade_from_on_the_target_channel_fails(tmp_path: Path) -> None:
    """upgradeFrom must name a channel other than the target channel."""
    _write_channels(tmp_path, "odf-operator", {"stable-4.22": ["4.22.9-rhodf"]})
    target = Pin(
        "stable-4.22",
        "4.22.9-rhodf",
        "odf-operator",
        upgrade_from=("stable-4.22", "4.22.0-rhodf"),
        requires_upgrade_from=True,
    )
    assert _check_pin(tmp_path, "odf-operator", None, target) == (
        "FAIL",
        "upgradeFrom channel stable-4.22 matches the target channel",
    )


def test_fleet_pin_with_only_upgrade_from_added_stays_unchanged(
    tmp_path: Path,
) -> None:
    """Adding upgradeFrom to a fleet pin does not count as a deployment change."""
    _write_channels(
        tmp_path,
        "odf-operator",
        {"stable-4.21": ["4.21.18-rhodf"], "stable-4.20": ["4.20.7-rhodf"]},
    )
    path = tmp_path / "odf-operator/catalog.json"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "odf-operator.v4.21.18-rhodf", "odf-operator.v4.21.18"
        ),
        encoding="utf-8",
    )
    operator = {
        "name": "odf-operator",
        "channel": "stable-4.21",
        "version": "4.21.18-rhodf",
        "csvMirror": True,
        "csvNames": ["odf-operator"],
    }
    base = _pins({"installOperators": False, "operators": [operator]})["odf-operator"]
    target = _pins({
        "installOperators": False,
        "operators": [
            {
                **operator,
                "upgradeFrom": {"channel": "stable-4.20", "version": "4.20.7-rhodf"},
            }
        ],
    })["odf-operator"]
    assert base != target
    assert _check_pin(tmp_path, "odf-operator", base, target) == (
        "PASS",
        "unchanged fleet pin; target bundle present",
    )


ODF_422_DESCRIPTOR: dict[str, Any] = {
    "name": "odf",
    "operators": [
        {
            "name": "odf-operator",
            "version": "4.22.9-rhodf",
            "channel": "stable-4.22",
            "init_version": "4.22.0-rhodf",
            "upgradeFrom": {
                "channel": "stable-4.21",
                "version": "4.21.18-rhodf",
                "packages": ["odf-operator", "odf-dependencies"],
            },
            "csvMirror": True,
            "csvNames": ["odf-operator", "odf-dependencies", "ocs-tls-profiles"],
        }
    ],
}


def test_upgrade_from_packages_limit_the_previous_pins() -> None:
    """Only the listed packages carry the previous channel and version."""
    pins = _pins(ODF_422_DESCRIPTOR)
    assert pins["odf-operator"].upgrade_from == ("stable-4.21", "4.21.18-rhodf")
    assert pins["odf-dependencies"].upgrade_from == ("stable-4.21", "4.21.18-rhodf")
    assert pins["ocs-tls-profiles"].upgrade_from is None


def test_upgrade_from_packages_must_be_mirrored() -> None:
    """upgradeFrom.packages cannot name a package the operator does not mirror."""
    operator = ODF_422_DESCRIPTOR["operators"][0]
    descriptor = {
        "operators": [
            {
                **operator,
                "upgradeFrom": {**operator["upgradeFrom"], "packages": ["unknown"]},
            }
        ]
    }
    with pytest.raises(ValueError, match=r"\['unknown'\] are not mirrored"):
        _pins(descriptor)


@pytest.mark.parametrize("template", [CORE_IMAGESET, PLUGIN_IMAGESET])
def test_imageset_keeps_the_previous_channel_only_for_listed_packages(
    template: str,
) -> None:
    """A package new in the target channel gets only the target channel."""
    templates = _templates(FileSystemLoader(REPO / "templates"))
    catalogs = yaml.safe_load(
        (REPO / "defaults/catalogs.yaml").read_text(encoding="utf-8")
    )
    if template == CORE_IMAGESET:
        rendered = templates.get_template(CORE_IMAGESET).render(
            **catalogs,
            catalog_operators={
                "odf": {
                    "operators": ODF_422_DESCRIPTOR["operators"],
                    "catalog": "redhat",
                }
            },
            openshift_versions=[],
            fresh=False,
        )
    else:
        rendered = templates.get_template(PLUGIN_IMAGESET).render(
            plugin=ODF_422_DESCRIPTOR,
            catalog_image="registry.example.test/index",
            catalog_version="v4.22",
            catalog_mirror="index-odf",
            fresh=False,
        )
    (selection,) = yaml.safe_load(rendered)["mirror"]["operators"]
    channels = {
        package["name"]: [channel["name"] for channel in package["channels"]]
        for package in selection["packages"]
    }
    assert channels == {
        "odf-operator": ["stable-4.22", "stable-4.21"],
        "odf-dependencies": ["stable-4.22", "stable-4.21"],
        "ocs-tls-profiles": ["stable-4.22"],
    }


def test_new_package_cannot_be_covered_by_upgrade_from(tmp_path: Path) -> None:
    """A package without a baseline pin must stay out of upgradeFrom.packages."""
    _write_channels(tmp_path, "ocs-tls-profiles", {"stable-4.22": ["4.22.9-rhodf"]})
    covered = Pin(
        "stable-4.22",
        "4.22.9-rhodf",
        "ocs-tls-profiles",
        upgrade_from=("stable-4.21", "4.21.18-rhodf"),
        requires_upgrade_from=True,
    )
    assert _check_pin(tmp_path, "ocs-tls-profiles", None, covered) == (
        "FAIL",
        "ocs-tls-profiles has no baseline pin; leave it out of upgradeFrom.packages",
    )
    uncovered = _pins(ODF_422_DESCRIPTOR)["ocs-tls-profiles"]
    assert _check_pin(tmp_path, "ocs-tls-profiles", None, uncovered) == (
        "PASS",
        "new pin; target CSV present",
    )


def test_dropped_csv_mirror_package_is_reported() -> None:
    """A csvMirror package the baseline mirrored cannot leave the mirror."""
    old = _pins(ODF_DESCRIPTOR)
    operator = ODF_DESCRIPTOR["operators"][0]
    new = _pins({"operators": [{**operator, "csvNames": ["odf-operator"]}]})
    assert _dropped_packages(old, new) == [
        (
            "odf-dependencies (4.22.9-rhodf, stable-4.22): no longer mirrored; its "
            "existing Subscription would stop resolving, so keep it in csvNames"
        )
    ]
    assert _dropped_packages(old, old) == []


def test_removed_single_package_operator_is_not_reported() -> None:
    """Removing an operator outside a csvMirror set is not a dropped dependency."""
    old = _pins({
        "operators": [
            {"name": "lvms-operator", "version": "4.21.2", "channel": "stable-4.21"}
        ]
    })
    assert _dropped_packages(old, {}) == []


@pytest.mark.parametrize("removal", ["last-operator", "descriptor"])
def test_removing_a_csv_mirror_operator_entirely_is_reported(
    checkout: Path, removal: str
) -> None:
    """Dropped csvMirror packages fail even without a catalog selection to check."""
    plugin = checkout / "plugins/odf/plugin.yaml"
    _write_yaml(plugin, ODF_DESCRIPTOR)
    _git(checkout, "add", ".")
    _git(
        checkout,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "--no-verify",
        "-qm",
        "Add the ODF pins",
    )
    if removal == "descriptor":
        plugin.unlink()
    else:
        _write_yaml(plugin, {"name": "odf", "operators": []})

    result = CliRunner().invoke(
        cli, ["operator-upgrade-check", "--base-sha", "HEAD"], env={"PULL_SECRET": None}
    )

    assert result.exit_code == 1, result.output
    for package in ("odf-operator", "odf-dependencies"):
        assert (
            f"FAIL: plugins/odf/plugin.yaml: {package} (4.22.9-rhodf, stable-4.22): "
            "no longer mirrored" in result.output
        )
    assert "No operator catalog upgrades to check." in result.output
