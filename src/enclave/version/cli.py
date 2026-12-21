"""Click commands for ``enclave version`` and ``enclave history``.

``enclave version show`` prints the release line and identity of the running
code and, given a working directory, the last successful operation recorded
in its installation history. Scripts print it as a header so every log shows
which code ran against which installation.

``enclave history record`` appends an entry for a completed operation to the
installation history. Playbooks call it as their last step, so only
successful operations are recorded. The entry is filled with the release
line, identity, the cluster's completed OpenShift version (best effort), the
user, and the log file (``--log``, defaulting to ``$ANSIBLE_LOG_PATH``).
"""

import json
import logging
from pathlib import Path
from typing import Any

import click

from enclave.version.cluster import completed_cluster_version
from enclave.version.errors import VersionError
from enclave.version.history import (
    OPERATIONS,
    HistoryEntry,
    append_entry,
    current_user,
    history_path,
    last_success,
    utc_timestamp,
)
from enclave.version.identity import resolve_identity
from enclave.version.line import release_line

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
    return details


@click.group()
def version() -> None:
    """Show the Enclave release line and identity."""


@version.command("show")
@click.option(
    "--working-dir",
    type=WORKING_DIR_TYPE,
    default=None,
    help="Enclave working directory; adds its last recorded operation.",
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
    try:
        line = release_line()
        last = last_success(history_path(working_dir)) if working_dir else None
    except VersionError as exc:
        raise click.ClickException(str(exc)) from exc
    identity = resolve_identity()

    if output_format == "json":
        payload: dict[str, Any] = {"line": line, "identity": identity}
        if working_dir is not None:
            payload["last_operation"] = last
        click.echo(json.dumps(payload))
        return

    header = f"Enclave release line {line} | identity {identity}"
    if working_dir is not None:
        header += f" | last operation: {_describe_entry(last)}"
    click.echo(header)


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
    "--details",
    default=None,
    help='Operation details as a JSON object, e.g. \'{"plugin": "lvms"}\'.',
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
    details: str | None,
    log_file: str | None,
    no_cluster: bool,
) -> None:
    """Append a successful operation to the installation history."""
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
        )
        append_entry(path, entry)
    except VersionError as exc:
        raise click.ClickException(str(exc)) from exc
    logger.info("Recorded %s in %s", operation, path)
