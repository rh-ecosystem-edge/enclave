"""Test the OSAC workflow comparison against committed operator defaults."""

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from enclave_ci.osac import operator_defaults

CERT_MANAGER_NAME = "openshift-cert-manager-operator"
OTHER_OPERATOR = "operators:\n  - name: other-operator\n    version: 1.0.0\n"
CERT_MANAGER = OTHER_OPERATOR + (
    "  - name: openshift-cert-manager-operator\n"
    "    version: 1.18.1\n"
    "    channel: stable-v1\n"
)
REFORMATTED = OTHER_OPERATOR + (
    "  # Reorder the mapping keys.\n"
    "  - channel: stable-v1\n"
    "    version: '1.18.1'\n"
    "    name: openshift-cert-manager-operator\n"
)


def _git(*args: str) -> str:
    """Run Git in the temporary checkout and return its stdout."""
    return subprocess.check_output(["git", *args], text=True).strip()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Create a temporary Git repository for the defaults history."""
    monkeypatch.chdir(tmp_path)
    _git("init", "--quiet", "--initial-branch=main")
    _git("config", "user.name", "Test")
    _git("config", "user.email", "test@example.test")
    _git("config", "commit.gpgsign", "false")
    return tmp_path


def _commit_defaults(repo: Path, content: str | None) -> str:
    """Commit a defaults snapshot and return its revision."""
    path = repo / "defaults/operators.yaml"
    if content is None:
        path.unlink(missing_ok=True)
    else:
        path.parent.mkdir(exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git("add", "-A")
    _git("commit", "--quiet", "--allow-empty", "-m", "Update operator defaults")
    return _git("rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        pytest.param(
            CERT_MANAGER, CERT_MANAGER.replace("1.18.1", "1.18.2"), "true", id="edit"
        ),
        pytest.param(OTHER_OPERATOR, CERT_MANAGER, "true", id="add-entry"),
        pytest.param(CERT_MANAGER, OTHER_OPERATOR, "true", id="remove-entry"),
        pytest.param(None, CERT_MANAGER, "true", id="add-file-with-entry"),
        pytest.param(CERT_MANAGER, None, "true", id="remove-file-with-entry"),
        pytest.param(None, OTHER_OPERATOR, "false", id="add-file-without-entry"),
        pytest.param(OTHER_OPERATOR, None, "false", id="remove-file-without-entry"),
        pytest.param(CERT_MANAGER, REFORMATTED, "false", id="format-only"),
    ],
)
def test_compare_defaults(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    before: str | None,
    after: str | None,
    expected: str,
) -> None:
    """Emit the workflow output for each pair of committed YAML snapshots."""
    base = _commit_defaults(repo, before)
    head = _commit_defaults(repo, after)
    monkeypatch.setattr(
        sys,
        "argv",
        ["operator_defaults.py", "--operator", CERT_MANAGER_NAME, base, head],
    )

    operator_defaults.main()

    assert capsys.readouterr().out == f"run-e2e={expected}\n"


@pytest.mark.parametrize(
    ("malformed", "error"),
    [
        pytest.param("operators: [", yaml.YAMLError, id="invalid-yaml"),
        pytest.param("unexpected: []\n", KeyError, id="missing-operators"),
        pytest.param("operators:\n  - version: 1.18.1\n", KeyError, id="missing-name"),
    ],
)
def test_malformed_defaults_fail(
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    malformed: str,
    error: type[Exception],
) -> None:
    """Fail before emitting an output if the committed data is malformed."""
    base = _commit_defaults(repo, CERT_MANAGER)
    head = _commit_defaults(repo, malformed)
    monkeypatch.setattr(
        sys,
        "argv",
        ["operator_defaults.py", "--operator", CERT_MANAGER_NAME, base, head],
    )

    with pytest.raises(error):
        operator_defaults.main()

    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("operator", "expected"),
    [
        pytest.param(CERT_MANAGER_NAME, "false", id="ignore-unrelated-edit"),
        pytest.param("other-operator", "true", id="detect-selected-edit"),
        pytest.param("OTHER-OPERATOR", "false", id="require-exact-name"),
    ],
)
def test_isolated_script_compares_selected_operator(
    repo: Path, operator: str, expected: str
) -> None:
    """Compare the same PR-head edit under different operator selections."""
    base = _commit_defaults(repo, CERT_MANAGER)
    _git("switch", "--quiet", "-c", "pr")
    _commit_defaults(repo, CERT_MANAGER.replace("1.0.0", "2.0.0"))
    _git("switch", "--quiet", "main")
    _commit_defaults(repo, CERT_MANAGER.replace("1.18.1", "1.18.2"))
    _git("merge", "--quiet", "--no-ff", "--no-edit", "-s", "ours", "pr")

    output = subprocess.check_output(
        [
            sys.executable,
            "-I",
            operator_defaults.__file__,
            "--operator",
            operator,
            base,
            "HEAD^2",
        ],
        text=True,
    )

    assert output == f"run-e2e={expected}\n"


def test_operator_argument_is_required(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reject an invocation with only base and head revisions."""
    monkeypatch.setattr(sys, "argv", ["operator_defaults.py", "HEAD^", "HEAD"])

    with pytest.raises(SystemExit) as exc_info:
        operator_defaults.main()

    captured = capsys.readouterr()
    assert exc_info.value.code == 2
    assert "the following arguments are required: --operator" in captured.err
    assert captured.out == ""
