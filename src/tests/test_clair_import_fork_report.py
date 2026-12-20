"""Exercise the isolated fork report without a checkout or a live fork PR."""

import base64
import hashlib
import json
import os
import runpy
import subprocess
from pathlib import Path
from typing import Any
from urllib.error import URLError

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github/workflows/clair-import-fork-report.yml"
API = "https://api.github.com/repos/rh-ecosystem-edge/enclave/git"
BASE = "a" * 40
MERGE = "b" * 40
BASE_PLUGINS = "c" * 40
MERGE_PLUGINS = "d" * 40
PLUGIN = "e" * 40
BASE_DEFAULTS = "f" * 40
MERGE_DEFAULTS = "0" * 40
BASE_OPERATORS = "1" * 40
MERGE_OPERATORS = "2" * 40
BASE_CONFIG = """\
operators:
  - name: quay-operator
    version: 3.18.3
  - name: multicluster-engine
    version: 2.17.5
"""


def _workflow(path: Path) -> dict[str, Any]:
    """Load workflow YAML without coercing the on key into a boolean."""
    return yaml.load(path.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)


def _run_step() -> str:
    """Return the inline advisory step as executed by the runner."""
    return str(_workflow(WORKFLOW)["jobs"]["report"]["steps"][0]["run"])


def _entry(path: str, sha: str, *, kind: str = "tree") -> dict[str, str]:
    """Create a synthetic Git tree entry."""
    return {
        "path": path,
        "sha": sha,
        "type": kind,
        "mode": "040000" if kind == "tree" else "100644",
    }


def _tree(*entries: dict[str, str], truncated: bool = False) -> bytes:
    """Encode a synthetic Git trees API response."""
    return json.dumps({"tree": entries, "truncated": truncated}).encode()


def _blob(config: str) -> bytes:
    """Encode synthetic operator defaults as a Git blob response."""
    data = config.encode()
    return json.dumps({
        "encoding": "base64",
        "size": len(data),
        "content": base64.encodebytes(data).decode(),
    }).encode()


@pytest.fixture(scope="module")
def fork_report_source(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Extract one source file so coverage combines all cases for this step."""
    first, *source, last = _run_step().splitlines()
    assert first == "python3 -I -S - <<'PY'"
    assert last == "PY"
    script = tmp_path_factory.mktemp("clair-fork-report") / "report.py"
    script.write_text("\n".join(source) + "\n")
    return script


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("plugin", "requires a trusted verification run"),
        ("plugin-deleted", "requires a trusted verification run"),
        ("version", "requires a trusted verification run"),
        ("other-operator", "is not needed"),
        ("unrelated", "is not needed"),
        ("truncated", "is undetermined"),
        ("unavailable", "is undetermined"),
        ("malformed-version", "is undetermined"),
        ("unreadable-blob", "is undetermined"),
    ],
)
def test_fork_report(
    fork_report_source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    message: str,
) -> None:
    """Execute the workflow's Python consumer against inert public API fixtures."""
    report = runpy.run_path(str(fork_report_source))["report"]

    base_root = _tree(
        _entry("plugins", BASE_PLUGINS), _entry("defaults", BASE_DEFAULTS)
    )
    merge_root = _tree(
        _entry("plugins", MERGE_PLUGINS),
        _entry(
            "defaults", BASE_DEFAULTS if scenario == "unrelated" else MERGE_DEFAULTS
        ),
        truncated=scenario == "truncated",
    )
    merge_plugins = (
        _tree()
        if scenario == "plugin-deleted"
        else _tree(_entry("clair-import", "3" * 40 if scenario == "plugin" else PLUGIN))
    )
    new_config = {
        "version": BASE_CONFIG.replace("3.18.3", "3.18.4"),
        "other-operator": BASE_CONFIG.replace("2.17.5", "2.17.6"),
        "malformed-version": BASE_CONFIG.replace("3.18.3", "123"),
    }.get(scenario, BASE_CONFIG)
    wheel = b"test uses the repository's installed PyYAML"
    responses = {
        f"{API}/trees/{BASE}": base_root,
        f"{API}/trees/{MERGE}": merge_root,
        f"{API}/trees/{BASE_PLUGINS}": _tree(_entry("clair-import", PLUGIN)),
        f"{API}/trees/{MERGE_PLUGINS}": merge_plugins,
        f"{API}/trees/{BASE_DEFAULTS}": _tree(
            _entry("operators.yaml", BASE_OPERATORS, kind="blob")
        ),
        f"{API}/trees/{MERGE_DEFAULTS}": _tree(
            _entry("operators.yaml", MERGE_OPERATORS, kind="blob")
        ),
        f"{API}/blobs/{BASE_OPERATORS}": _blob(BASE_CONFIG),
        f"{API}/blobs/{MERGE_OPERATORS}": (
            b"not JSON" if scenario == "unreadable-blob" else _blob(new_config)
        ),
        report.__globals__["WHEEL_URL"]: wheel,
    }

    def read(url: str, limit: int) -> bytes:
        """Return the bounded synthetic response for this request."""
        if scenario == "unavailable" and url == f"{API}/trees/{MERGE}":
            raise URLError("unpublished transport detail")
        result = responses[url]
        assert len(result) <= limit
        return result

    monkeypatch.setitem(report.__globals__, "read", read)
    monkeypatch.setitem(
        report.__globals__, "WHEEL_SHA256", hashlib.sha256(wheel).hexdigest()
    )
    monkeypatch.setenv("BASE_SHA", BASE)
    monkeypatch.setenv("MERGE_SHA", MERGE)
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    report()

    captured = capsys.readouterr()
    assert message in summary.read_text()
    assert message in captured.out
    if message != "is not needed":
        assert "This fork PR is not verified" in summary.read_text()
    assert "unpublished transport detail" not in summary.read_text()
    assert "unpublished transport detail" not in captured.out + captured.err


def test_invalid_sha_is_reported_without_network_using_workflow_step(
    tmp_path: Path,
) -> None:
    """Run the exact Bash step while an invalid ID prevents any API call."""
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", _run_step()],
        env={
            **os.environ,
            "BASE_SHA": "not-an-object-id",
            "MERGE_SHA": MERGE,
            "GITHUB_STEP_SUMMARY": str(summary),
        },
        capture_output=True,
        check=True,
        text=True,
    )
    assert "Clair import requirement is undetermined" in summary.read_text()
    assert "not-an-object-id" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("event", "eligible"),
    [
        (
            {
                "action": "edited",
                "changes": {"base": {"ref": {"from": "stable"}, "sha": {"from": BASE}}},
            },
            True,
        ),
        (
            {
                "action": "edited",
                "changes": {
                    "base": {"ref": {"from": "stable"}, "sha": {"from": BASE}},
                    "title": {"from": "Old title"},
                },
            },
            True,
        ),
        ({"action": "edited", "changes": {"title": {"from": "Old title"}}}, False),
        ({"action": "edited", "changes": {"body": {"from": "Old body"}}}, False),
        ({"action": "opened"}, True),
        ({"action": "synchronize"}, True),
        ({"action": "reopened"}, True),
    ],
)
def test_fork_report_event_contract(event: dict[str, Any], eligible: bool) -> None:
    """Require the edited-event guard to use GitHub's previous base ref."""
    workflow = _workflow(WORKFLOW)
    assert set(workflow["on"]["pull_request"]["types"]) == {
        "opened",
        "synchronize",
        "reopened",
        "edited",
    }
    # Bind the fixture to the property path used in the job's edited-event guard.
    guard = workflow["jobs"]["report"]["if"].split(" && ")[-1]
    action_test, base_ref = guard.removeprefix("(").removesuffix(")").split(" || ")
    assert action_test == "github.event.action != 'edited'"
    assert base_ref == "github.event.changes.base.ref.from"
    previous_base: object = event
    for field in base_ref.removeprefix("github.event.").split("."):
        previous_base = (
            previous_base.get(field) if isinstance(previous_base, dict) else None
        )
    assert (event["action"] != "edited" or bool(previous_base)) is eligible


def test_fork_report_has_no_connection_to_deployment() -> None:
    """Require a standalone advisory job with no checkout, privileges, or outputs."""
    workflow = _workflow(WORKFLOW)
    assert set(workflow["on"]) == {"pull_request"}
    assert workflow["permissions"] == {}
    assert set(workflow["jobs"]) == {"report"}
    job = workflow["jobs"]["report"]
    assert set(job) == {"name", "if", "runs-on", "timeout-minutes", "steps"}
    assert job["runs-on"] == "ubuntu-24.04"
    assert "head.repo.full_name != github.repository" in job["if"]
    assert len(job["steps"]) == 1
    step = job["steps"][0]
    assert set(step) == {"name", "env", "shell", "run"}
    assert step["env"] == {
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "MERGE_SHA": "${{ github.sha }}",
    }
    assert "secrets." not in step["run"]
    assert "GITHUB_OUTPUT" not in step["run"]
    action = REPO / ".github/actions/check-e2e-needed/action.yml"
    steps = _workflow(action)["runs"]["steps"]
    detector = next(step for step in steps if step.get("id") == "clair_import")
    assert "head.repo.full_name == github.repository" in detector["if"]
    assert "merge_group" in detector["if"]
    assert "clair-import-dispatch" in detector["if"]
