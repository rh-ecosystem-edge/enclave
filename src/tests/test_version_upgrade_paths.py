"""Tests for the upgrade-path policy and the installed-line derivation."""

from pathlib import Path
from typing import Any

import pytest

from enclave.version.cluster import ClusterVersions
from enclave.version.errors import UpgradePolicyError
from enclave.version.installed import (
    completed_line,
    is_completion,
    line_key,
)
from enclave.version.upgrade_paths import (
    FromState,
    LineRule,
    UpgradePolicy,
    check_upgrade,
    load_policy,
    version_key,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SCHEMA = REPO_ROOT / "schemas" / "upgrade_paths.yaml"
MESSAGE = "Upgrade to OpenShift 4.20.32 with the latest 4.20 release first."
POLICY_421 = UpgradePolicy(
    line_rule=LineRule(
        accepted=(FromState("4.20", "4.20.32"),), missing="cluster", message=MESSAGE
    )
)


ON_LINE = "on-line"


def _entry(
    op: str,
    line: str,
    result: str = "success",
    *,
    cluster_version: str | None = ON_LINE,
    **details: object,
) -> dict[str, Any]:
    """Build a history entry; its cluster version defaults to ``<line>.32``."""
    return {
        "v": 1,
        "ts": "2026-12-28T10:00:00Z",
        "op": op,
        "result": result,
        "line": line,
        "cluster_version": f"{line}.32"
        if cluster_version == ON_LINE
        else cluster_version,
        "details": details,
    }


def _upgrade(
    line: str,
    *,
    mgmt_cluster: bool = True,
    operators: bool = True,
    cluster_version: str | None = ON_LINE,
) -> dict[str, Any]:
    """Build a successful upgrade entry with the given phases."""
    return _entry(
        "upgrade",
        line,
        cluster_version=cluster_version,
        mgmt_cluster=mgmt_cluster,
        operators=operators,
    )


def _cluster(completed: str, desired: str | None = None) -> ClusterVersions:
    """Build the cluster versions; the desired version defaults to the completed."""
    return ClusterVersions(completed=completed, desired=desired or completed)


# --- installed line ---


def test_line_key() -> None:
    """Order release lines numerically."""
    assert line_key("4.9") < line_key("4.10")
    with pytest.raises(ValueError, match="not a release line"):
        line_key("4.20.1")


@pytest.mark.parametrize(
    ("entry", "expected"),
    [
        (_entry("bootstrap", "4.20"), True),
        (_entry("deploy-cluster", "4.20"), True),
        (_upgrade("4.21"), True),
        (_upgrade("4.21", operators=False), False),
        (_upgrade("4.21", mgmt_cluster=False), False),
        (_entry("upgrade", "4.21"), False),
        ({**_upgrade("4.21"), "details": "x"}, False),
        (_entry("sync", "4.21"), False),
        (_entry("deploy-plugin", "4.21"), False),
        (_entry("bootstrap", "4.20", "failure"), False),
        # The run left OpenShift on another minor (a version override).
        (_upgrade("4.21", cluster_version="4.20.32"), False),
        (_entry("bootstrap", "4.21", cluster_version="4.20.32"), False),
        # The cluster version couldn't be read.
        (_upgrade("4.21", cluster_version=None), False),
        (_upgrade("4.21", cluster_version="latest"), False),
    ],
)
def test_is_completion(entry: dict[str, Any], expected: bool) -> None:
    """Only fresh installs and full upgrades complete a line."""
    assert is_completion(entry) is expected


def test_completed_line_ignores_syncs_and_partial_upgrades() -> None:
    """Syncs, plugin operations and partial upgrades never advance the line."""
    entries = [
        _entry("bootstrap", "4.20"),
        _entry("sync", "4.21"),
        _upgrade("4.21", operators=False),
        _entry("deploy-plugin", "4.21"),
    ]
    assert completed_line(entries) == "4.20"
    assert completed_line([*entries, _upgrade("4.21")]) == "4.21"
    assert completed_line([]) is None


def test_completed_line_skips_runs_on_another_minor() -> None:
    """A full upgrade left on another OpenShift minor doesn't complete its line."""
    entries = [
        _entry("bootstrap", "4.20"),
        _upgrade("4.21", cluster_version="4.20.32"),
    ]
    assert completed_line(entries) == "4.20"


# --- policy ---


def test_shipped_policy_is_valid() -> None:
    """The shipped policy validates and accepts 4.20.32 or later from 4.20."""
    policy = load_policy(REPO_ROOT / "defaults" / "upgrade_paths.yaml", SCHEMA)
    assert policy.line_rule.accepted == (FromState("4.20", "4.20.32"),)
    assert policy.line_rule.missing == "cluster"
    assert "4.20.32" in policy.line_rule.message


def _write_policy(tmp_path: Path, content: str) -> Path:
    """Write a policy file and return its path."""
    path = tmp_path / "upgrade_paths.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_policy_without_cluster_version(tmp_path: Path) -> None:
    """A from entry without cluster_version accepts any cluster version."""
    path = _write_policy(
        tmp_path,
        'rules:\n- dimension: line\n  from:\n  - line: "4.21"\n'
        "  missing: reject\n  message: m\n",
    )
    assert load_policy(path, SCHEMA).line_rule == LineRule(
        accepted=(FromState("4.21", None),), missing="reject", message="m"
    )


LINE_RULE = "- dimension: line\n  from: []\n  missing: cluster\n  message: m\n"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (LINE_RULE.replace("[]", "[{line: 4.20}]"), "Invalid"),
        (
            LINE_RULE.replace("[]", '[{line: "4.20", cluster_version: "4.20.32"}]'),
            "Invalid",
        ),
        (LINE_RULE.replace("line", "plugin", 1), "Invalid"),
        (LINE_RULE.replace("cluster", "allow"), "Invalid"),
        (LINE_RULE * 2, "exactly one 'line' rule"),
        ("[\n", "Cannot read"),
    ],
)
def test_policy_rejects_invalid(tmp_path: Path, content: str, message: str) -> None:
    """Reject policies that don't match the schema or have no single line rule."""
    if not content.startswith("["):
        content = f"rules:\n{content}"
    with pytest.raises(UpgradePolicyError, match=message):
        load_policy(_write_policy(tmp_path, content), SCHEMA)


def test_policy_rejects_invalid_schema(tmp_path: Path) -> None:
    """Report a broken schema file."""
    schema = tmp_path / "schema.yaml"
    schema.write_text("type: 5\n", encoding="utf-8")
    policy = REPO_ROOT / "defaults" / "upgrade_paths.yaml"
    with pytest.raises(UpgradePolicyError, match=r"Invalid .*schema\.yaml"):
        load_policy(policy, schema)


def test_policy_missing_file(tmp_path: Path) -> None:
    """Report a missing policy file."""
    with pytest.raises(UpgradePolicyError, match="Cannot read"):
        load_policy(tmp_path / "missing.yaml", SCHEMA)


def test_version_key() -> None:
    """Compare OpenShift versions numerically, prereleases below their release."""
    assert version_key("4.20.9") < version_key("4.20.32")
    assert version_key("4.20.31") < version_key("4.20.32-rc.0")
    assert version_key("4.20.32-rc.0") < version_key("4.20.32")
    with pytest.raises(UpgradePolicyError, match="not an OpenShift version"):
        version_key("latest")


# --- check ---


@pytest.mark.parametrize(
    ("entries", "cluster_version", "installed", "source"),
    [
        # Legacy 4.20 site on the bridge's minimum OpenShift, no history.
        ([], "4.20.32", "4.20", "cluster"),
        ([], "4.20.40", "4.20", "cluster"),
        # 4.21 bundle synced but not upgraded yet.
        (
            [_entry("bootstrap", "4.20"), _entry("sync", "4.21")],
            "4.20.32",
            "4.20",
            "history",
        ),
        # Upgrade with the operator phase disabled: OpenShift reached 4.21.
        (
            [_entry("bootstrap", "4.20"), _upgrade("4.21", operators=False)],
            "4.21.32",
            "4.20",
            "history",
        ),
        # Completed 4.21: reruns pass the line rule.
        ([_entry("bootstrap", "4.20"), _upgrade("4.21")], "4.21.32", "4.21", "history"),
        # Fresh 4.21 install.
        ([_entry("bootstrap", "4.21")], "4.21.32", "4.21", "history"),
        # Legacy site already on 4.21.
        ([], "4.21.32", "4.21", "cluster"),
        # 4.21 run with a 4.20 OpenShift override: no completion, legacy.
        (
            [_entry("bootstrap", "4.21", cluster_version="4.20.32")],
            "4.20.32",
            "4.20",
            "cluster",
        ),
    ],
)
def test_check_allows(
    entries: list[dict[str, Any]], cluster_version: str, installed: str, source: str
) -> None:
    """Accept installations on the 4.21 line or a 4.20.32+ predecessor."""
    result = check_upgrade(POLICY_421, entries, _cluster(cluster_version), "4.21")
    assert result.allowed, result.reason
    assert (result.installed_line, result.installed_source) == (installed, source)
    assert result.message is None


@pytest.mark.parametrize(
    ("entries", "cluster_version", "reason"),
    [
        # Legacy 4.20 site below the bridge's minimum OpenShift.
        ([], "4.20.21", "does not accept installed line 4.20 with OpenShift"),
        ([_entry("bootstrap", "4.20")], "4.20.21", "does not accept installed line"),
        # Two lines behind.
        ([], "4.19.40", "does not accept installed line 4.19"),
        # A prerelease of the minimum version.
        ([], "4.20.32-rc.0", "does not accept installed line 4.20"),
    ],
)
def test_check_rejects_with_message(
    entries: list[dict[str, Any]], cluster_version: str, reason: str
) -> None:
    """Reject unsupported predecessors and show the rule's message."""
    result = check_upgrade(POLICY_421, entries, _cluster(cluster_version), "4.21")
    assert not result.allowed
    assert reason in result.reason
    assert result.message == MESSAGE


def test_check_rejects_newer_cluster() -> None:
    """Reject a cluster on a newer OpenShift minor than the release line."""
    entries = [_entry("bootstrap", "4.22")]
    result = check_upgrade(POLICY_421, entries, _cluster("4.22.3"), "4.21")
    assert not result.allowed
    assert "downgrades are not supported" in result.reason
    assert result.message is None


def test_history_wins_over_manual_cluster_update() -> None:
    """A manually updated cluster doesn't replace the history's line upward."""
    policy = UpgradePolicy(
        line_rule=LineRule(
            accepted=(FromState("4.21", None),), missing="cluster", message="m"
        )
    )
    entries = [_entry("bootstrap", "4.20"), _entry("sync", "4.21")]
    result = check_upgrade(policy, entries, _cluster("4.21.32"), "4.22")
    assert not result.allowed
    assert (result.installed_line, result.installed_source) == ("4.20", "history")


def test_check_missing_reject() -> None:
    """``missing: reject`` refuses installations without a completed line."""
    policy = UpgradePolicy(
        line_rule=LineRule(accepted=(), missing="reject", message="m")
    )
    result = check_upgrade(policy, [_entry("sync", "4.21")], _cluster("4.21.1"), "4.21")
    assert not result.allowed
    assert "no completed Enclave line" in result.reason
    assert result.installed_line is None
    assert result.message == "m"


def test_check_errors_on_bad_cluster_version() -> None:
    """A cluster version that isn't an OpenShift version is an error."""
    with pytest.raises(UpgradePolicyError, match="not an OpenShift version"):
        check_upgrade(POLICY_421, [], _cluster("latest"), "4.21")


def test_check_errors_on_bad_desired_version() -> None:
    """A desired version that isn't an OpenShift version is an error."""
    with pytest.raises(UpgradePolicyError, match="not an OpenShift version"):
        check_upgrade(POLICY_421, [], _cluster("4.20.32", "latest"), "4.21")


def test_check_rejects_update_to_newer_minor() -> None:
    """Reject an older bundle while OpenShift updates to a newer minor."""
    entries = [_entry("bootstrap", "4.21")]
    result = check_upgrade(POLICY_421, entries, _cluster("4.21.32", "4.22.22"), "4.21")
    assert not result.allowed
    assert "is updating to OpenShift 4.22.22" in result.reason
    assert result.desired_version == "4.22.22"


def test_check_allows_update_to_release_line() -> None:
    """An OpenShift update to the release line doesn't block reruns."""
    entries = [_entry("bootstrap", "4.20")]
    result = check_upgrade(POLICY_421, entries, _cluster("4.20.32", "4.21.32"), "4.21")
    assert result.allowed
    assert result.installed_line == "4.20"


def test_check_without_desired_version() -> None:
    """A ClusterVersion without a desired version uses the completed one only."""
    result = check_upgrade(
        POLICY_421, [], ClusterVersions(completed="4.20.32", desired=None), "4.21"
    )
    assert result.allowed


def test_history_required_rejects_bridge_on_another_minor() -> None:
    """A 4.21 run left on OpenShift 4.20, then updated by hand, isn't a bridge."""
    policy = UpgradePolicy(
        line_rule=LineRule(
            accepted=(FromState("4.21", None),), missing="reject", message="m"
        )
    )
    entries = [_upgrade("4.21", cluster_version="4.20.32")]
    result = check_upgrade(policy, entries, _cluster("4.21.32"), "4.22")
    assert not result.allowed
    assert "no completed Enclave line" in result.reason

    entries.append(_upgrade("4.21"))
    assert check_upgrade(policy, entries, _cluster("4.21.32"), "4.22").allowed
