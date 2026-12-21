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

import pytest
import yaml
from click.testing import CliRunner

from enclave_ci.catalog_upgrade import (
    Pin,
    _changed_catalogs,
    _check_pin,
    _pins,
    _range_matches,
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
