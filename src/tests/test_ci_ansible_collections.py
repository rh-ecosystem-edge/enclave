"""Exercise the CI-only Galaxy outage path and its archive checks."""

import hashlib
import io
import json
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from enclave_ci import ansible_collections as installer
from enclave_ci.ansible_collections import (
    _locked_archives,
    _stage_collections,
)

DIRECT = "test-direct-2.0.0.tar.gz"
TRANSITIVE = "test-transitive-1.0.0.tar.gz"
# ansible-galaxy renders the same 503 outage line with a different error
# prefix depending on the ansible-core version.
GALAXY_OUTAGE_OUTPUTS = (
    (
        "[ERROR]: Error when finding available api versions from default "
        "(https://galaxy.ansible.com) (HTTP Code: 503, Message: Service Unavailable)"
    ),
    (
        "ERROR! Error when finding available api versions from default "
        "(https://galaxy.ansible.com) (HTTP Code: 503, Message: Service Unavailable)"
    ),
)


def _add(archive: tarfile.TarFile, name: str, data: bytes) -> None:
    """Write one regular file to a test artifact."""
    member = tarfile.TarInfo(name)
    member.size = len(data)
    archive.addfile(member, io.BytesIO(data))


def _lock_line(name: str) -> str:
    """Use the filename bytes as a deterministic dummy collection payload."""
    return f"{hashlib.sha256(name.encode()).hexdigest()} *collections/{name}\n"


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Set up direct and transitive pins independently of the test artifact."""
    (tmp_path / "ansible_collections.txt").write_text(
        "collections:\n- name: test.direct\n  version: 2.0.0\n", encoding="utf-8"
    )
    (tmp_path / "ansible_collections.sha256").write_text(
        _lock_line(DIRECT), encoding="utf-8"
    )
    fallback = tmp_path / "fallback.sha256"
    fallback.write_text(_lock_line(TRANSITIVE), encoding="utf-8")
    monkeypatch.setattr(installer, "FALLBACK_LOCK", fallback)
    return tmp_path


@pytest.mark.parametrize("download", [False, True], ids=["ci-image", "e2e"])
@pytest.mark.parametrize(
    "outage", GALAXY_OUTAGE_OUTPUTS, ids=["bracketed-error", "bang-error"]
)
def test_503_installs_verified_files_offline(
    checkout: Path, monkeypatch: pytest.MonkeyPatch, download: bool, outage: str
) -> None:
    """Both entry modes install only verified files using local requirements."""
    layer = checkout / "fixture.tar.gz"
    with tarfile.open(layer, "w:gz") as archive:
        _add(archive, f"./collections/{DIRECT}", DIRECT.encode())
        _add(archive, f"./collections/{TRANSITIVE}", TRANSITIVE.encode())
        _add(archive, "./collections/requirements.yml", b"untrusted requirements")
        _add(archive, "./ansible_collections.sha256", b"untrusted lock")
        _add(archive, "../unexpected", b"ignored")

    steps = []
    stages = []

    def run(
        command: list[str], *, cwd: Path | None = None, **options: object
    ) -> subprocess.CompletedProcess[str]:
        """Stand in for the external commands and inspect their inputs."""
        steps.append(command[:3])
        if len(steps) == 1:
            assert cwd == checkout
            assert options["stderr"] == subprocess.STDOUT
            return subprocess.CompletedProcess(command, 1, f"{outage}\n")
        if command[0] == "skopeo":
            assert installer.ARTIFACT in command
            assert "--src-no-creds" in command
            assert "--preserve-digests" in command
            oci = Path(command[-1].removeprefix("dir:"))
            oci.mkdir()
            shutil.copyfile(layer, oci / installer.LAYER)
        else:
            assert cwd is not None
            assert command[3:] == ["-r", "requirements.yml", "--offline"]
            assert {p.name for p in cwd.iterdir()} == {
                DIRECT,
                TRANSITIVE,
                "requirements.yml",
            }
            assert (cwd / DIRECT).read_bytes() == DIRECT.encode()
            assert (cwd / TRANSITIVE).read_bytes() == TRANSITIVE.encode()
            assert json.loads((cwd / "requirements.yml").read_text()) == {
                "collections": [
                    {"name": DIRECT, "version": "2.0.0"},
                    {"name": TRANSITIVE, "version": "1.0.0"},
                ]
            }
            stages.append(cwd)
        return subprocess.CompletedProcess(command, 0, "")

    monkeypatch.setattr(installer.subprocess, "run", run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ansible_collections.py",
            str(checkout),
            *(["--download"] if download else []),
        ],
    )
    assert installer.main() == 0
    assert steps == [
        ["ansible-galaxy", "collection", "download" if download else "install"],
        ["skopeo", "copy", "--src-no-creds"],
        ["ansible-galaxy", "collection", "install"],
    ]
    assert len(stages) == 1
    assert not stages[0].exists()


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("missing", "Missing collection archives"),
        ("wrong", "Checksum mismatch"),
        ("duplicate", "Ambiguous archive entry"),
        ("alias", "Ambiguous archive entry"),
        ("link", "Expected a regular archive"),
    ],
)
def test_rejects_incomplete_or_ambiguous_artifacts(
    checkout: Path, case: str, error: str
) -> None:
    """Unsafe or incomplete archives never produce install requirements."""
    layer = checkout / "fixture.tar.gz"
    name = f"./collections/{TRANSITIVE}"
    with tarfile.open(layer, "w:gz") as archive:
        _add(archive, f"./collections/{DIRECT}", DIRECT.encode())
        if case == "link":
            link = tarfile.TarInfo(name)
            link.type = tarfile.SYMTYPE
            link.linkname = f"collections/{DIRECT}"
            archive.addfile(link)
        elif case != "missing":
            _add(archive, name, b"invalid" if case == "wrong" else TRANSITIVE.encode())
            if case in {"duplicate", "alias"}:
                _add(
                    archive, name[2:] if case == "alias" else name, TRANSITIVE.encode()
                )
    stage = checkout / "staged"
    stage.mkdir()
    with pytest.raises(installer.CollectionFallbackError, match=error):
        _stage_collections(layer, stage, _locked_archives(checkout))
    assert not (stage / "requirements.yml").exists()


@pytest.mark.parametrize(
    ("status", "output"),
    [
        (0, ""),
        (1, "[ERROR]: Failed to resolve the requested dependencies map"),
        *[
            (
                1,
                outage.replace(
                    "503, Message: Service Unavailable", "401, Message: Unauthorized"
                ),
            )
            for outage in GALAXY_OUTAGE_OUTPUTS
        ],
        *[
            (1, outage.replace("galaxy.ansible.com", "other.example"))
            for outage in GALAXY_OUTAGE_OUTPUTS
        ],
        *[
            (1, f"{outage}\n[ERROR]: Checksum mismatch")
            for outage in GALAXY_OUTAGE_OUTPUTS
        ],
    ],
)
def test_ci_image_falls_back_only_on_the_public_api_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int, output: str
) -> None:
    """Healthy installs and unrelated failures keep the online result."""

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        """Accept only the primary Galaxy command."""
        assert command[:3] == ["ansible-galaxy", "collection", "install"]
        return subprocess.CompletedProcess(command, status, output)

    monkeypatch.setattr(installer.subprocess, "run", run)
    monkeypatch.setattr(sys, "argv", ["ansible_collections.py", str(tmp_path)])
    assert installer.main() == status


@pytest.mark.parametrize("checksum_ok", [True, False], ids=["valid", "mismatch"])
def test_e2e_checks_download_before_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, checksum_ok: bool
) -> None:
    """The healthy E2E path verifies downloads and fails before using bad files."""
    steps = []

    def run(
        command: list[str], *, cwd: Path, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        """Record both Galaxy operations and simulate the checksum check."""
        steps.append((command, cwd))
        if command[0] == "sha256sum" and not checksum_ok:
            raise subprocess.CalledProcessError(1, command)
        return subprocess.CompletedProcess(command, 0, "")

    monkeypatch.setattr(installer.subprocess, "run", run)
    monkeypatch.setattr(
        sys, "argv", ["ansible_collections.py", "--download", str(tmp_path)]
    )
    expected = [
        (
            [
                "ansible-galaxy",
                "collection",
                "download",
                "--download-path",
                "collections",
                "-r",
                "ansible_collections.txt",
            ],
            tmp_path,
        ),
        (["sha256sum", "-c", "ansible_collections.sha256"], tmp_path),
    ]
    if checksum_ok:
        assert installer.main() == 0
        expected.append((
            [
                "ansible-galaxy",
                "collection",
                "install",
                "-r",
                "requirements.yml",
                "--offline",
            ],
            tmp_path / "collections",
        ))
    else:
        assert installer.main() == 1
    assert steps == expected


def test_changed_direct_version_rejects_stale_lock(checkout: Path) -> None:
    """A newly requested version cannot be replaced by a version from the snapshot."""
    (checkout / "ansible_collections.txt").write_text(
        "collections:\n- name: test.direct\n  version: 3.0.0\n", encoding="utf-8"
    )
    with pytest.raises(installer.CollectionFallbackError, match="does not match"):
        _locked_archives(checkout)


def test_empty_fallback_lock_keeps_only_direct_pins(checkout: Path) -> None:
    """A checkout whose artifact ships no transitive archives uses an empty lock."""
    installer.FALLBACK_LOCK.write_text("", encoding="utf-8")
    assert _locked_archives(checkout) == {
        DIRECT: (hashlib.sha256(DIRECT.encode()).hexdigest(), "2.0.0")
    }
