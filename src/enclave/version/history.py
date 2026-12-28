"""Installation history: an append-only record of Enclave operations.

The history lives at ``<workingDir>/history/enclave.jsonl``. It is a JSON Lines
file: one JSON object per line, one line per completed Enclave modification
operation (bootstrap, sync, upgrade, plugin mirror/deploy, ...). An entry
looks like this (wrapped here for readability)::

    {"v": 1, "ts": "2026-12-21T16:00:00Z", "op": "deploy-plugin",
     "result": "success", "line": "4.21", "identity": "0.1.4",
     "cluster_version": "4.21.32", "user": "cloud-user",
     "log": "/home/cloud-user/logs/20261221_160000",
     "details": {"plugin": "openshift-ai", "type": "addon"},
     "plugins": {"openshift-ai": {"type": "addon", "target": "managed",
                 "declared": {"operators": {"rhods-operator": "3.5.6"}}}}}

``v`` is the entry format version. ``details`` holds operation-specific data.
``plugins`` holds the plugin versions the operation mirrored or declared (see
:mod:`enclave.version.plugins`).
``cluster_version`` and ``log`` are null when unknown. Readers must ignore
fields they don't know, and entries whose ``result`` is not ``success``, so
the format can grow without breaking older readers.

The history is a log of what happened, not an inventory of the current state.

Appends hold an exclusive ``flock`` on the file so concurrent operations
cannot interleave lines, and are flushed with ``fsync`` before returning.
Reads hold a shared lock and skip lines that are not valid JSON objects. In
strict mode they reject those lines, entries with an unsupported ``v``, and
entries whose ``op``, ``result``, ``line``, ``cluster_version`` or
``details`` are malformed: ``cluster_version`` must be an OpenShift version or
null, and successful entries need a release line and, for upgrades, boolean
``details.mgmt_cluster`` and ``details.operators``.
"""

import fcntl
import getpass
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from enclave.version.errors import HistoryError
from enclave.version.line import LINE_PATTERN, OPENSHIFT_VERSION_PATTERN

logger = logging.getLogger(__name__)

HISTORY_RELATIVE_PATH = Path("history") / "enclave.jsonl"
ENTRY_FORMAT_VERSION = 1
RESULT_SUCCESS = "success"
OPERATIONS = (
    "bootstrap",
    "sync",
    "upgrade",
    "deploy-cluster",
    "mirror-plugin",
    "deploy-plugin",
)
UPGRADE_PHASE_DETAILS = ("mgmt_cluster", "operators")
UNKNOWN_USER = "unknown"
HISTORY_DIR_MODE = 0o755
HISTORY_FILE_MODE = 0o644


def history_path(working_dir: Path) -> Path:
    """Return the installation history file path for ``working_dir``."""
    return working_dir / HISTORY_RELATIVE_PATH


def utc_timestamp() -> str:
    """Return the current UTC time as an ISO 8601 string with a Z suffix."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def current_user() -> str:
    """Return the name of the user running the operation, or ``unknown``."""
    try:
        return getpass.getuser()
    except (OSError, KeyError):
        return UNKNOWN_USER


@dataclass(frozen=True)
class HistoryEntry:
    """One completed operation in the installation history."""

    op: str
    line: str
    identity: str
    cluster_version: str | None
    user: str
    log: str | None
    ts: str
    details: dict[str, Any] = field(default_factory=dict)
    plugins: dict[str, Any] = field(default_factory=dict)
    result: str = RESULT_SUCCESS

    def to_json(self) -> str:
        """Serialize the entry as a single JSON line (without the newline)."""
        return json.dumps({
            "v": ENTRY_FORMAT_VERSION,
            "ts": self.ts,
            "op": self.op,
            "result": self.result,
            "line": self.line,
            "identity": self.identity,
            "cluster_version": self.cluster_version,
            "user": self.user,
            "log": self.log,
            "details": self.details,
            "plugins": self.plugins,
        })


def _write_locked(path: Path, data: str) -> None:
    """Append ``data`` to ``path`` under an exclusive lock and fsync it.

    If the file ends without a newline (a previous write was cut short), a
    newline is written first so the fragment stays on its own invalid line
    instead of corrupting the new entry.
    """
    fd = os.open(path, os.O_RDWR | os.O_APPEND | os.O_CREAT, HISTORY_FILE_MODE)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            size = os.fstat(fh.fileno()).st_size
            if size and os.pread(fh.fileno(), 1, size - 1) != b"\n":
                data = f"\n{data}"
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _fsync_dir(path: Path) -> None:
    """Flush the entries of directory ``path`` to disk."""
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _append(path: Path, data: str) -> None:
    """Append ``data`` to ``path``, creating the file and directories if needed.

    When the file or its directories are created, their parent directories are
    synced too, so the new entries survive a crash.
    """
    new_dirs = [d for d in (path.parent, *path.parent.parents) if not d.exists()]
    path.parent.mkdir(mode=HISTORY_DIR_MODE, parents=True, exist_ok=True)
    new_file = not path.exists()
    _write_locked(path, data)
    if new_file:
        _fsync_dir(path.parent)
    for directory in new_dirs:
        _fsync_dir(directory.parent)


def append_entry(path: Path, entry: HistoryEntry) -> None:
    """Append ``entry`` to the history file at ``path``, creating it if needed.

    Raises HistoryError when the file cannot be written.
    """
    try:
        _append(path, f"{entry.to_json()}\n")
    except OSError as exc:
        raise HistoryError(f"Cannot write installation history {path}: {exc}") from exc


def _read_locked(path: Path) -> list[bytes]:
    """Return the raw lines of ``path``, read under a shared lock."""
    with path.open("rb") as fh:
        fcntl.flock(fh, fcntl.LOCK_SH)
        try:
            return fh.readlines()
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def _parse_line(raw: bytes) -> dict[str, Any] | None:
    """Return the JSON object on ``raw``, or None if it is not valid UTF-8 JSON.

    Lines are decoded strictly: replacing undecodable bytes could leave a line
    that still parses with altered values.
    """
    try:
        entry = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return entry if isinstance(entry, dict) else None


def read_entries(path: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Return every valid entry in the history file, oldest first.

    A missing file yields an empty list. Blank lines are skipped; lines that
    are not JSON objects are skipped with a warning. Raises HistoryError when
    the file exists but cannot be read. With ``strict``, also raises
    HistoryError for a line that is not a JSON object or an entry whose ``v``
    is not the supported entry format version.
    """
    try:
        lines = _read_locked(path)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise HistoryError(f"Cannot read installation history {path}: {exc}") from exc

    entries: list[dict[str, Any]] = []
    for number, raw in enumerate(lines, start=1):
        if not raw.strip():
            continue
        entry = _parse_line(raw)
        if strict:
            _check_strict(path, number, entry)
        if entry is None:
            logger.warning(
                "Skipping invalid installation history line %s:%d", path, number
            )
            continue
        entries.append(entry)
    return entries


def _check_strict(path: Path, number: int, entry: dict[str, Any] | None) -> None:
    """Raise HistoryError unless ``entry`` is an object in the supported format."""
    if entry is None:
        raise HistoryError(f"Invalid installation history line {path}:{number}")
    version = entry.get("v")
    if type(version) is not int or version != ENTRY_FORMAT_VERSION:
        raise HistoryError(
            f"Unsupported installation history entry format v={version!r} at "
            f"{path}:{number}; this Enclave release reads "
            f"v={ENTRY_FORMAT_VERSION}"
        )
    problem = _field_problem(entry)
    if problem is not None:
        raise HistoryError(
            f"Malformed installation history entry at {path}:{number}: {problem}"
        )


def _field_problem(entry: dict[str, Any]) -> str | None:
    """Return what is wrong with the fields of ``entry``, or None if nothing."""
    for name in ("op", "result"):
        if not isinstance(entry.get(name), str):
            return f"{name!r} must be a string"
    if "details" in entry and not isinstance(entry["details"], dict):
        return "'details' must be an object"
    cluster_version = entry.get("cluster_version")
    if cluster_version is not None and (
        not isinstance(cluster_version, str)
        or OPENSHIFT_VERSION_PATTERN.fullmatch(cluster_version) is None
    ):
        return (
            "'cluster_version' must be an OpenShift version or null, "
            f"not {cluster_version!r}"
        )
    if entry["result"] != RESULT_SUCCESS:
        return None
    return _success_field_problem(entry)


def _success_field_problem(entry: dict[str, Any]) -> str | None:
    """Return what is wrong with the fields only successful entries need."""
    line = entry.get("line")
    if not isinstance(line, str) or LINE_PATTERN.fullmatch(line) is None:
        return f"'line' must be a release line such as \"4.21\", not {line!r}"
    if entry["op"] != "upgrade":
        return None
    details = entry.get("details", {})
    for phase in UPGRADE_PHASE_DETAILS:
        if not isinstance(details.get(phase), bool):
            return f"'details.{phase}' of an upgrade must be true or false"
    return None


def last_success_in(entries: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the newest successful entry in ``entries`` (oldest first), or None."""
    for entry in reversed(entries):
        if entry.get("result") == RESULT_SUCCESS:
            return entry
    return None


def last_success(path: Path) -> dict[str, Any] | None:
    """Return the newest successful entry in the history file, or None."""
    return last_success_in(read_entries(path))
