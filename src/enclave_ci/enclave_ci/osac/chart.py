"""Resolve the newest OSAC Helm chart version for a release line."""

import json
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

REGISTRY = "docker://ghcr.io/osac-project/charts/osac"
SKOPEO_TIMEOUT_SECONDS = 120
LINE_PATTERN = re.compile(r"[0-9]+\.[0-9]+")
TAG_PATTERN = (
    r"{line}\.(?P<patch>[0-9]+)"
    r"(?:-(?P<stage>nightly|rc)\.(?P<stage_version>[0-9A-Za-z-]+"
    r"(?:\.[0-9A-Za-z-]+)*))?"
)

_STAGE_RANK = {"nightly": 0, "rc": 1, None: 2}


class ChartResolutionError(Exception):
    """Raised when the OSAC chart version cannot be resolved."""


def _prerelease_key(value: str) -> list[tuple[int, int, str]]:
    """Build a sort key that ranks numeric identifiers before alphanumeric ones."""
    if not value:
        return []
    key: list[tuple[int, int, str]] = []
    for part in value.split("."):
        if part.isdigit():
            key.append((0, int(part), ""))
        else:
            key.append((1, 0, part))
    return key


def select_chart_version(tags: Sequence[str], line: str) -> str:
    """Return the newest chart tag in ``line`` by nightly -> rc -> release order."""
    if LINE_PATTERN.fullmatch(line) is None:
        msg = f"Invalid OSAC chart release line: {line!r} (expected major.minor)"
        raise ValueError(msg)

    pattern = re.compile(TAG_PATTERN.format(line=re.escape(line)))
    best: tuple[tuple[int, int, list[tuple[int, int, str]]], str] | None = None
    for tag in tags:
        match = pattern.fullmatch(tag)
        if match is None:
            continue
        patch = int(match.group("patch"))
        stage = match.group("stage")
        stage_version = match.group("stage_version") or ""
        key = (patch, _STAGE_RANK[stage], _prerelease_key(stage_version))
        if best is None or key > best[0]:
            best = (key, tag)

    if best is None:
        raise ChartResolutionError(
            f"No OSAC chart tags found for release line {line!r}"
        )
    return best[1]


def list_tags() -> list[str]:
    """List the OSAC chart tags from the OCI registry."""
    try:
        result = subprocess.run(
            ["skopeo", "list-tags", "--no-creds", REGISTRY],
            check=True,
            capture_output=True,
            text=True,
            timeout=SKOPEO_TIMEOUT_SECONDS,
        )
    except FileNotFoundError as exc:
        msg = "Required tool not found on PATH: skopeo"
        raise ChartResolutionError(msg) from exc
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr.strip() or exc.stdout.strip() or str(exc)
        msg = f"skopeo list-tags failed: {detail}"
        raise ChartResolutionError(msg) from exc
    except subprocess.TimeoutExpired as exc:
        msg = f"skopeo list-tags timed out after {SKOPEO_TIMEOUT_SECONDS}s"
        raise ChartResolutionError(msg) from exc

    return parse_tags(result.stdout)


def parse_tags(payload: str) -> list[str]:
    """Parse ``skopeo list-tags`` JSON output."""
    try:
        data = json.loads(payload)
    except json.JSONDecodeError as exc:
        msg = f"skopeo returned invalid JSON for OSAC chart tags: {exc}"
        raise ChartResolutionError(msg) from exc

    tags = data.get("Tags") if isinstance(data, dict) else None
    if not isinstance(tags, list):
        msg = "skopeo returned invalid JSON for OSAC chart tags: 'Tags' is not a list"
        raise ChartResolutionError(msg)
    return [tag for tag in tags if isinstance(tag, str)]


def load_tags_file(path: Path) -> list[str]:
    """Load ``skopeo list-tags`` JSON output from a file."""
    try:
        return parse_tags(path.read_text(encoding="utf-8"))
    except OSError as exc:
        msg = f"Could not read OSAC chart tags from {path}: {exc}"
        raise ChartResolutionError(msg) from exc
