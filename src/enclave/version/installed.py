"""Derive the completed Enclave release line from the installation history.

An installation completes a release line L when one of these operations
succeeds on line L and leaves the management cluster on OpenShift L (the
entry's ``cluster_version``):

* ``bootstrap`` or ``deploy-cluster`` (a fresh install), or
* ``upgrade`` with both ``details.mgmt_cluster`` and ``details.operators``
  true (the management cluster and the operators were both reconciled).

Syncs, plugin operations and upgrades with a phase disabled never complete a
line, so extracting or syncing a newer bundle does not change it. Neither
does a run that left OpenShift on another minor (an OpenShift version
override) or whose cluster version could not be read; a later manual
OpenShift update does not turn such a run into a completion.
"""

from typing import Any

from enclave.version.history import RESULT_SUCCESS
from enclave.version.line import LINE_PATTERN, minor_of

FRESH_INSTALL_OPERATIONS = ("bootstrap", "deploy-cluster")
UPGRADE_PHASES = ("mgmt_cluster", "operators")


def line_key(line: str) -> tuple[int, int]:
    """Return a sortable key for a release line ("4.21" -> (4, 21)).

    Raises ValueError when ``line`` is not a major.minor release line.
    """
    match = LINE_PATTERN.fullmatch(line)
    if match is None:
        raise ValueError(f"{line!r} is not a release line")
    return int(match.group(1)), int(match.group(2))


def is_completion(entry: dict[str, Any]) -> bool:
    """Return True if ``entry`` is a successful operation that completes a line."""
    if entry.get("result") != RESULT_SUCCESS:
        return False
    cluster_version = entry.get("cluster_version")
    if not isinstance(cluster_version, str):
        return False
    if minor_of(cluster_version) != entry.get("line"):
        return False
    operation = entry.get("op")
    if operation in FRESH_INSTALL_OPERATIONS:
        return True
    if operation != "upgrade":
        return False
    details = entry.get("details")
    return isinstance(details, dict) and all(
        details.get(phase) is True for phase in UPGRADE_PHASES
    )


def completed_line(entries: list[dict[str, Any]]) -> str | None:
    """Return the line of the newest completion in ``entries``, or None.

    ``entries`` are ordered oldest first.
    """
    for entry in reversed(entries):
        if is_completion(entry):
            return str(entry["line"])
    return None
