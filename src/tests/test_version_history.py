"""Tests for the enclave.version.history installation history file."""

import json
import os
import threading
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from enclave.version import history
from enclave.version.errors import HistoryError
from enclave.version.history import (
    ENTRY_FORMAT_VERSION,
    HistoryEntry,
    append_entry,
    history_path,
    last_success,
    read_entries,
)


def _entry(op: str = "upgrade", **overrides: object) -> HistoryEntry:
    """Build a history entry with test defaults."""
    values: dict[str, object] = {
        "op": op,
        "line": "4.21",
        "identity": "0.1.4",
        "cluster_version": "4.21.32",
        "user": "cloud-user",
        "log": "/logs/run",
        "ts": "2026-12-21T16:00:00Z",
    }
    values.update(overrides)
    return HistoryEntry(**values)  # type: ignore[arg-type]


def test_history_path(tmp_path: Path) -> None:
    """Place the history under <workingDir>/history/enclave.jsonl."""
    assert history_path(tmp_path) == tmp_path / "history" / "enclave.jsonl"


def test_entry_json_fields() -> None:
    """Serialize every field, including the format version and details."""
    data = json.loads(_entry(details={"plugin": "lvms"}).to_json())
    assert data == {
        "v": ENTRY_FORMAT_VERSION,
        "ts": "2026-12-21T16:00:00Z",
        "op": "upgrade",
        "result": "success",
        "line": "4.21",
        "identity": "0.1.4",
        "cluster_version": "4.21.32",
        "user": "cloud-user",
        "log": "/logs/run",
        "details": {"plugin": "lvms"},
        "plugins": {},
    }


def test_entry_json_is_single_line() -> None:
    """Keep each entry on one line, even with newlines in values."""
    assert "\n" not in _entry(details={"note": "a\nb"}).to_json()


def test_append_creates_file_and_directory(tmp_path: Path) -> None:
    """Create the parent directory and file on the first append."""
    path = history_path(tmp_path)
    previous_umask = os.umask(0o022)
    try:
        append_entry(path, _entry())
    finally:
        os.umask(previous_umask)
    assert path.is_file()
    assert (path.stat().st_mode & 0o777) == history.HISTORY_FILE_MODE
    assert len(path.read_text(encoding="utf-8").splitlines()) == 1


def test_append_keeps_order(tmp_path: Path) -> None:
    """Append entries in order without rewriting earlier ones."""
    path = history_path(tmp_path)
    append_entry(path, _entry("bootstrap"))
    append_entry(path, _entry("deploy-plugin"))
    assert [entry["op"] for entry in read_entries(path)] == [
        "bootstrap",
        "deploy-plugin",
    ]


def test_concurrent_appends_do_not_interleave(tmp_path: Path) -> None:
    """Concurrent appends each produce one complete, parseable line."""
    path = history_path(tmp_path)
    big = {"blob": "x" * 20000}
    threads = [
        threading.Thread(target=append_entry, args=(path, _entry(details=big)))
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 8
    assert all(json.loads(line)["details"] == big for line in lines)


def test_append_unwritable_raises(tmp_path: Path) -> None:
    """Raise HistoryError when the history location cannot be written."""
    blocker = tmp_path / "history"
    blocker.write_text("not a directory", encoding="utf-8")
    with pytest.raises(HistoryError, match="Cannot write"):
        append_entry(history_path(tmp_path), _entry())


def test_read_missing_file(tmp_path: Path) -> None:
    """A missing history reads as empty."""
    assert read_entries(history_path(tmp_path)) == []
    assert last_success(history_path(tmp_path)) is None


def test_read_skips_blank_and_invalid_lines(tmp_path: Path) -> None:
    """Skip blank lines, invalid JSON and non-object lines."""
    path = tmp_path / "history.jsonl"
    path.write_text(
        '{"op": "bootstrap"}\n\nnot json\n[1, 2]\n{"op": "sync"}\n', encoding="utf-8"
    )
    assert [entry["op"] for entry in read_entries(path)] == ["bootstrap", "sync"]


def test_read_unreadable_raises(tmp_path: Path) -> None:
    """Raise HistoryError when the history exists but cannot be read."""
    path = tmp_path / "history.jsonl"
    path.mkdir()
    with pytest.raises(HistoryError, match="Cannot read"):
        read_entries(path)


def test_last_success_ignores_other_results(tmp_path: Path) -> None:
    """Return the newest entry whose result is success."""
    path = history_path(tmp_path)
    append_entry(path, _entry("bootstrap"))
    append_entry(path, _entry("sync"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"op": "upgrade", "result": "failure"}\n')
    last = last_success(path)
    assert last is not None
    assert last["op"] == "sync"


def test_current_user_fallback(mocker: MockerFixture) -> None:
    """Return unknown when the user name cannot be determined."""
    mocker.patch.object(history.getpass, "getuser", side_effect=OSError)
    assert history.current_user() == history.UNKNOWN_USER


def test_current_user() -> None:
    """Return a non-empty user name in a normal environment."""
    assert history.current_user()


def test_utc_timestamp_format() -> None:
    """Format timestamps as ISO 8601 UTC with a Z suffix."""
    ts = history.utc_timestamp()
    assert len(ts) == 20
    assert ts.endswith("Z")
    assert ts[10] == "T"


def test_append_after_truncated_line(tmp_path: Path) -> None:
    """A truncated trailing line stays isolated and the new entry stays valid."""
    path = history_path(tmp_path)
    append_entry(path, _entry("bootstrap"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write('{"op": "sy')
    append_entry(path, _entry("deploy-plugin"))
    assert [entry["op"] for entry in read_entries(path)] == [
        "bootstrap",
        "deploy-plugin",
    ]


def test_read_skips_undecodable_bytes(tmp_path: Path) -> None:
    """Lines with invalid UTF-8 are skipped instead of failing the read."""
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'{"op": "bootstrap"}\n\xff\xfe garbage\n{"op": "sync"}\n')
    assert [entry["op"] for entry in read_entries(path)] == ["bootstrap", "sync"]


def test_read_skips_undecodable_bytes_inside_strings(tmp_path: Path) -> None:
    """An invalid byte inside a JSON string drops the line, not just the byte."""
    path = tmp_path / "history.jsonl"
    path.write_bytes(b'{"op": "bootstrap"}\n{"op": "sy\xffnc"}\n{"op": "upgrade"}\n')
    assert [entry["op"] for entry in read_entries(path)] == ["bootstrap", "upgrade"]


def test_append_syncs_new_directories(tmp_path: Path, mocker: MockerFixture) -> None:
    """Creating the file and its directories syncs each parent directory."""
    spy = mocker.spy(history, "_fsync_dir")
    path = tmp_path / "a" / "b" / "history.jsonl"
    append_entry(path, _entry("bootstrap"))
    assert [call.args[0] for call in spy.call_args_list] == [
        tmp_path / "a" / "b",
        tmp_path / "a",
        tmp_path,
    ]
    spy.reset_mock()
    append_entry(path, _entry("sync"))
    spy.assert_not_called()


def test_read_strict_accepts_valid_entries(tmp_path: Path) -> None:
    """Strict reads return valid entries and skip blank lines."""
    path = history_path(tmp_path)
    append_entry(path, _entry("bootstrap"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
    append_entry(path, _entry("sync"))
    entries = read_entries(path, strict=True)
    assert [entry["op"] for entry in entries] == ["bootstrap", "sync"]


SUCCESS_SYNC = '{"v": 1, "op": "sync", "result": "success", "line": "4.21"'
UPGRADE_PREFIX = (
    '{"v": 1, "op": "upgrade", "result": "success", "line": "4.21", "details": {'
)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("not json\n", "Invalid installation history line"),
        ('{"v": 2, "op": "sync"}\n', "Unsupported installation history entry"),
        ('{"op": "sync"}\n', "Unsupported installation history entry"),
        ('{"v": true, "op": "sync"}\n', "Unsupported installation history entry"),
        ('{"v": 1}\n', "Malformed .*:1: 'op' must be a string"),
        ('{"v": 1, "op": "sync"}\n', "'result' must be a string"),
        (
            f'{SUCCESS_SYNC}, "details": []}}\n',
            "'details' must be an object",
        ),
        (
            f'{SUCCESS_SYNC}, "cluster_version": 4.21}}\n',
            "'cluster_version' must be an OpenShift version or null",
        ),
        (
            f'{SUCCESS_SYNC}, "cluster_version": "latest"}}\n',
            "'cluster_version' must be an OpenShift version or null",
        ),
        (
            UPGRADE_PREFIX + '"mgmt_cluster": true, "operators": "true"}}\n',
            "'details.operators' of an upgrade must be true or false",
        ),
        (
            UPGRADE_PREFIX + '"operators": true}}\n',
            "'details.mgmt_cluster' of an upgrade must be true or false",
        ),
        ('{"v": 1, "op": "sync", "result": "success"}\n', "'line' must be"),
        (
            '{"v": 1, "op": "sync", "result": "success", "line": "4.21.1"}\n',
            "'line' must be",
        ),
    ],
)
def test_read_strict_rejects_bad_lines(
    tmp_path: Path, content: str, message: str
) -> None:
    """Strict reads raise on invalid lines and unsupported entry formats."""
    path = tmp_path / "history.jsonl"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(HistoryError, match=message):
        read_entries(path, strict=True)


def test_read_strict_accepts_unknown_operations(tmp_path: Path) -> None:
    """Strict reads keep unknown operations and non-success entries without a line."""
    path = tmp_path / "history.jsonl"
    path.write_text(
        '{"v": 1, "op": "future-op", "result": "success", "line": "4.22"}\n'
        '{"v": 1, "op": "upgrade", "result": "failure"}\n',
        encoding="utf-8",
    )
    assert [entry["op"] for entry in read_entries(path, strict=True)] == [
        "future-op",
        "upgrade",
    ]
