"""Decide whether this Enclave release may sync or upgrade an installation.

The shipped ``defaults/upgrade_paths.yaml`` lists the installed states this
release accepts, validated against ``schemas/upgrade_paths.yaml``. Each rule
checks one dimension of the installed state; the ``line`` rule is the only
dimension so far::

    rules:
    - dimension: line
      from:
      - line: "4.20"
        cluster_version: ">=4.20.32"
      missing: cluster
      message: Upgrade to OpenShift 4.20.32 with the latest 4.20 release first.

:func:`check_upgrade` evaluates the line rule:

* The *installed line* is the lower of the completed line in the history (see
  :mod:`enclave.version.installed`) and the cluster's completed OpenShift
  minor. Without a completed line, ``missing: cluster`` uses the cluster minor
  instead, and ``missing: reject`` rejects.
* A cluster whose OpenShift minor is newer than this release line is rejected:
  downgrades are not supported.
* A site already on this release line passes.
* A site on an older line passes when a ``from`` entry names that line and the
  cluster's completed OpenShift version is at least its ``cluster_version``.

Only completed versions are used, so an OpenShift update in progress doesn't
change the outcome until it completes. An invalid policy or an unparseable
cluster version raises :class:`~enclave.version.errors.UpgradePolicyError`.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import jsonschema
import yaml

from enclave.utils import package_data_path
from enclave.version.errors import UpgradePolicyError
from enclave.version.installed import completed_line, line_key
from enclave.version.line import minor_of

VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.(\d+)")
MISSING_CLUSTER = "cluster"
SOURCE_HISTORY = "history"
SOURCE_CLUSTER = "cluster"


@dataclass(frozen=True)
class FromState:
    """An installed state accepted by the line rule."""

    line: str
    min_cluster_version: str | None


@dataclass(frozen=True)
class LineRule:
    """The ``line`` rule of the upgrade-path policy."""

    accepted: tuple[FromState, ...]
    missing: str
    message: str


@dataclass(frozen=True)
class UpgradePolicy:
    """Upgrade-path policy of this release."""

    line_rule: LineRule


@dataclass(frozen=True)
class CheckResult:
    """Outcome of an upgrade-path check, with the facts it was based on."""

    allowed: bool
    reason: str
    target_line: str
    installed_line: str | None
    installed_source: str | None
    completed_line: str | None
    cluster_version: str
    message: str | None = None


def _read_yaml(path: Path) -> object:
    """Return the parsed YAML document at ``path``.

    Raises UpgradePolicyError when it cannot be read or parsed.
    """
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise UpgradePolicyError(f"Cannot read {path}: {exc}") from exc


def load_policy(
    policy_file: Path | None = None, schema_file: Path | None = None
) -> UpgradePolicy:
    """Load and validate the upgrade-path policy.

    ``policy_file`` and ``schema_file`` default to the shipped
    ``defaults/upgrade_paths.yaml`` and ``schemas/upgrade_paths.yaml``.
    Raises UpgradePolicyError when either cannot be read, the policy does not
    match the schema, or it does not have exactly one ``line`` rule.
    """
    policy_path = policy_file or package_data_path("defaults", "upgrade_paths.yaml")
    schema_path = schema_file or package_data_path("schemas", "upgrade_paths.yaml")
    data = _read_yaml(policy_path)
    schema = _read_yaml(schema_path)
    try:
        jsonschema.validate(data, schema)
    except jsonschema.ValidationError as exc:
        raise UpgradePolicyError(f"Invalid {policy_path}: {exc.message}") from exc
    except jsonschema.SchemaError as exc:
        raise UpgradePolicyError(f"Invalid {schema_path}: {exc.message}") from exc

    rules = data["rules"] if isinstance(data, dict) else []
    line_rules = [rule for rule in rules if rule["dimension"] == "line"]
    if len(line_rules) != 1:
        raise UpgradePolicyError(
            f"{policy_path} must have exactly one 'line' rule, found {len(line_rules)}"
        )
    rule = line_rules[0]
    accepted = tuple(
        FromState(
            line=state["line"],
            min_cluster_version=state["cluster_version"].removeprefix(">=")
            if "cluster_version" in state
            else None,
        )
        for state in rule["from"]
    )
    return UpgradePolicy(
        line_rule=LineRule(
            accepted=accepted, missing=rule["missing"], message=rule["message"]
        )
    )


def version_key(version: str) -> tuple[int, int, int]:
    """Return a sortable key for an OpenShift version, ignoring any suffix.

    Raises UpgradePolicyError when ``version`` does not start with
    major.minor.patch.
    """
    match = VERSION_PATTERN.match(version)
    if match is None:
        raise UpgradePolicyError(f"{version!r} is not an OpenShift version")
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _installed(
    rule: LineRule, completed: str | None, cluster_minor: str
) -> tuple[str, str] | None:
    """Return the installed line and its source, or None if it is unknown."""
    if completed is None:
        if rule.missing != MISSING_CLUSTER:
            return None
        return cluster_minor, SOURCE_CLUSTER
    if line_key(completed) <= line_key(cluster_minor):
        return completed, SOURCE_HISTORY
    return cluster_minor, SOURCE_CLUSTER


def _accepts(state: FromState, installed_line: str, cluster_version: str) -> bool:
    """Return True if ``state`` accepts the installed line and cluster version."""
    if state.line != installed_line:
        return False
    if state.min_cluster_version is None:
        return True
    return version_key(cluster_version) >= version_key(state.min_cluster_version)


def check_upgrade(
    policy: UpgradePolicy,
    entries: list[dict[str, Any]],
    cluster_version: str,
    target_line: str,
) -> CheckResult:
    """Check whether release line ``target_line`` accepts the installation.

    ``entries`` is the installation history, oldest first, and
    ``cluster_version`` the newest completed OpenShift version of the
    management cluster. Raises UpgradePolicyError when the cluster version
    cannot be parsed.
    """
    cluster_minor = minor_of(cluster_version)
    if cluster_minor is None:
        raise UpgradePolicyError(
            f"Cluster version {cluster_version!r} is not an OpenShift version"
        )

    rule = policy.line_rule
    completed = completed_line(entries)
    installed = _installed(rule, completed, cluster_minor)

    def result(
        reason: str, *, allowed: bool, message: str | None = None
    ) -> CheckResult:
        """Build a CheckResult with the facts gathered so far."""
        return CheckResult(
            allowed=allowed,
            reason=reason,
            target_line=target_line,
            installed_line=installed[0] if installed else None,
            installed_source=installed[1] if installed else None,
            completed_line=completed,
            cluster_version=cluster_version,
            message=message,
        )

    if line_key(cluster_minor) > line_key(target_line):
        return result(
            f"the management cluster runs OpenShift {cluster_version}, newer "
            f"than release line {target_line}; downgrades are not supported",
            allowed=False,
        )
    if installed is None:
        return result(
            "the installation history records no completed Enclave line",
            allowed=False,
            message=rule.message,
        )
    installed_line = installed[0]
    if installed_line == target_line:
        return result(
            f"the installation is on release line {target_line}", allowed=True
        )
    if any(_accepts(state, installed_line, cluster_version) for state in rule.accepted):
        return result(
            f"release line {target_line} accepts upgrades from {installed_line}",
            allowed=True,
        )
    return result(
        f"release line {target_line} does not accept installed line "
        f"{installed_line} with OpenShift {cluster_version}",
        allowed=False,
        message=rule.message,
    )
