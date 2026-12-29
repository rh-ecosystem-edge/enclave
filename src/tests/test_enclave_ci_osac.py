"""Unit tests for OSAC chart resolution in enclave-ci."""

import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave_ci.cli import cli
from enclave_ci.osac.chart import (
    ChartResolutionError,
    load_tags_file,
    parse_tags,
    select_chart_version,
)

RESOLVE_CHART = ["osac", "resolve-chart-version", "--line"]
SKOPEO_RUN = "enclave_ci.osac.chart.subprocess.run"


@pytest.mark.parametrize(
    ("tags", "expected"),
    [
        pytest.param(
            ["0.4.10-nightly.1", "0.4.9"],
            "0.4.10-nightly.1",
            id="numeric-patch-before-stage",
        ),
        pytest.param(
            ["0.4.5-rc.9", "0.4.5", "0.4.5-nightly.10"],
            "0.4.5",
            id="release-over-prerelease",
        ),
        pytest.param(
            ["0.4.5-rc.1", "0.4.5-nightly.10"],
            "0.4.5-rc.1",
            id="rc-over-nightly",
        ),
        pytest.param(
            ["0.4.5-nightly.20261216.9", "0.4.5-nightly.20261216.10"],
            "0.4.5-nightly.20261216.10",
            id="numeric-prerelease-components",
        ),
        pytest.param(
            ["0.4.5-rc.1.z", "0.4.5-rc.1.99", "0.4.5-rc.1.a"],
            "0.4.5-rc.1.z",
            id="lexical-prerelease-components-over-numeric",
        ),
    ],
)
def test_select_chart_version_ranks_tags(tags: list[str], expected: str) -> None:
    """Return the highest ranked chart regardless of registry tag order."""
    assert select_chart_version(tags, "0.4") == expected
    assert select_chart_version(tags[::-1], "0.4") == expected


def test_select_chart_version_rejects_unrelated_tags() -> None:
    """Tags outside the requested line or chart tag format cannot be selected."""
    tags = ["latest", "0.40.9", "0x4.9", "0.4.9-rc", "0.4.9-dev.1"]
    with pytest.raises(
        ChartResolutionError, match=r"No OSAC chart tags found for release line '0\.4'"
    ):
        select_chart_version(tags, "0.4")


def test_parse_tags_ignores_non_string_entries() -> None:
    """Only string tags are returned from a registry response."""
    assert parse_tags('{"Tags": ["0.4.1", null, 42, "0.4.2-rc.1"]}') == [
        "0.4.1",
        "0.4.2-rc.1",
    ]


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ("not-json", "skopeo returned invalid JSON for OSAC chart tags"),
        ("[]", "'Tags' is not a list"),
        ("{}", "'Tags' is not a list"),
        ('{"Tags": "0.4.1"}', "'Tags' is not a list"),
    ],
)
def test_parse_tags_rejects_invalid_payload(payload: str, message: str) -> None:
    """Invalid JSON and responses without a tag list report parsing errors."""
    with pytest.raises(ChartResolutionError, match=message):
        parse_tags(payload)


def test_load_tags_file_reports_read_error(tmp_path: Path) -> None:
    """An unreadable file reports its path in the resolution error."""
    tags_file = tmp_path / "missing.json"
    with pytest.raises(
        ChartResolutionError, match="Could not read OSAC chart tags"
    ) as exc:
        load_tags_file(tags_file)
    assert str(tags_file) in str(exc.value)


def test_resolve_chart_version_from_file(tmp_path: Path, mocker: MockerFixture) -> None:
    """The CLI prints the selected tag from a file without calling skopeo."""
    mock_run = mocker.patch(SKOPEO_RUN)
    tags_file = tmp_path / "tags.json"
    tags_file.write_text('{"Tags": ["0.5.7", "0.4.1", "0.4.2-rc.1"]}', encoding="utf-8")

    result = CliRunner().invoke(
        cli, [*RESOLVE_CHART, "0.4", "--tags-file", str(tags_file)]
    )

    assert result.exit_code == 0
    assert result.stdout == "0.4.2-rc.1\n"
    assert result.stderr == ""
    mock_run.assert_not_called()


def test_resolve_chart_version_rejects_invalid_line(tmp_path: Path) -> None:
    """An invalid release line is reported as a CLI error."""
    tags_file = tmp_path / "tags.json"
    tags_file.write_text('{"Tags": ["0.4.1"]}', encoding="utf-8")

    result = CliRunner().invoke(
        cli, [*RESOLVE_CHART, "0.4.1", "--tags-file", str(tags_file)]
    )

    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Invalid OSAC chart release line: '0.4.1'" in result.stderr


def test_resolve_chart_version_from_registry(mocker: MockerFixture) -> None:
    """The CLI queries the public registry and prints one chart tag."""
    command = [
        "skopeo",
        "list-tags",
        "--no-creds",
        "docker://ghcr.io/osac-project/charts/osac",
    ]
    mock_run = mocker.patch(
        SKOPEO_RUN,
        return_value=subprocess.CompletedProcess(
            command, 0, stdout='{"Tags": ["0.4.2", "0.4.1"]}', stderr=""
        ),
    )

    result = CliRunner().invoke(cli, [*RESOLVE_CHART, "0.4"])

    assert result.exit_code == 0
    assert result.stdout == "0.4.2\n"
    assert result.stderr == ""
    mock_run.assert_called_once_with(
        command, check=True, capture_output=True, text=True, timeout=120
    )


@pytest.mark.parametrize(
    ("error", "message"),
    [
        pytest.param(
            FileNotFoundError(),
            "Required tool not found on PATH: skopeo",
            id="missing-skopeo",
        ),
        pytest.param(
            subprocess.TimeoutExpired(["skopeo"], 120),
            "skopeo list-tags timed out after 120s",
            id="timeout",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1, ["skopeo"], output="other output", stderr=" unauthorized\n"
            ),
            "skopeo list-tags failed: unauthorized",
            id="stderr",
        ),
        pytest.param(
            subprocess.CalledProcessError(
                1, ["skopeo"], output=" registry unavailable\n", stderr=""
            ),
            "skopeo list-tags failed: registry unavailable",
            id="stdout-fallback",
        ),
        pytest.param(
            subprocess.CalledProcessError(1, ["skopeo"], output="", stderr=""),
            "skopeo list-tags failed: Command '['skopeo']' returned non-zero exit status 1.",
            id="exception-fallback",
        ),
    ],
)
def test_resolve_chart_version_reports_skopeo_errors(
    mocker: MockerFixture, error: Exception, message: str
) -> None:
    """Skopeo failures produce a CLI error without a chart version on stdout."""
    mocker.patch(SKOPEO_RUN, side_effect=error)

    result = CliRunner().invoke(cli, [*RESOLVE_CHART, "0.4"])

    assert result.exit_code == 1
    assert result.stdout == ""
    assert result.stderr == f"Error: {message}\n"
