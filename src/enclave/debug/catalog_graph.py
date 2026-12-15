"""Inspect the upgrade edges of a rendered OLM channel."""

import json
import re
from collections.abc import Sequence
from typing import Any


def find_channel(records: str, package: str, channel: str) -> dict[str, Any] | None:
    """Find a channel in a stream of file-based catalog JSON records."""
    decoder = json.JSONDecoder()
    next_record = re.compile(r"\S")
    offset = 0
    while match := next_record.search(records, offset):
        record, offset = decoder.raw_decode(records, match.start())
        if (
            isinstance(record, dict)
            and record.get("schema") == "olm.channel"
            and record.get("package") == package
            and record.get("name") == channel
        ):
            return record
    return None


def has_possible_upgrade_path(
    entries: Sequence[dict[str, Any]], installed: str, target: str
) -> bool:
    """Walk the target's predecessors, treating any skip range as a possible edge."""
    by_name = {entry["name"]: entry for entry in entries}
    pending = [target]
    seen: set[str] = set()
    while pending:
        name = pending.pop()
        if name == installed:
            return True
        if name in seen or name not in by_name:
            continue
        seen.add(name)
        entry = by_name[name]
        if entry.get("skip_range") or entry.get("skipRange"):
            return True
        if predecessor := entry.get("replaces"):
            pending.append(predecessor)
        pending.extend(entry.get("skips") or [])
    return False
