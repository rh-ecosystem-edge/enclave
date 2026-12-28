"""Tests for the ``enclave version`` and ``enclave history`` commands."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave.cli import cli
from enclave.version import cli as version_cli
from enclave.version.cluster import ClusterState
from enclave.version.errors import ClusterVersionError, ReleaseLineError
from enclave.version.history import history_path, read_entries
from enclave.version.upgrade_paths import load_policy

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fixed_code(mocker: MockerFixture) -> None:
    """Pin the release line, identity and cluster version of the running code."""
    mocker.patch.object(version_cli, "release_line", return_value="4.21")
    mocker.patch.object(version_cli, "resolve_identity", return_value="0.1.4")
    mocker.patch.object(
        version_cli, "completed_cluster_version", return_value="4.21.32"
    )
    mocker.patch.object(version_cli, "enclave_checkout_root", return_value=None)


def _invoke(args: list[str], env: dict[str, str] | None = None) -> tuple[int, str]:
    """Run the enclave CLI and return its exit code and output."""
    result = CliRunner().invoke(cli, args, env=env)
    return result.exit_code, result.output


@pytest.mark.usefixtures("fixed_code")
def test_show_line_without_working_dir() -> None:
    """Print the line and identity only."""
    code, output = _invoke(["version", "show"])
    assert code == 0
    assert output.strip() == "Enclave release line 4.21 | identity 0.1.4"


@pytest.mark.usefixtures("fixed_code")
def test_show_line_with_empty_history(tmp_path: Path) -> None:
    """Report that no operation has been recorded yet."""
    code, output = _invoke(["version", "show", "--working-dir", str(tmp_path)])
    assert code == 0
    assert output.strip().endswith("| last operation: none recorded")


@pytest.mark.usefixtures("fixed_code")
def test_show_after_record(tmp_path: Path) -> None:
    """Show the last recorded operation in line and JSON formats."""
    wd = str(tmp_path)
    assert _invoke(["history", "record", "--working-dir", wd, "--op", "sync"])[0] == 0

    code, output = _invoke(["version", "show", "--working-dir", wd])
    assert code == 0
    assert "last operation: sync at " in output
    assert "(line 4.21, identity 0.1.4)" in output

    code, output = _invoke(["version", "show", "--working-dir", wd, "--format", "json"])
    assert code == 0
    payload = json.loads(output)
    assert payload["line"] == "4.21"
    assert payload["identity"] == "0.1.4"
    assert payload["last_operation"]["op"] == "sync"
    assert payload["plugins"] == {}


@pytest.mark.usefixtures("fixed_code")
def test_show_json_without_working_dir() -> None:
    """Omit last_operation when no working directory is given."""
    code, output = _invoke(["version", "show", "--format", "json"])
    assert code == 0
    assert json.loads(output) == {"line": "4.21", "identity": "0.1.4"}


def test_show_line_error(mocker: MockerFixture) -> None:
    """Report release line errors as a CLI error."""
    mocker.patch.object(
        version_cli, "release_line", side_effect=ReleaseLineError("broken defaults")
    )
    code, output = _invoke(["version", "show"])
    assert code == 1
    assert "broken defaults" in output


@pytest.mark.usefixtures("fixed_code")
def test_record_writes_full_entry(tmp_path: Path) -> None:
    """Record every field, taking the log from ANSIBLE_LOG_PATH."""
    code, _ = _invoke(
        [
            "history",
            "record",
            "--working-dir",
            str(tmp_path),
            "--op",
            "deploy-plugin",
            "--details",
            '{"plugin": "lvms", "type": "foundation"}',
        ],
        env={"ANSIBLE_LOG_PATH": "/logs/20261221"},
    )
    assert code == 0
    (entry,) = read_entries(history_path(tmp_path))
    assert entry["op"] == "deploy-plugin"
    assert entry["result"] == "success"
    assert entry["line"] == "4.21"
    assert entry["identity"] == "0.1.4"
    assert entry["cluster_version"] == "4.21.32"
    assert entry["log"] == "/logs/20261221"
    assert entry["details"] == {"plugin": "lvms", "type": "foundation"}
    assert entry["user"]


def test_record_no_cluster(mocker: MockerFixture, tmp_path: Path) -> None:
    """Skip the cluster query with --no-cluster and store a null version."""
    mocker.patch.object(version_cli, "release_line", return_value="4.21")
    mocker.patch.object(version_cli, "resolve_identity", return_value="0.1.4")
    query = mocker.patch.object(version_cli, "completed_cluster_version")
    code, _ = _invoke(
        [
            "history",
            "record",
            "--working-dir",
            str(tmp_path),
            "--op",
            "bootstrap",
            "--no-cluster",
        ],
        env={"ANSIBLE_LOG_PATH": ""},
    )
    assert code == 0
    query.assert_not_called()
    (entry,) = read_entries(history_path(tmp_path))
    assert entry["cluster_version"] is None
    assert entry["log"] is None
    assert entry["details"] == {}


@pytest.mark.usefixtures("fixed_code")
@pytest.mark.parametrize(
    ("details", "message"),
    [
        ("not json", "not valid JSON"),
        ("[1]", "must be a JSON object"),
        ('{"value": NaN}', "NaN or Infinity"),
        ('{"nested": [1, Infinity]}', "NaN or Infinity"),
    ],
)
def test_record_rejects_bad_details(tmp_path: Path, details: str, message: str) -> None:
    """Reject --details values that are not JSON objects."""
    code, output = _invoke([
        "history",
        "record",
        "--working-dir",
        str(tmp_path),
        "--op",
        "sync",
        "--details",
        details,
    ])
    assert code == 2
    assert message in output
    assert not history_path(tmp_path).exists()


@pytest.mark.usefixtures("fixed_code")
def test_record_rejects_unknown_operation(tmp_path: Path) -> None:
    """Only accept known operation names."""
    code, _ = _invoke([
        "history",
        "record",
        "--working-dir",
        str(tmp_path),
        "--op",
        "reboot",
    ])
    assert code == 2


@pytest.mark.usefixtures("fixed_code")
def test_record_write_error(tmp_path: Path) -> None:
    """Report history write failures as a CLI error."""
    (tmp_path / "history").write_text("not a directory", encoding="utf-8")
    code, output = _invoke([
        "history",
        "record",
        "--working-dir",
        str(tmp_path),
        "--op",
        "sync",
    ])
    assert code == 1
    assert "Cannot write installation history" in output


@pytest.mark.usefixtures("fixed_code")
def test_record_plugins(tmp_path: Path) -> None:
    """Record mirrored and declared plugins from the shipped descriptors."""
    wd = str(tmp_path)
    code, _ = _invoke([
        "history",
        "record",
        "--working-dir",
        wd,
        "--op",
        "bootstrap",
        "--mirrored-plugins",
        "openshift-ai, lvms,,openshift-ai",
        "--declared-plugins",
        "lvms",
        "--fresh-mirror",
    ])
    assert code == 0
    (entry,) = read_entries(history_path(tmp_path))
    assert sorted(entry["plugins"]) == ["lvms", "openshift-ai"]
    assert "declared" in entry["plugins"]["lvms"]
    assert "declared" not in entry["plugins"]["openshift-ai"]
    rhods = entry["plugins"]["openshift-ai"]["mirrored"]["rhods-operator"]
    assert rhods["min"] == rhods["max"]

    code, output = _invoke(["version", "show", "--working-dir", wd, "--format", "json"])
    assert code == 0
    plugins = json.loads(output)["plugins"]
    assert plugins["openshift-ai"]["mirrored_ts"] == entry["ts"]
    assert plugins["lvms"]["declared"] == entry["plugins"]["lvms"]["declared"]


def _checkout(tmp_path: Path, config: str | None) -> Path:
    """Create a checkout with ``config/global.yaml`` holding ``config``."""
    checkout = tmp_path / "enclave"
    (checkout / "config").mkdir(parents=True)
    if config is not None:
        (checkout / "config" / "global.yaml").write_text(config, encoding="utf-8")
    return checkout


@pytest.mark.usefixtures("fixed_code")
def test_show_defaults_to_checkout_working_dir(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """Without --working-dir, use the workingDir of the checkout config."""
    wd = tmp_path / "session"
    assert (
        _invoke(["history", "record", "--working-dir", str(wd), "--op", "sync"])[0] == 0
    )
    checkout = _checkout(tmp_path, f"workingDir: {wd}\n")
    mocker.patch.object(version_cli, "enclave_checkout_root", return_value=checkout)

    for args in ([], ["--format", "json"]):
        code, default = _invoke(["version", "show", *args])
        assert code == 0
        assert (
            default == _invoke(["version", "show", "--working-dir", str(wd), *args])[1]
        )
    assert "last operation: sync at " in _invoke(["version", "show"])[1]
    payload = json.loads(_invoke(["version", "show", "--format", "json"])[1])
    assert payload["last_operation"]["op"] == "sync"
    assert payload["plugins"] == {}


@pytest.mark.usefixtures("fixed_code")
def test_show_working_dir_overrides_config(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """An explicit --working-dir wins over the checkout config."""
    configured, explicit = tmp_path / "configured", tmp_path / "explicit"
    assert (
        _invoke([
            "history",
            "record",
            "--working-dir",
            str(configured),
            "--op",
            "sync",
        ])[0]
        == 0
    )
    checkout = _checkout(tmp_path, f"workingDir: {configured}\n")
    mocker.patch.object(version_cli, "enclave_checkout_root", return_value=checkout)
    code, output = _invoke(["version", "show", "--working-dir", str(explicit)])
    assert code == 0
    assert output.strip().endswith("| last operation: none recorded")


@pytest.mark.usefixtures("fixed_code")
def test_show_expands_home_in_working_dir(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """A workingDir under ~ is expanded."""
    home = tmp_path / "home"
    wd = home / "sessions" / "1"
    assert (
        _invoke(["history", "record", "--working-dir", str(wd), "--op", "sync"])[0] == 0
    )
    checkout = _checkout(tmp_path, "workingDir: ~/sessions/1\n")
    mocker.patch.object(version_cli, "enclave_checkout_root", return_value=checkout)
    code, output = _invoke(["version", "show"], env={"HOME": str(home)})
    assert code == 0
    assert "last operation: sync at " in output


@pytest.mark.usefixtures("fixed_code")
@pytest.mark.parametrize(
    "config",
    [
        None,
        "workingDir: [\n",
        "- not a mapping\n",
        "baseDomain: example.com\n",
        "workingDir: ''\n",
        "workingDir: sessions/1\n",
        "workingDir: 42\n",
    ],
)
def test_show_without_usable_config(
    tmp_path: Path, mocker: MockerFixture, config: str | None
) -> None:
    """Without a usable workingDir, print the line and identity only."""
    checkout = _checkout(tmp_path, config)
    mocker.patch.object(version_cli, "enclave_checkout_root", return_value=checkout)
    code, output = _invoke(["version", "show"])
    assert code == 0
    assert output.strip() == "Enclave release line 4.21 | identity 0.1.4"


# --- check-upgrade ---


@pytest.fixture
def check_env(mocker: MockerFixture) -> None:
    """Run check-upgrade as the 4.21 line with the shipped policy."""
    mocker.patch.object(version_cli, "release_line", return_value="4.21")
    mocker.patch.object(
        version_cli,
        "load_policy",
        return_value=load_policy(
            REPO_ROOT / "defaults" / "upgrade_paths.yaml",
            REPO_ROOT / "schemas" / "upgrade_paths.yaml",
        ),
    )


def _set_cluster(
    mocker: MockerFixture, version: str = "4.20.32", *, progressing: bool = False
) -> None:
    """Pin the cluster state seen by check-upgrade."""
    mocker.patch.object(
        version_cli,
        "cluster_state",
        return_value=ClusterState(version=version, progressing=progressing),
    )


def _check(wd: Path, *extra: str) -> tuple[int, str]:
    """Run check-upgrade for a sync against ``wd``."""
    return _invoke([
        "version",
        "check-upgrade",
        "--working-dir",
        str(wd),
        "--operation",
        "sync",
        *extra,
    ])


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_passes(mocker: MockerFixture, tmp_path: Path) -> None:
    """Accept a legacy 4.20.32 site and describe the facts."""
    _set_cluster(mocker)
    code, output = _check(tmp_path)
    assert code == 0
    assert output.strip() == (
        "Upgrade path check passed for sync: release line 4.21 accepts upgrades "
        "from 4.20; installed line 4.20 (from the cluster), release line 4.21, "
        "cluster OpenShift 4.20.32"
    )


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_rejects(mocker: MockerFixture, tmp_path: Path) -> None:
    """Reject a 4.20 site below 4.20.32 with the rule's message."""
    _set_cluster(mocker, "4.20.21")
    code, output = _check(tmp_path)
    assert code == 1
    assert "Enclave sync rejected: release line 4.21 does not accept" in output
    assert "cluster OpenShift 4.20.21" in output
    assert "OpenShift 4.20.32 or later" in output
    assert "Nothing was changed" in output


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_json(mocker: MockerFixture, tmp_path: Path) -> None:
    """Print the check's facts as JSON."""
    _set_cluster(mocker)
    code, output = _check(tmp_path, "--format", "json")
    assert code == 0
    payload = json.loads(output)
    assert payload["allowed"] is True
    assert payload["installed_line"] == "4.20"
    assert payload["target_line"] == "4.21"
    assert payload["operation"] == "sync"
    assert payload["override"] is False


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_override(mocker: MockerFixture, tmp_path: Path) -> None:
    """Warn and pass when the check is skipped."""
    _set_cluster(mocker, "4.20.21")
    result = CliRunner().invoke(
        cli,
        [
            "version",
            "check-upgrade",
            "--working-dir",
            str(tmp_path),
            "--operation",
            "upgrade",
            "--skip-version-check",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["allowed"] is False
    assert payload["override"] is True
    assert "WARNING: upgrade-path check for upgrade skipped" in result.stderr


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_errors(mocker: MockerFixture, tmp_path: Path) -> None:
    """Fail on an update in progress, a corrupt history or an unreadable cluster."""
    _set_cluster(mocker, progressing=True)
    code, output = _check(tmp_path)
    assert code == 1
    assert "cannot check the upgrade path: An OpenShift update is in" in output

    _set_cluster(mocker)
    path = history_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("not json\n", encoding="utf-8")
    code, output = _check(tmp_path)
    assert code == 1
    assert "Invalid installation history line" in output

    path.unlink()
    mocker.patch.object(
        version_cli, "cluster_state", side_effect=ClusterVersionError("no kubeconfig")
    )
    code, output = _check(tmp_path)
    assert code == 1
    assert "no kubeconfig" in output


@pytest.mark.usefixtures("check_env")
def test_check_upgrade_error_override(mocker: MockerFixture, tmp_path: Path) -> None:
    """Skipping the check also passes when it cannot run."""
    mocker.patch.object(
        version_cli, "cluster_state", side_effect=ClusterVersionError("no kubeconfig")
    )
    code, output = _check(tmp_path, "--skip-version-check", "--format", "json")
    assert code == 0
    assert '"override": true' in output
    assert "no kubeconfig" in output


@pytest.mark.usefixtures("fixed_code")
def test_record_started(tmp_path: Path) -> None:
    """Record a started upgrade, which readers of successes ignore."""
    wd = str(tmp_path)
    code, _ = _invoke([
        "history",
        "record",
        "--working-dir",
        wd,
        "--op",
        "upgrade",
        "--result",
        "started",
        "--details",
        '{"from_line": "4.20", "to_line": "4.21", "override": false}',
    ])
    assert code == 0
    (entry,) = read_entries(history_path(tmp_path))
    assert entry["result"] == "started"
    assert entry["details"]["to_line"] == "4.21"
    _, output = _invoke(["version", "show", "--working-dir", wd])
    assert output.strip().endswith("last operation: none recorded")
