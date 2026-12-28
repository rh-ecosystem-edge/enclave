"""Unit tests for the update-collection-checksums command."""

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave_ci.ansible_collections_checksums import (
    ChecksumUpdateError,
    update_collection_sha256,
)
from enclave_ci.cli import cli

CURL_RUN = "enclave_ci.ansible_collections_checksums.subprocess.run"
UPDATE = ["update-collection-checksums"]
GALAXY_URL = (
    "https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/"
    "collections/index/community/general/versions/9.0.0/"
)


def write_pins(tmp_path: Path, rows: list[Any]) -> None:
    """Write an ansible_collections.txt fixture into the working directory."""
    (tmp_path / "ansible_collections.txt").write_text(
        yaml.safe_dump({"collections": rows}), encoding="utf-8"
    )


def galaxy_metadata(
    sha256: str = "f" * 64,
    filename: str = "community-general-9.0.0.tar.gz",
) -> str:
    """Serialize a Galaxy artifact response for one collection version."""
    return json.dumps({"artifact": {"sha256": sha256, "filename": filename}})


def curl_result(stdout: str) -> subprocess.CompletedProcess[str]:
    """Build a successful curl result carrying the given standard output."""
    return subprocess.CompletedProcess(
        args=["curl"], returncode=0, stdout=stdout, stderr=""
    )


def curl_failure() -> subprocess.CalledProcessError:
    """Build a failed curl result."""
    return subprocess.CalledProcessError(1, ["curl"], stderr="boom")


def test_command_replaces_checksum_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """A pinned collection's checksum line is replaced with the Galaxy value."""
    monkeypatch.chdir(tmp_path)
    write_pins(tmp_path, [{"name": "community.general", "version": "9.0.0"}])
    sha256_file = tmp_path / "ansible_collections.sha256"
    sha256_file.write_text(
        "aaaa *collections/community-general-8.5.0.tar.gz\n"
        "bbbb *collections/other.collection-1.0.0.tar.gz\n",
        encoding="utf-8",
    )
    run = mocker.patch(CURL_RUN, return_value=curl_result(galaxy_metadata()))

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code == 0
    cmd = run.call_args.args[0]
    assert cmd[0] == "curl"
    assert cmd[-1] == GALAXY_URL
    assert sha256_file.read_text(encoding="utf-8") == (
        "bbbb *collections/other.collection-1.0.0.tar.gz\n"
        + "f" * 64
        + " *collections/community-general-9.0.0.tar.gz\n"
    )


def test_command_creates_missing_checksum_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """The checksum file is created when it does not exist yet."""
    monkeypatch.chdir(tmp_path)
    write_pins(tmp_path, [{"name": "community.general", "version": "9.0.0"}])
    mocker.patch(CURL_RUN, return_value=curl_result(galaxy_metadata()))

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code == 0
    sha256_file = tmp_path / "ansible_collections.sha256"
    assert sha256_file.read_text(encoding="utf-8") == (
        "f" * 64 + " *collections/community-general-9.0.0.tar.gz\n"
    )


def test_command_aggregates_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """Failing collections are reported and the command exits non-zero."""
    monkeypatch.chdir(tmp_path)
    write_pins(
        tmp_path,
        [
            {"name": "community.general", "version": "9.0.0"},
            {"name": "other.collection", "version": "1.0.0"},
        ],
    )
    mocker.patch(
        CURL_RUN,
        side_effect=[curl_result(galaxy_metadata()), curl_failure()],
    )

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code != 0
    assert "Failed to update other.collection" in result.output
    sha256_file = tmp_path / "ansible_collections.sha256"
    assert "f" * 64 in sha256_file.read_text(encoding="utf-8")


def test_command_reports_invalid_pins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """A pin without a string name and version is reported as failed."""
    monkeypatch.chdir(tmp_path)
    write_pins(tmp_path, [{"name": "community.general"}, "nonsense"])
    run = mocker.patch(CURL_RUN)

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code != 0
    assert "Invalid collection pin" in result.output
    run.assert_not_called()


def test_command_without_collections_is_a_noop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mocker: MockerFixture,
) -> None:
    """An empty collections list is a successful no-op."""
    monkeypatch.chdir(tmp_path)
    write_pins(tmp_path, [])
    run = mocker.patch(CURL_RUN)

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code == 0
    assert "No collections found" in result.output
    run.assert_not_called()


def test_command_fails_on_missing_pins_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ansible_collections.txt fails the command."""
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code != 0
    assert "File not found" in result.output


def test_command_fails_on_malformed_pins_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty ansible_collections.txt fails the command."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ansible_collections.txt").write_text("", encoding="utf-8")

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code != 0
    assert "Expected pinned collections" in result.output


def test_command_fails_on_non_list_collections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-list collections key fails the command."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ansible_collections.txt").write_text(
        yaml.safe_dump({"collections": "nope"}), encoding="utf-8"
    )

    result = CliRunner().invoke(cli, UPDATE)

    assert result.exit_code != 0
    assert "Expected pinned collections" in result.output


def test_update_collection_sha256_rejects_invalid_name(tmp_path: Path) -> None:
    """A malformed collection name is rejected."""
    with pytest.raises(ValueError, match="Invalid collection name"):
        update_collection_sha256("community-general", "9.0.0", tmp_path / "x.sha256")


def test_update_collection_sha256_rejects_invalid_version(tmp_path: Path) -> None:
    """A malformed collection version is rejected."""
    with pytest.raises(ValueError, match="Invalid version"):
        update_collection_sha256("community.general", "9 .0.0", tmp_path / "x.sha256")


def test_update_collection_sha256_wraps_curl_failure(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """A failed curl invocation is reported as a checksum update error."""
    mocker.patch(CURL_RUN, side_effect=curl_failure())

    with pytest.raises(ChecksumUpdateError, match="Failed to fetch metadata"):
        update_collection_sha256("community.general", "9.0.0", tmp_path / "x.sha256")


def test_update_collection_sha256_wraps_bad_json(
    tmp_path: Path, mocker: MockerFixture
) -> None:
    """An unparsable Galaxy response is reported as a checksum update error."""
    mocker.patch(CURL_RUN, return_value=curl_result("{invalid"))

    with pytest.raises(ChecksumUpdateError, match="Failed to parse"):
        update_collection_sha256("community.general", "9.0.0", tmp_path / "x.sha256")


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param("[]", id="non-mapping-response"),
        pytest.param("{}", id="missing-artifact"),
        pytest.param('{"artifact": {}}', id="missing-artifact-fields"),
        pytest.param('{"artifact": {"sha256": 1}}', id="non-string-fields"),
    ],
)
def test_update_collection_sha256_rejects_bad_artifacts(
    tmp_path: Path, mocker: MockerFixture, payload: str
) -> None:
    """Galaxy responses without a usable artifact are checksum update errors."""
    mocker.patch(CURL_RUN, return_value=curl_result(payload))

    with pytest.raises(ChecksumUpdateError):
        update_collection_sha256("community.general", "9.0.0", tmp_path / "x.sha256")
