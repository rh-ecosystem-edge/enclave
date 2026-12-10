#!/bin/bash
# Resolve the newest OSAC chart version for a release line.
# Lifecycle order within a line: nightly -> rc -> release.
#
# Usage: resolve_osac_chart_version.sh <major.minor> [tags.json]
# Example: resolve_osac_chart_version.sh 0.4

set -euo pipefail

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "Usage: $0 <major.minor> [tags.json]" >&2
    exit 2
fi

LINE="$1"
TAGS_FILE="${2:-}"

if [[ ! "$LINE" =~ ^[0-9]+\.[0-9]+$ ]]; then
    echo "Invalid OSAC chart release line: '$LINE' (expected major.minor, e.g. 0.4)" >&2
    exit 2
fi

if [ -n "$TAGS_FILE" ]; then
    TAGS_JSON="$(cat "$TAGS_FILE")"
else
    if [ -n "${OSAC_CHART_TAGS_JSON:-}" ]; then
        TAGS_JSON="$OSAC_CHART_TAGS_JSON"
    else
        if ! command -v skopeo >/dev/null 2>&1; then
            echo "Required tool not found on PATH: skopeo" >&2
            exit 2
        fi
        TAGS_JSON="$(skopeo list-tags --no-creds docker://ghcr.io/osac-project/charts/osac)"
    fi
fi

TAGS_JSON="$TAGS_JSON" python3 - "$LINE" <<'PY'
import json
import os
import re
import sys

line = sys.argv[1]
try:
    data = json.loads(os.environ["TAGS_JSON"])
except json.JSONDecodeError as exc:
    sys.exit(f"skopeo returned invalid JSON for OSAC chart tags: {exc}")

tags = data.get("Tags", [])
if not isinstance(tags, list):
    sys.exit("skopeo returned invalid JSON for OSAC chart tags: 'Tags' is not a list")

pattern = re.compile(
    rf"^{re.escape(line)}\.(?P<patch>[0-9]+)"
    rf"(?:-(?P<stage>nightly|rc)\.(?P<stage_version>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

def prerelease_key(value: str) -> list[tuple[int, int, str]]:
    if not value:
        return []
    key: list[tuple[int, int, str]] = []
    for part in value.split("."):
        if part.isdigit():
            key.append((0, int(part), ""))
        else:
            key.append((1, 0, part))
    return key

stage_rank = {"nightly": 0, "rc": 1, None: 2}
best: tuple[tuple[int, int, list[tuple[int, int, str]]], str] | None = None
for tag in tags:
    if not isinstance(tag, str):
        continue
    match = pattern.match(tag)
    if not match:
        continue
    patch = int(match.group("patch"))
    stage = match.group("stage")
    stage_version = match.group("stage_version") or ""
    key = (patch, stage_rank[stage], prerelease_key(stage_version))
    if best is None or key > best[0]:
        best = (key, tag)

if best is None:
    sys.exit(f"No OSAC chart tags found for release line {line!r}")

print(best[1])
PY
