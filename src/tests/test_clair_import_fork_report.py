"""Exercise the isolated fork report without a checkout or a live fork PR."""

import base64
import hashlib
import json
import os
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.error import URLError
from zipfile import ZipFile

import pytest
import yaml

from enclave_ci import clair_import_fork_report as advisory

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
HELPER = Path(advisory.__file__)
SOURCE_URL = (
    f"https://raw.githubusercontent.com/rh-ecosystem-edge/enclave/{BASE}/"
    "src/enclave_ci/enclave_ci/clair_import_fork_report.py"
)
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


@pytest.mark.parametrize(
    ("scenario", "status"),
    [
        ("plugin", "required"),
        ("plugin-deleted", "required"),
        ("version", "required"),
        ("other-operator", "not-needed"),
        ("unrelated", "not-needed"),
        ("truncated", "undetermined"),
        ("unavailable", "undetermined"),
        ("malformed-version", "undetermined"),
        ("unreadable-blob", "undetermined"),
        ("wheel-mismatch", "undetermined"),
    ],
)
def test_fork_report(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
    status: str,
) -> None:
    """Run the helper entry point against inert public API fixtures."""
    advisory.tree.cache_clear()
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
        advisory.WHEEL_URL: b"wrong wheel" if scenario == "wheel-mismatch" else wheel,
    }

    def read(url: str, limit: int) -> bytes:
        """Return the bounded synthetic response for this request."""
        if scenario == "unavailable" and url == f"{API}/trees/{MERGE}":
            raise URLError("unpublished transport detail")
        result = responses[url]
        assert len(result) <= limit
        return result

    monkeypatch.setattr(advisory, "read", read)
    monkeypatch.setattr(advisory, "WHEEL_SHA256", hashlib.sha256(wheel).hexdigest())
    monkeypatch.setenv("BASE_SHA", BASE)
    monkeypatch.setenv("MERGE_SHA", MERGE)
    advisory.main()

    captured = capsys.readouterr()
    assert captured.out == f"{status}\n"
    assert captured.err == ""


@pytest.mark.parametrize(
    ("changed", "status"), [(True, "required"), (False, "not-needed")]
)
def test_fork_report_loads_parser_from_wheel_in_isolated_process(
    tmp_path: Path, changed: bool, status: str
) -> None:
    """Load the parser from a local wheel with an empty Python import cache for YAML."""
    wheel = BytesIO()
    with ZipFile(wheel, "w") as archive:
        # JSON is a YAML subset. This fixture verifies import provenance; the other
        # tests use the repository's PyYAML to exercise actual YAML parsing.
        archive.writestr("yaml/__init__.py", "from json import loads as safe_load\n")
    other_config = json.dumps({
        "operators": [
            {"name": "quay-operator", "version": "3.18.4" if changed else "3.18.3"},
            {"name": "multicluster-engine", "version": "2.17.6"},
        ]
    })
    responses = {
        f"{API}/trees/{BASE}": _tree(_entry("defaults", BASE_DEFAULTS)),
        f"{API}/trees/{MERGE}": _tree(_entry("defaults", MERGE_DEFAULTS)),
        f"{API}/trees/{BASE_DEFAULTS}": _tree(
            _entry("operators.yaml", BASE_OPERATORS, kind="blob")
        ),
        f"{API}/trees/{MERGE_DEFAULTS}": _tree(
            _entry("operators.yaml", MERGE_OPERATORS, kind="blob")
        ),
        f"{API}/blobs/{BASE_OPERATORS}": _blob(json.dumps(yaml.safe_load(BASE_CONFIG))),
        f"{API}/blobs/{MERGE_OPERATORS}": _blob(other_config),
        advisory.WHEEL_URL: wheel.getvalue(),
    }
    fixtures = tmp_path / "responses.json"
    fixtures.write_text(
        json.dumps({
            url: base64.b64encode(content).decode()
            for url, content in responses.items()
        })
    )
    driver = """\
import base64
import hashlib
import io
import json
import runpy
import sys
import urllib.request
import zipimport
from pathlib import Path

assert sys.flags.isolated and sys.flags.no_site and "yaml" not in sys.modules
responses = json.loads(Path(sys.argv[2]).read_text())

def forbid_network(event, _args):
    if event.startswith("socket."):
        raise AssertionError("isolated parser fixture must not use a network socket")

class FixtureOpener:
    def open(self, url, timeout):
        assert timeout == 8
        return io.BytesIO(base64.b64decode(responses[url]))

sys.addaudithook(forbid_network)
urllib.request.build_opener = lambda *handlers: FixtureOpener()
helper = runpy.run_path(sys.argv[1])["main"]
wheel_url = helper.__globals__["WHEEL_URL"]
helper.__globals__["WHEEL_SHA256"] = hashlib.sha256(base64.b64decode(responses[wheel_url])).hexdigest()
helper()
loader = sys.modules["yaml"].__loader__
assert isinstance(loader, zipimport.zipimporter) and Path(loader.archive).name == "pyyaml.whl"
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", driver, str(HELPER), str(fixtures)],
        env={"BASE_SHA": BASE, "MERGE_SHA": MERGE},
        capture_output=True,
        check=False,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{status}\n"
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("required", "requires a trusted verification run"),
        ("not-needed", "is not needed"),
        ("actual-helper", "is undetermined"),
        ("missing", "trusted base helper is unavailable"),
        ("redirect", "trusted base helper is unavailable"),
        ("download-timeout", "trusted base helper is unavailable"),
        ("invalid-base", "trusted base helper is unavailable"),
        ("helper-timeout", "trusted base helper is unavailable"),
        ("helper-failed", "trusted base helper is unavailable"),
        ("unexpected-output", "trusted base helper is unavailable"),
    ],
)
def test_workflow_launcher(
    tmp_path: Path,
    scenario: str,
    message: str,
) -> None:
    """Execute the actual Bash step with inert transport and isolated Python."""
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    curl = mock_bin / "curl"
    curl.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$@" >> "$FIXTURE_ROOT/curl-args"\n'
        'while [[ "$1" != --output ]]; do shift; done\n'
        'cp "$FIXTURE_ROOT/source.py" "$2"\n'
        'printf "%s" "$FIXTURE_HTTP_CODE"\n'
        'printf "inert diagnostic" >&2\n'
        'exit "$FIXTURE_CURL_EXIT"\n',
    )
    timeout = mock_bin / "timeout"
    timeout.write_text(
        "#!/bin/bash\n"
        'printf "%s\\n" "$@" >> "$FIXTURE_ROOT/timeout-args"\n'
        'if [[ "$FIXTURE_SCENARIO" == helper-timeout ]]; then exit 124; fi\n'
        'exec /usr/bin/timeout "$@"\n',
    )
    curl.chmod(0o755)
    timeout.chmod(0o755)
    source = tmp_path / "source.py"
    if scenario == "actual-helper":
        source.write_bytes(HELPER.read_bytes())
    else:
        output = {
            "required": "required",
            "not-needed": "not-needed",
            "helper-failed": "not-needed",
        }.get(scenario, "inert data")
        source.write_text(
            "import sys\n"
            "assert sys.flags.isolated and sys.flags.no_site\n"
            f"print({output!r})\n"
            "print('inert diagnostic', file=sys.stderr)\n"
            f"sys.exit({int(scenario == 'helper-failed')})\n"
        )

    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", _run_step()],
        env={
            **os.environ,
            "PATH": f"{mock_bin}:{Path(sys.executable).parent}:/usr/bin:/bin",
            "TMPDIR": str(tmp_path),
            "BASE_SHA": "not-an-object-id" if scenario == "invalid-base" else BASE,
            # This also proves the real helper validates both IDs before using HTTP.
            "MERGE_SHA": "invalid-merge" if scenario == "actual-helper" else MERGE,
            "GITHUB_STEP_SUMMARY": str(summary),
            "FIXTURE_ROOT": str(tmp_path),
            "FIXTURE_SCENARIO": scenario,
            "FIXTURE_HTTP_CODE": {"missing": "404", "redirect": "302"}.get(
                scenario, "200"
            ),
            "FIXTURE_CURL_EXIT": {"missing": "22", "download-timeout": "28"}.get(
                scenario, "0"
            ),
        },
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    assert message in summary.read_text()
    assert message in result.stdout
    if scenario != "not-needed":
        assert "This fork PR is not verified" in summary.read_text()
    assert "inert data" not in result.stdout + summary.read_text()
    assert result.stderr == ""
    assert not list(tmp_path.glob("tmp.*"))
    _assert_launcher_calls(tmp_path, scenario)


def _assert_launcher_calls(tmp_path: Path, scenario: str) -> None:
    """Check the source URL, transport limits and isolated invocation."""
    curl_args = tmp_path / "curl-args"
    timeout_args = tmp_path / "timeout-args"
    if scenario == "invalid-base":
        assert not curl_args.exists()
        assert not timeout_args.exists()
        return

    *curl_flags, destination, output_flag, output_format, separator, url = (
        curl_args.read_text().splitlines()
    )
    assert curl_flags == [
        "--disable",
        "--fail",
        "--silent",
        "--noproxy",
        "*",
        "--proto",
        "=https",
        "--max-redirs",
        "0",
        "--connect-timeout",
        "5",
        "--max-time",
        "15",
        "--max-filesize",
        "16384",
        "--output",
    ]
    assert (output_flag, output_format, separator, url) == (
        "--write-out",
        "%{http_code}",
        "--",
        SOURCE_URL,
    )
    if scenario in {"missing", "redirect", "download-timeout"}:
        assert not timeout_args.exists()
    else:
        *flags, helper_path = timeout_args.read_text().splitlines()
        assert flags == ["90s", "python3", "-I", "-S"]
        assert helper_path == destination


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
        ({"action": "edited", "changes": {}}, False),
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
    assert "github.event_name == 'workflow_dispatch'" in detector["if"]
