"""Derive the completed Enclave release line from the installation history.

An installation completes a release line L when one of these operations
succeeds on line L:

* ``bootstrap`` or ``deploy-cluster`` (a fresh install), or
* ``upgrade`` with both ``details.mgmt_cluster`` and ``details.operators``
  true (the management cluster and the operators were both reconciled).

Syncs, plugin operations and upgrades with a phase disabled never complete a
line, so extracting or syncing a newer bundle does not change it.

An ``upgrade`` entry with ``result: started`` records that an upgrade to
``details.to_line`` passed its upgrade-path check. Until a completion follows
it, it identifies a retry of that upgrade (see :func:`pending_upgrade`).
"""

import re
from typing import Any

from enclave.version.errors import HistoryError
from enclave.version.history import RESULT_STARTED, RESULT_SUCCESS

LINE_PATTERN = re.compile(r"(\d+)\.(\d+)")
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

    ``entries`` are ordered oldest first. Raises HistoryError when the newest
    completion does not name a valid release line.
    """
    for entry in reversed(entries):
        if not is_completion(entry):
            continue
        line = entry.get("line")
        if not isinstance(line, str) or LINE_PATTERN.fullmatch(line) is None:
            raise HistoryError(
                f"Installation history entry {entry.get('op')} at "
                f"{entry.get('ts')} has an invalid line {line!r}"
            )
        return line
    return None


def pending_upgrade(
    entries: list[dict[str, Any]], target_line: str
) -> dict[str, Any] | None:
    """Return the started upgrade to ``target_line`` that has not completed.

    Looks for the newest ``upgrade`` entry with ``result: started`` and
    ``details.to_line`` equal to ``target_line``, with no completion after it.
    Returns None when there is none.
    """
    for entry in reversed(entries):
        if is_completion(entry):
            return None
        if entry.get("op") != "upgrade" or entry.get("result") != RESULT_STARTED:
            continue
        details = entry.get("details")
        if isinstance(details, dict) and details.get("to_line") == target_line:
            return entry
    return None
