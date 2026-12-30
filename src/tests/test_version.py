"""Tests for enclave.version identity, release line and cluster version helpers."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from pytest_mock import MockerFixture

from enclave.utils import KubeconfigNotFoundError
from enclave.version import cluster, identity
from enclave.version.errors import ClusterVersionError, ReleaseLineError
from enclave.version.line import minor_of, release_line
from tests.fixtures import OcResultFactory

# --- identity ---


def test_identity_reads_version_file(tmp_path: Path) -> None:
    """Use the stripped .version content when the file exists."""
    (tmp_path / ".version").write_text("0.1.4\n", encoding="utf-8")
    assert identity.resolve_identity(tmp_path) == "0.1.4"


def test_identity_without_checkout_is_unknown(mocker: MockerFixture) -> None:
    """Return unknown when no Enclave checkout can be found."""
    mocker.patch.object(identity, "enclave_checkout_root", return_value=None)
    assert identity.resolve_identity() == identity.UNKNOWN_IDENTITY


def test_identity_uses_active_checkout(mocker: MockerFixture, tmp_path: Path) -> None:
    """Resolve from the active checkout when no root is given."""
    (tmp_path / ".version").write_text("abc123", encoding="utf-8")
    mocker.patch.object(identity, "enclave_checkout_root", return_value=tmp_path)
    assert identity.resolve_identity() == "abc123"


def _git_repo(path: Path) -> None:
    """Create a git repository with one committed file at ``path``."""
    env_args = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    env = identity.git_env()
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=env)
    (path / "file.txt").write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "file.txt"], check=True, env=env)
    subprocess.run(
        ["git", "-C", str(path), *env_args, "commit", "-q", "-m", "init"],
        check=True,
        env=env,
    )


def _head(path: Path) -> str:
    """Return the HEAD sha of the repository at ``path``."""
    return subprocess.run(
        ["git", "-C", str(path), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
        env=identity.git_env(),
    ).stdout.strip()


def test_identity_falls_back_to_git_head(tmp_path: Path) -> None:
    """Use the HEAD sha in a clean git checkout without .version."""
    _git_repo(tmp_path)
    assert identity.resolve_identity(tmp_path) == _head(tmp_path)


def test_identity_marks_dirty_tree(tmp_path: Path) -> None:
    """Append -dirty when tracked files have uncommitted changes."""
    _git_repo(tmp_path)
    (tmp_path / "file.txt").write_text("two\n", encoding="utf-8")
    assert identity.resolve_identity(tmp_path) == f"{_head(tmp_path)}-dirty"


def test_identity_ignores_untracked_files(tmp_path: Path) -> None:
    """Untracked files do not make the tree dirty."""
    _git_repo(tmp_path)
    (tmp_path / "new.txt").write_text("x\n", encoding="utf-8")
    assert identity.resolve_identity(tmp_path) == _head(tmp_path)


def test_identity_empty_version_file_falls_back(tmp_path: Path) -> None:
    """An empty .version is ignored in favour of git."""
    _git_repo(tmp_path)
    (tmp_path / ".version").write_text("\n", encoding="utf-8")
    assert identity.resolve_identity(tmp_path) == _head(tmp_path)


def test_identity_without_git_is_unknown(tmp_path: Path) -> None:
    """Return unknown in a directory that is neither a bundle nor a git checkout."""
    assert identity.resolve_identity(tmp_path) == identity.UNKNOWN_IDENTITY


def test_identity_unreadable_version_file_falls_back(tmp_path: Path) -> None:
    """A .version that cannot be read (here: a directory) falls through."""
    (tmp_path / ".version").mkdir()
    assert identity.resolve_identity(tmp_path) == identity.UNKNOWN_IDENTITY


def test_identity_undecodable_version_file_falls_back(tmp_path: Path) -> None:
    """A .version with invalid UTF-8 falls through to git."""
    _git_repo(tmp_path)
    (tmp_path / ".version").write_bytes(b"\xff\xfe")
    assert identity.resolve_identity(tmp_path) == _head(tmp_path)


def test_identity_git_missing_is_unknown(mocker: MockerFixture, tmp_path: Path) -> None:
    """A missing git binary falls through to unknown."""
    mocker.patch.object(identity.subprocess, "run", side_effect=FileNotFoundError)
    assert identity.resolve_identity(tmp_path) == identity.UNKNOWN_IDENTITY


def test_identity_git_timeout_is_unknown(mocker: MockerFixture, tmp_path: Path) -> None:
    """A git timeout falls through to unknown."""
    mocker.patch.object(
        identity.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired(cmd="git", timeout=10),
    )
    assert identity.resolve_identity(tmp_path) == identity.UNKNOWN_IDENTITY


def test_identity_failed_status_marks_dirty(
    mocker: MockerFixture, tmp_path: Path
) -> None:
    """A tree whose git status cannot be read is reported as dirty."""
    sha = "a" * 40
    mocker.patch.object(
        identity.subprocess,
        "run",
        side_effect=[
            subprocess.CompletedProcess(["git"], 0, stdout=f"{tmp_path}\n", stderr=""),
            subprocess.CompletedProcess(["git"], 0, stdout=f"{sha}\n", stderr=""),
            subprocess.TimeoutExpired(cmd="git", timeout=10),
        ],
    )
    assert identity.resolve_identity(tmp_path) == f"{sha}-dirty"


def test_identity_ignores_enclosing_repository(tmp_path: Path) -> None:
    """A copy inside another repository doesn't report that repository's sha."""
    _git_repo(tmp_path)
    copy = tmp_path / "enclave"
    copy.mkdir()
    assert identity.resolve_identity(copy) == identity.UNKNOWN_IDENTITY


def test_identity_ignores_inherited_git_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """GIT_DIR pointing at another repository does not change the identity."""
    ours, other = tmp_path / "ours", tmp_path / "other"
    _git_repo(ours)
    _git_repo(other)
    (other / "file.txt").write_text("changed\n", encoding="utf-8")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    assert identity.resolve_identity(ours) == _head(ours)


def test_identity_undecodable_status_marks_dirty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Git output that is not valid UTF-8 still yields the sha, marked dirty."""
    sha = "b" * 40
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_git = bin_dir / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        'if [ "$4" = --show-toplevel ]; then echo "$2"\n'
        f'elif [ "$3" = rev-parse ]; then echo {sha}\n'
        'else printf " M \\377\\n"; fi\n',
        encoding="utf-8",
    )
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    assert identity.resolve_identity(checkout) == f"{sha}-dirty"


# --- release line ---


def _platforms(tmp_path: Path, content: str) -> Path:
    """Write a platforms file with ``content`` and return its path."""
    path = tmp_path / "platforms.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def test_release_line_from_default_entry(tmp_path: Path) -> None:
    """Return the major.minor of the default OpenShift version."""
    path = _platforms(
        tmp_path,
        "openshift_versions:\n"
        "- version: 4.20.32\n"
        "- version: 4.21.32\n"
        "  default: true\n",
    )
    assert release_line(path) == "4.21"


def test_release_line_from_shipped_defaults() -> None:
    """The shipped defaults declare a valid release line."""
    assert minor_of(f"{release_line()}.0") == release_line()


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("openshift_versions: []\n", "found 0"),
        ("other: true\n", "'openshift_versions' list"),
        ("- 4.21\n", "'openshift_versions' list"),
        (
            (
                "openshift_versions:\n- version: 4.20.1\n  default: true\n"
                "- version: 4.21.1\n  default: true\n"
            ),
            "found 2",
        ),
        ("openshift_versions:\n- version: '4.21'\n  default: true\n", "not a valid"),
        ("openshift_versions:\n- default: true\n", "not a valid"),
        ("openshift_versions: [\n", "Cannot parse"),
    ],
)
def test_release_line_rejects_invalid_defaults(
    tmp_path: Path, content: str, message: str
) -> None:
    """Raise ReleaseLineError for files without exactly one valid default."""
    with pytest.raises(ReleaseLineError, match=message):
        release_line(_platforms(tmp_path, content))


def test_release_line_missing_file(tmp_path: Path) -> None:
    """Raise ReleaseLineError when the defaults file is missing."""
    with pytest.raises(ReleaseLineError, match="Cannot read"):
        release_line(tmp_path / "missing.yaml")


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("4.21.32", "4.21"),
        ("4.22.0-rc.1", "4.22"),
        ("4.21", None),
        ("latest", None),
    ],
)
def test_minor_of(version: str, expected: str | None) -> None:
    """Extract major.minor only from full OpenShift versions."""
    assert minor_of(version) == expected


# --- cluster version ---


def _cluster_version(history: object) -> dict[str, object]:
    """Build a minimal ClusterVersion resource with the given status.history."""
    return {"status": {"history": history}}


def test_newest_completed_version_skips_partial() -> None:
    """Skip in-flight (Partial) entries and return the newest Completed one."""
    resource = _cluster_version([
        {"state": "Partial", "version": "4.22.1"},
        {"state": "Completed", "version": "4.21.32"},
        {"state": "Completed", "version": "4.20.32"},
    ])
    assert cluster.newest_completed_version(resource) == "4.21.32"


@pytest.mark.parametrize(
    "resource",
    [
        None,
        {},
        {"status": "x"},
        _cluster_version("x"),
        _cluster_version([]),
        _cluster_version(["x", {"state": "Completed"}, {"state": "Partial"}]),
        _cluster_version([{"state": "Completed", "version": ""}]),
    ],
)
def test_newest_completed_version_none(resource: object) -> None:
    """Return None when no usable Completed entry exists."""
    assert cluster.newest_completed_version(resource) is None


def test_completed_cluster_version_reads_oc(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Query ClusterVersion with oc and return the newest completed version."""
    mocker.patch.object(cluster, "setup_kubeconfig")
    run = mocker.patch.object(
        cluster,
        "run_oc_command",
        return_value=oc_result(
            json.dumps(_cluster_version([{"state": "Completed", "version": "4.21.5"}]))
        ),
    )
    assert cluster.completed_cluster_version() == "4.21.5"
    assert "--request-timeout=15s" in run.call_args.args[0]


def test_completed_cluster_version_without_kubeconfig(mocker: MockerFixture) -> None:
    """Return None when no kubeconfig is available."""
    mocker.patch.object(
        cluster, "setup_kubeconfig", side_effect=KubeconfigNotFoundError("none")
    )
    run = mocker.patch.object(cluster, "run_oc_command")
    assert cluster.completed_cluster_version() is None
    run.assert_not_called()


@pytest.mark.parametrize("error", [FileNotFoundError("oc"), TimeoutError("slow")])
def test_completed_cluster_version_oc_errors(
    mocker: MockerFixture, error: Exception
) -> None:
    """Return None when oc is missing or times out."""
    mocker.patch.object(cluster, "setup_kubeconfig")
    mocker.patch.object(cluster, "run_oc_command", side_effect=error)
    assert cluster.completed_cluster_version() is None


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("", 1),
        ("not json", 0),
        (json.dumps(_cluster_version([])), 0),
    ],
)
def test_completed_cluster_version_bad_responses(
    mocker: MockerFixture, oc_result: OcResultFactory, stdout: str, returncode: int
) -> None:
    """Return None on oc failures, invalid JSON, or no completed version."""
    mocker.patch.object(cluster, "setup_kubeconfig")
    mocker.patch.object(
        cluster,
        "run_oc_command",
        return_value=oc_result(stdout, returncode=returncode, stderr="boom"),
    )
    assert cluster.completed_cluster_version() is None


def test_read_completed_version(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Return the newest completed version, even while an update is in progress."""
    resource = _cluster_version([
        {"state": "Partial", "version": "4.21.32"},
        {"state": "Completed", "version": "4.20.32"},
    ])
    mocker.patch.object(cluster, "setup_kubeconfig")
    mocker.patch.object(
        cluster, "run_oc_command", return_value=oc_result(json.dumps(resource))
    )
    assert cluster.read_completed_version() == "4.20.32"


def test_read_completed_version_raises_without_completed_version(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Raise ClusterVersionError when no version has completed."""
    mocker.patch.object(cluster, "setup_kubeconfig")
    mocker.patch.object(
        cluster,
        "run_oc_command",
        return_value=oc_result(json.dumps(_cluster_version([]))),
    )
    with pytest.raises(ClusterVersionError, match="no completed version"):
        cluster.read_completed_version()


def test_read_cluster_versions(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Return the completed version and the version the cluster is heading to."""
    resource: dict[str, Any] = _cluster_version([
        {"state": "Partial", "version": "4.22.22"},
        {"state": "Completed", "version": "4.21.32"},
    ])
    resource["status"]["desired"] = {"version": "4.22.22"}
    mocker.patch.object(cluster, "setup_kubeconfig")
    mocker.patch.object(
        cluster, "run_oc_command", return_value=oc_result(json.dumps(resource))
    )
    assert cluster.read_cluster_versions() == cluster.ClusterVersions(
        completed="4.21.32", desired="4.22.22"
    )


@pytest.mark.parametrize(
    "resource",
    [None, {"status": "x"}, {"status": {"desired": "x"}}, {"status": {"desired": {}}}],
)
def test_desired_version_none(resource: object) -> None:
    """Return None without a usable status.desired.version."""
    assert cluster.desired_version(resource) is None
