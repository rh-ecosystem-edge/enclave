"""Exercise the Clair import decision, command evidence and E2E gate."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
ACTION = Path(".github/actions/check-e2e-needed")
DETECT = REPO / ACTION / "detect-clair-import.sh"
COMPARE = Path("src/enclave_ci/enclave_ci/compare_quay_version.py")
VERIFY = REPO / "ci/deployment/check_clair_import.sh"
WORKFLOW = REPO / ".github/workflows/e2e-deployment.yml"

OPERATOR_DEFAULTS = """\
operators:
  - name: quay-operator
    version: 3.18.3
    channel: stable-3.18
  - name: multicluster-engine
    version: 2.17.5
"""


def _git(cwd: Path, *args: str) -> str:
    """Run Git inside the inert decision checkout."""
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


@pytest.fixture
def decision_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a repository and substitute the CI image with local Python."""
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.name", "Enclave CI test")
    _git(tmp_path, "config", "user.email", "ci@example.invalid")
    _git(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / "defaults").mkdir()
    (tmp_path / "defaults/operators.yaml").write_text(OPERATOR_DEFAULTS)
    (tmp_path / COMPARE).parent.mkdir(parents=True)
    shutil.copyfile(REPO / COMPARE, tmp_path / COMPARE)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "Base")
    monkeypatch.setenv("CLAIR_IMPORT_BASE_SHA", _git(tmp_path, "rev-parse", "HEAD"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))

    # Use the real Python parser without pulling the CI image in the unit test.
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    podman = mock_bin / "podman"
    podman.write_text('#!/bin/bash\nexec "$TEST_PYTHON" "${@: -2}" "${@: -1}"\n')
    podman.chmod(0o755)
    monkeypatch.setenv("TEST_PYTHON", sys.executable)
    monkeypatch.setenv("PATH", f"{mock_bin}:/usr/bin:/bin")
    return tmp_path


@pytest.mark.parametrize(
    ("path", "content", "required"),
    [
        ("plugins/clair-import/tasks/deploy.yaml", "# Changed plugin\n", "true"),
        (
            "defaults/operators.yaml",
            OPERATOR_DEFAULTS.replace("3.18.3", "3.18.4"),
            "true",
        ),
        (
            "defaults/operators.yaml",
            OPERATOR_DEFAULTS.replace("2.17.5", "2.17.6"),
            "false",
        ),
        (
            "defaults/operators.yaml",
            OPERATOR_DEFAULTS.replace("3.18.3", "'3.18.3'"),
            "false",
        ),
        ("plugins/other/plugin.yaml", "# Unrelated plugin\n", "false"),
        ("README.md", "# Enclave\n", "false"),
    ],
)
def test_detect_clair_import(
    decision_checkout: Path, path: str, content: str, required: str
) -> None:
    """Compare a real Git tree with its base for plugin and defaults changes."""
    changed = decision_checkout / path
    changed.parent.mkdir(parents=True, exist_ok=True)
    changed.write_text(content)
    _git(decision_checkout, "add", "--", path)
    _git(decision_checkout, "commit", "-m", "Test change")

    subprocess.run(["bash", str(DETECT)], cwd=decision_checkout, check=True)
    assert (decision_checkout / "outputs").read_text() == f"required={required}\n"


@pytest.mark.parametrize("queued_quay_change", [False, True])
def test_merge_group_compares_across_the_entire_batch(
    decision_checkout: Path,
    monkeypatch: pytest.MonkeyPatch,
    queued_quay_change: bool,
) -> None:
    """Ignore changes already in the queue base and evaluate every queued commit."""
    defaults = decision_checkout / "defaults/operators.yaml"
    current = OPERATOR_DEFAULTS.replace("3.18.3", "3.18.4")
    defaults.write_text(current)
    _git(decision_checkout, "commit", "-am", "Update base Quay version")
    base = _git(decision_checkout, "rev-parse", "HEAD")
    monkeypatch.setenv("CLAIR_IMPORT_BASE_SHA", base)

    if queued_quay_change:
        current = current.replace("3.18.4", "3.18.5")
    defaults.write_text(current.replace("2.17.5", "2.17.6"))
    _git(decision_checkout, "commit", "-am", "Queue first change")
    readme = decision_checkout / "README.md"
    readme.write_text("# Enclave\n")
    _git(decision_checkout, "add", "--", "README.md")
    _git(decision_checkout, "commit", "-m", "Queue second change")

    subprocess.run(["bash", str(DETECT)], cwd=decision_checkout, check=True)
    required = "true" if queued_quay_change else "false"
    assert (decision_checkout / "outputs").read_text() == f"required={required}\n"


def test_explicit_dispatch_can_exercise_workflow(
    decision_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Allow a manual test run with no changed production files."""
    monkeypatch.delenv("CLAIR_IMPORT_BASE_SHA")
    monkeypatch.setenv("CLAIR_IMPORT_DISPATCH", "true")
    subprocess.run(["bash", str(DETECT)], cwd=decision_checkout, check=True)
    assert (decision_checkout / "outputs").read_text() == "required=true\n"


@pytest.mark.parametrize(
    ("required", "outcome", "needed", "job_result", "expected"),
    [
        ("true", "success", "true", "success", 0),
        ("true", "skipped", "true", "success", 1),
        ("true", "failure", "true", "success", 1),
        ("true", "", "true", "skipped", 1),
        ("true", "success", "true", "failure", 1),
        ("false", "skipped", "true", "success", 0),
        ("false", "skipped", "false", "skipped", 0),
    ],
)
def test_disconnected_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    required: str,
    outcome: str,
    needed: str,
    job_result: str,
    expected: int,
) -> None:
    """Read the gate from the workflow so the test covers its actual decisions."""
    workflow = yaml.safe_load(WORKFLOW.read_text())
    shell = workflow["jobs"]["e2e-gate"]["steps"][0]["run"]
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("NEEDED_RESULT", "success")
    monkeypatch.setenv("SHOULD_RUN", needed)
    monkeypatch.setenv("E2E_RESULT", job_result)
    monkeypatch.setenv("MODE", "disconnected")
    monkeypatch.setenv("CLAIR_IMPORT_REQUIRED", required)
    monkeypatch.setenv("CLAIR_IMPORT_OUTCOME", outcome)
    assert subprocess.run(["bash", "-c", shell], check=False).returncode == expected


@pytest.mark.parametrize(
    ("command_rc", "playbook_rc", "message", "count", "enrichment", "expected"),
    [
        (0, 0, "update imported", 1, 0, 0),
        (0, 0, "update imported", 0, 1, 0),
        (0, 0, "update imported", "1", "0", 1),
        (0, 0, "update imported", 0.5, 0, 1),
        (0, 0, "update imported", 0, 0, 1),
        (0, 0, "fingerprint match, skipping", 0, 0, 1),
        (None, 0, "update imported", 1, 0, 1),
        (2, 2, "update imported", 1, 0, 1),
        (0, 2, "update imported", 1, 0, 1),
    ],
)
def test_verify_clair_import_uses_the_command_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command_rc: int | None,
    playbook_rc: int,
    message: str,
    count: float | str,
    enrichment: int | str,
    expected: int,
) -> None:
    """Verify proof of import and keep raw callback contents private."""
    mock_bin = tmp_path / "bin"
    mock_bin.mkdir()
    oc = mock_bin / "oc"
    oc.write_text("#!/bin/bash\nexit 0\n")
    oc.chmod(0o755)

    # curl's text and the structured slog record appear on the same stderr.
    hosts = {}
    if command_rc is not None:
        hosts["localhost"] = {
            "cmd": "/usr/bin/clairctl --config /clair/config.yaml import-updaters archive",
            "rc": command_rc,
            "stderr_lines": [
                "download progress",
                json.dumps({
                    "msg": message,
                    "vuln_count": count,
                    "enrichment_count": enrichment,
                }),
                "unpublished test detail",
            ],
        }
    callback = {
        "plays": [
            {
                "tasks": [
                    {
                        "task": {
                            "path": "/checkout/plugins/clair-import/tasks/deploy.yaml:34"
                        },
                        "hosts": {
                            "localhost": {
                                "cmd": [
                                    "clairctl",
                                    "export-updaters",
                                    "fixture.json.gz",
                                ],
                                "rc": 0,
                            }
                        },
                    },
                    {
                        "task": {
                            "path": "/checkout/plugins/clair-import/tasks/deploy.yaml:51"
                        },
                        "hosts": hosts,
                    },
                ]
            }
        ]
    }
    (tmp_path / "callback.json").write_text(json.dumps(callback))
    ansible = mock_bin / "ansible-playbook"
    ansible.write_text(
        "#!/bin/bash\n"
        '[[ "$*" == "playbooks/deploy-plugin.yaml -e @vars.yaml -e plugin_name=clair-import" ]] || exit 99\n'
        f"cat callback.json\nexit {playbook_rc}\n"
    )
    ansible.chmod(0o755)
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    result = subprocess.run(
        ["bash", str(VERIFY), str(tmp_path), "vars.yaml"],
        cwd=tmp_path,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == expected
    assert "unpublished test detail" not in result.stdout + result.stderr
    assert not list(tmp_path.glob("tmp.*"))
