"""Click commands for ``enclave version`` and ``enclave history``.

``enclave version show`` prints the release line and identity of the running
code and the last successful operation recorded in the installation history
of a working directory: ``--working-dir``, else the ``workingDir`` set in the
active checkout's ``config/global.yaml`` (best effort; without one, only the
line and identity are printed). Scripts print it as a header so every log shows
which code ran against which installation. The JSON format also includes the
latest recorded plugin versions.

``enclave version check-upgrade`` checks the installation in a working
directory against the upgrade-path policy of the running code (see
:mod:`enclave.version.upgrade_paths`) and exits non-zero when the policy
rejects it, or when the history or the cluster cannot be read.
``--skip-version-check`` turns a rejection or error into a warning.

``enclave history record`` appends an entry for an operation to the
installation history. Playbooks call it as their last step, so only
successful operations are recorded as ``success``; ``--result started``
records an upgrade that passed its upgrade-path check. The entry is filled with the release
line, identity, the cluster's completed OpenShift version (best effort), the
user, the log file (``--log``, defaulting to ``$ANSIBLE_LOG_PATH``), and the
versions of the plugins the operation mirrored or declared
(``--mirrored-plugins``, ``--declared-plugins``).
"""

import json
import logging
from pathlib import Path
from typing import Any

import click
import yaml

from enclave.utils import enclave_checkout_root
from enclave.version.cluster import cluster_state, completed_cluster_version
from enclave.version.errors import VersionError
from enclave.version.history import (
    OPERATIONS,
    RESULT_SUCCESS,
    RESULTS,
    HistoryEntry,
    append_entry,
    current_user,
    history_path,
    last_success_in,
    read_entries,
    utc_timestamp,
)
from enclave.version.identity import resolve_identity
from enclave.version.line import release_line
from enclave.version.plugins import plugin_state, plugins_field
from enclave.version.upgrade_paths import CheckResult, check_upgrade, load_policy

logger = logging.getLogger(__name__)

WORKING_DIR_TYPE = click.Path(file_okay=False, path_type=Path)


def _describe_entry(entry: dict[str, Any] | None) -> str:
    """Return a one-line description of a history entry for the header."""
    if entry is None:
        return "none recorded"
    return (
        f"{entry.get('op', '?')} at {entry.get('ts', '?')} "
        f"(line {entry.get('line', '?')}, identity {entry.get('identity', '?')})"
    )


def _default_working_dir() -> Path | None:
    """Return the ``workingDir`` of the active checkout's config, or None.

    Best effort: a missing checkout or config, or a config without an absolute
    ``workingDir``, yields None.
    """
    checkout = enclave_checkout_root()
    if checkout is None:
        return None
    config = checkout / "config" / "global.yaml"
    try:
        data = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.debug("No working directory from %s: %s", config, exc)
        return None
    working_dir = data.get("workingDir") if isinstance(data, dict) else None
    if not isinstance(working_dir, str) or not working_dir.strip():
        logger.debug("No workingDir in %s", config)
        return None
    try:
        path = Path(working_dir.strip()).expanduser()
    except RuntimeError:
        return None
    if not path.is_absolute():
        logger.debug("workingDir in %s is not absolute: %s", config, working_dir)
        return None
    return path


def _split_names(raw: str) -> list[str]:
    """Split a comma-separated list of names, dropping blanks and duplicates."""
    names: list[str] = []
    for name in (part.strip() for part in raw.split(",")):
        if name and name not in names:
            names.append(name)
    return names


def _parse_details(raw: str | None) -> dict[str, Any]:
    """Parse the ``--details`` JSON object; raise a usage error otherwise."""
    if raw is None:
        return {}
    try:
        details = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise click.BadParameter(
            f"not valid JSON: {exc}", param_hint="--details"
        ) from exc
    if not isinstance(details, dict):
        raise click.BadParameter("must be a JSON object", param_hint="--details")
    try:
        json.dumps(details, allow_nan=False)
    except ValueError as exc:
        raise click.BadParameter(
            "must not contain NaN or Infinity", param_hint="--details"
        ) from exc
    return details


@click.group()
def version() -> None:
    """Show the Enclave release line and identity."""


@version.command("show")
@click.option(
    "--working-dir",
    type=WORKING_DIR_TYPE,
    default=None,
    help=(
        "Enclave working directory; adds its last recorded operation "
        "(and plugin versions in JSON). Defaults to the workingDir in the "
        "active checkout's config/global.yaml."
    ),
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["line", "json"]),
    default="line",
    show_default=True,
    help="Output a one-line header or a JSON object.",
)
def show(working_dir: Path | None, output_format: str) -> None:
    """Print the release line and identity of the running code."""
    working_dir = working_dir or _default_working_dir()
    try:
        line = release_line()
        entries = read_entries(history_path(working_dir)) if working_dir else []
    except VersionError as exc:
        raise click.ClickException(str(exc)) from exc
    identity = resolve_identity()
    last = last_success_in(entries)

    if output_format == "json":
        payload: dict[str, Any] = {"line": line, "identity": identity}
        if working_dir is not None:
            payload["last_operation"] = last
            payload["plugins"] = plugin_state(entries)
        click.echo(json.dumps(payload))
        return

    header = f"Enclave release line {line} | identity {identity}"
    if working_dir is not None:
        header += f" | last operation: {_describe_entry(last)}"
    click.echo(header)


def _describe_check(result: CheckResult) -> str:
    """Return the facts an upgrade-path check was based on, as one line."""
    installed = result.installed_line or "unknown"
    if result.installed_source:
        installed += f" (from the {result.installed_source})"
    return (
        f"installed line {installed}, release line {result.target_line}, "
        f"cluster OpenShift {result.cluster_version}"
    )


def _warn_skipped(operation: str, problem: str) -> None:
    """Print a prominent warning that the upgrade-path check was skipped."""
    banner = "!" * 72
    click.echo(
        f"{banner}\nWARNING: upgrade-path check for {operation} skipped "
        f"(--skip-version-check): {problem}\n"
        f"Enclave does not support this {operation}; continue at your own risk."
        f"\n{banner}",
        err=True,
    )


@version.command("check-upgrade")
@click.option(
    "--working-dir",
    type=WORKING_DIR_TYPE,
    required=True,
    help="Enclave working directory that holds the installation history.",
)
@click.option(
    "--operation",
    type=click.Choice(["sync", "upgrade"]),
    required=True,
    help="Operation about to run with this code.",
)
@click.option(
    "--skip-version-check",
    is_flag=True,
    help="Warn instead of failing when the check rejects or cannot run.",
)
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    show_default=True,
    help="Output a message or a JSON object with the check's facts.",
)
def check_upgrade_command(
    working_dir: Path, operation: str, skip_version_check: bool, output_format: str
) -> None:
    """Check that this code may sync or upgrade the installation."""
    result: CheckResult | None = None
    problem: str | None = None
    try:
        target = release_line()
        policy = load_policy()
        entries = read_entries(history_path(working_dir), strict=True)
        result = check_upgrade(policy, entries, cluster_state(), target)
    except VersionError as exc:
        problem = f"cannot check the upgrade path: {exc}"
    if result is not None and not result.allowed:
        problem = f"{result.reason}; {_describe_check(result)}"
        if result.message:
            problem += f"\n{result.message}"

    if output_format == "json":
        payload: dict[str, Any] = result.to_dict() if result else {"allowed": False}
        payload["operation"] = operation
        payload["override"] = problem is not None and skip_version_check
        click.echo(json.dumps(payload))

    if problem is None and result is not None:
        if output_format == "text":
            click.echo(
                f"Upgrade path check passed for {operation}: {result.reason}; "
                f"{_describe_check(result)}"
            )
        return
    problem = problem or "no result"
    if skip_version_check:
        _warn_skipped(operation, problem)
        return
    raise click.ClickException(
        f"Enclave {operation} rejected: {problem}\n"
        "Nothing was changed. Use --skip-version-check to override."
    )


@click.group()
def history() -> None:
    """Record Enclave operations in the installation history."""


@history.command("record")
@click.option(
    "--working-dir",
    type=WORKING_DIR_TYPE,
    required=True,
    help="Enclave working directory that holds the installation history.",
)
@click.option(
    "--op",
    "operation",
    type=click.Choice(OPERATIONS),
    required=True,
    help="Completed operation to record.",
)
@click.option(
    "--result",
    type=click.Choice(RESULTS),
    default=RESULT_SUCCESS,
    show_default=True,
    help="Result of the operation: completed, or an upgrade about to start.",
)
@click.option(
    "--details",
    default=None,
    help='Operation details as a JSON object, e.g. \'{"plugin": "lvms"}\'.',
)
@click.option(
    "--mirrored-plugins",
    default="",
    help="Comma-separated plugins whose operator content the operation mirrored.",
)
@click.option(
    "--declared-plugins",
    default="",
    help="Comma-separated plugins whose operator versions the operation set.",
)
@click.option(
    "--fresh-mirror",
    is_flag=True,
    help="The mirror covered only each operator's version, not its init_version.",
)
@click.option(
    "--log",
    "log_file",
    envvar="ANSIBLE_LOG_PATH",
    default=None,
    help="Log file of the operation. [default: $ANSIBLE_LOG_PATH]",
)
@click.option(
    "--no-cluster",
    is_flag=True,
    help="Do not query the cluster for its OpenShift version.",
)
def record(
    working_dir: Path,
    operation: str,
    result: str,
    details: str | None,
    mirrored_plugins: str,
    declared_plugins: str,
    fresh_mirror: bool,
    log_file: str | None,
    no_cluster: bool,
) -> None:
    """Append an operation to the installation history."""
    parsed_details = _parse_details(details)
    path = history_path(working_dir)
    try:
        entry = HistoryEntry(
            op=operation,
            line=release_line(),
            identity=resolve_identity(),
            cluster_version=None if no_cluster else completed_cluster_version(),
            user=current_user(),
            log=log_file or None,
            ts=utc_timestamp(),
            details=parsed_details,
            plugins=plugins_field(
                _split_names(mirrored_plugins),
                _split_names(declared_plugins),
                fresh_mirror=fresh_mirror,
            ),
            result=result,
        )
        append_entry(path, entry)
    except VersionError as exc:
        raise click.ClickException(str(exc)) from exc
    logger.info("Recorded %s (%s) in %s", operation, result, path)
