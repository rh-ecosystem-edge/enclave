"""Tests for ``enclave-ci verify history``.

The histories are written with the real ``enclave history record`` command, in the
order an e2e run produces them, so the verifier is checked against the writer.
"""

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave.cli import cli as enclave_cli
from enclave.version import cli as version_cli
from enclave_ci.verify import history as verify
from enclave_ci.verify.cli import cli as verify_cli
from enclave_ci.verify.common import CommandResult, Report

CHECKOUT = Path(__file__).resolve().parents[2]
IDENTITY = "0123456789abcdef0123456789abcdef01234567"
BOOTSTRAP = ("lvms",)
# trust-manager has nothing to mirror: no operators, no images, a repo chart.
DAY2 = ("openshift-ai", "rhbk", "trust-manager")


def _expectation(mode: str) -> verify.Expectation:
    """Build the expectation of an e2e run in ``mode``."""
    line = verify.release_line(CHECKOUT)
    return verify.Expectation(
        mode=mode,
        line=line,
        identity=IDENTITY,
        bootstrap_plugins=BOOTSTRAP,
        day2_plugins=DAY2,
        descriptors=verify.load_descriptors(CHECKOUT, BOOTSTRAP + DAY2),
    )


@pytest.fixture
def pinned(mocker: MockerFixture) -> None:
    """Pin the identity and cluster version the writer records."""
    line = verify.release_line(CHECKOUT)
    mocker.patch.object(version_cli, "resolve_identity", return_value=IDENTITY)
    mocker.patch.object(
        version_cli, "completed_cluster_version", return_value=f"{line}.7"
    )


def _record(wd: Path, op: str, *args: str) -> None:
    """Append one entry with the real ``enclave history record`` command."""
    result = CliRunner().invoke(
        enclave_cli,
        ["history", "record", "--working-dir", str(wd), "--op", op, *args],
    )
    assert result.exit_code == 0, result.output


def _has_mirror_content(name: str) -> bool:
    """Whether the mirror step records ``name``: it has operators or images."""
    descriptor = verify.load_descriptors(CHECKOUT, [name])[name]
    return bool(descriptor.get("operators") or descriptor.get("additionalImages"))


def _e2e_history(wd: Path, mode: str) -> None:
    """Write the history of an e2e run, as its playbooks record it.

    Mirrors use the playbooks' default ``fresh`` (true).
    """
    disconnected = mode == "disconnected"
    for name in BOOTSTRAP:
        _record(
            wd,
            "deploy-plugin",
            "--details",
            json.dumps({"plugin": name}),
            "--declared-plugins",
            name,
        )
    _record(
        wd,
        "bootstrap",
        "--mirrored-plugins",
        ",".join(BOOTSTRAP) if disconnected else "",
        "--declared-plugins",
        ",".join(BOOTSTRAP),
        "--fresh-mirror",
    )
    for name in DAY2:
        details = json.dumps({"plugin": name})
        if disconnected and _has_mirror_content(name):
            _record(
                wd,
                "mirror-plugin",
                "--details",
                details,
                "--mirrored-plugins",
                name,
                "--fresh-mirror",
            )
        _record(wd, "deploy-plugin", "--details", details, "--declared-plugins", name)


def _read(wd: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return the history entries and the ``enclave version show`` JSON."""
    text = (wd / verify.HISTORY_FILE).read_text(encoding="utf-8")
    entries, problems = verify.parse_history(text)
    assert problems == []
    result = CliRunner().invoke(
        enclave_cli,
        ["version", "show", "--working-dir", str(wd), "--format", "json"],
    )
    assert result.exit_code == 0, result.output
    return entries, json.loads(result.output)


@pytest.mark.usefixtures("pinned")
@pytest.mark.parametrize("mode", verify.MODES)
def test_e2e_history_passes(tmp_path: Path, mode: str, mocker: MockerFixture) -> None:
    """A history written the way an e2e run writes it has no problems."""
    mocker.patch.object(
        version_cli, "release_line", return_value=verify.release_line(CHECKOUT)
    )
    _e2e_history(tmp_path, mode)
    entries, show = _read(tmp_path)
    exp = _expectation(mode)
    assert verify.check_entries(entries, exp) == []
    assert verify.check_consumer(show, entries, exp) == []


@pytest.fixture
def good(tmp_path: Path, pinned: None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Entries and consumer view of a correct disconnected e2e history."""
    del pinned
    _e2e_history(tmp_path, "disconnected")
    return _read(tmp_path)


def _problems(entries: list[dict[str, Any]], mode: str = "disconnected") -> list[str]:
    """Return the entry problems for ``entries`` in ``mode``."""
    return verify.check_entries(entries, _expectation(mode))


def test_empty_history() -> None:
    """An empty history is a problem."""
    assert _problems([]) == ["the installation history is empty"]


def test_missing_bootstrap(good: tuple[list[dict[str, Any]], dict[str, Any]]) -> None:
    """A history without the bootstrap entry fails."""
    entries = [e for e in good[0] if e["op"] != "bootstrap"]
    assert _problems(entries) == ["expected exactly one bootstrap entry, found 0"]


def test_unexpected_operation(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """An operation the run did not perform fails."""
    entries = [*good[0], {**good[0][-1], "op": "sync", "plugins": {}}]
    assert any("after bootstrap" in p for p in _problems(entries))


def test_missing_bootstrap_plugin(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """A bootstrap plugin without its deploy-plugin entry fails."""
    assert any("before bootstrap" in p for p in _problems(good[0][1:]))


def test_mirror_after_deploy(good: tuple[list[dict[str, Any]], dict[str, Any]]) -> None:
    """A day-2 mirror recorded after its deploy fails."""
    entries = list(good[0])
    entries[2], entries[3] = entries[3], entries[2]
    assert "openshift-ai: mirror-plugin recorded after deploy-plugin" in _problems(
        entries
    )


def test_connected_run_has_no_mirrors(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """Mirror entries in a connected run fail."""
    assert any("after bootstrap" in p for p in _problems(good[0], mode="connected"))


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("identity", "unknown", "identity is 'unknown'"),
        ("line", "4.1", "line is '4.1'"),
        ("v", 2, "v is 2"),
        ("result", "failure", "result is 'failure'"),
        ("cluster_version", None, "cluster_version None"),
        ("cluster_version", "4.1.0", "cluster_version '4.1.0'"),
    ],
)
def test_entry_fields(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
    key: str,
    value: object,
    message: str,
) -> None:
    """Wrong common fields are reported with the entry label."""
    entries = copy.deepcopy(good[0])
    entries[1][key] = value
    assert any(
        p.startswith("#2 bootstrap: ") and message in p for p in _problems(entries)
    )


def test_plugin_version_mismatch(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """A declared version that differs from the descriptor fails."""
    entries = copy.deepcopy(good[0])
    deploy = next(
        e
        for e in entries
        if e["op"] == "deploy-plugin" and e["details"]["plugin"] == "rhbk"
    )
    operators = deploy["plugins"]["rhbk"]["declared"]["operators"]
    operators[next(iter(operators))] = "0.0.1"
    assert any(p.startswith("#") and "plugin rhbk is" in p for p in _problems(entries))


@pytest.mark.parametrize(
    ("plugins", "message"),
    [
        ({}, "missing plugin lvms"),
        ("bad", "plugins is 'bad'"),
    ],
)
def test_bootstrap_plugins_field(
    good: tuple[list[dict[str, Any]], dict[str, Any]], plugins: object, message: str
) -> None:
    """A wrong plugins field on the bootstrap entry fails."""
    entries = copy.deepcopy(good[0])
    entries[1]["plugins"] = plugins
    assert any(message in p for p in _problems(entries))


def test_extra_plugin_in_entry(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """A plugin the operation did not touch fails."""
    entries = copy.deepcopy(good[0])
    entries[0]["plugins"]["rhbk"] = {}
    assert any("unexpected plugin rhbk" in p for p in _problems(entries))


def test_parse_history_rejects_invalid_lines() -> None:
    """Every non-blank line must be a JSON object."""
    entries, problems = verify.parse_history('{"op": "a"}\n\nnot json\n[1]\n')
    assert entries == [{"op": "a"}]
    assert problems == [
        "line 3: not valid JSON (Expecting value)",
        "line 4: not a JSON object",
    ]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"identity": "x"}, "version show: identity is 'x'"),
        ({"last_operation": {}}, "last_operation is not the last history entry"),
        ({"plugins": None}, "plugins is None"),
    ],
)
def test_consumer_fields(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
    change: dict[str, Any],
    message: str,
) -> None:
    """Wrong consumer fields are reported."""
    entries, show = good
    problems = verify.check_consumer(
        {**show, **change}, entries, _expectation("disconnected")
    )
    assert any(message in p for p in problems)


def test_consumer_plugin_state(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """Missing, unexpected or wrong plugin state is reported."""
    entries, show = good
    plugins = copy.deepcopy(show["plugins"])
    del plugins["rhbk"]
    plugins["extra"] = {}
    plugins["lvms"]["mirrored"] = {}
    problems = verify.check_consumer(
        {**show, "plugins": plugins}, entries, _expectation("disconnected")
    )
    assert "version show: missing plugin rhbk" in problems
    assert "version show: unexpected plugin extra" in problems
    assert any("plugin lvms mirrored is {}" in p for p in problems)


class FakeLandingZone:
    """Answers the two commands the verifier runs on the Landing Zone."""

    def __init__(self, history: CommandResult, show: CommandResult) -> None:
        """Return ``history`` for ``cat`` and ``show`` for ``enclave version show``."""
        self.history = history
        self.show = show

    def run(self, command: str, timeout: int = 60) -> CommandResult:
        """Return the canned result for ``command``."""
        del timeout
        return self.history if command.startswith("cat ") else self.show


def _verify(lz: FakeLandingZone) -> tuple[bool, list[str]]:
    """Run verify_history against ``lz`` and capture the report."""
    lines: list[str] = []
    ok = verify.verify_history(
        lz, "/enclave", "/wd", _expectation("disconnected"), Report(None, lines.append)
    )
    return ok, lines


def test_verify_history_success(
    tmp_path: Path, good: tuple[list[dict[str, Any]], dict[str, Any]]
) -> None:
    """A correct history and consumer view pass."""
    del good
    text = (tmp_path / verify.HISTORY_FILE).read_text(encoding="utf-8")
    show = (
        CliRunner()
        .invoke(
            enclave_cli,
            ["version", "show", "--working-dir", str(tmp_path), "--format", "json"],
        )
        .output
    )
    ok, lines = _verify(
        FakeLandingZone(CommandResult(0, text, ""), CommandResult(0, show, ""))
    )
    assert ok
    assert lines[-1].startswith("✅ Installation history: 7 entries")


def test_verify_history_unreadable() -> None:
    """A missing history file fails with the error."""
    ok, lines = _verify(
        FakeLandingZone(
            CommandResult(1, "", "No such file"), CommandResult(0, "{}", "")
        )
    )
    assert not ok
    assert "No such file" in lines[-1]


@pytest.mark.parametrize(
    "show", [CommandResult(1, "", "boom"), CommandResult(0, "nope", "")]
)
def test_verify_history_show_fails(show: CommandResult) -> None:
    """A failing or unparseable consumer view is a problem."""
    ok, lines = _verify(FakeLandingZone(CommandResult(0, "", ""), show))
    assert not ok
    assert any("enclave version show failed" in line for line in lines)


def test_cli_rejects_bad_plugin_name() -> None:
    """Plugin names are restricted to slugs."""
    result = CliRunner().invoke(
        verify_cli,
        [
            "history",
            "--lz-ip",
            "10.0.0.1",
            "--mode",
            "connected",
            "--identity",
            "x",
            "--day2-plugins",
            "ok,bad name",
            "--checkout",
            str(CHECKOUT),
        ],
    )
    assert result.exit_code == 2
    assert "not a plugin name" in result.output


def test_cli_unknown_plugin() -> None:
    """An unknown plugin cannot produce an expectation."""
    result = CliRunner().invoke(
        verify_cli,
        [
            "history",
            "--lz-ip",
            "10.0.0.1",
            "--mode",
            "connected",
            "--identity",
            "x",
            "--day2-plugins",
            "no-such-plugin",
            "--checkout",
            str(CHECKOUT),
        ],
    )
    assert result.exit_code == 1
    assert "Cannot compute the expected history" in result.output


def test_cli_runs_verification(mocker: MockerFixture) -> None:
    """The command builds the expectation and exits 1 when verification fails."""
    run = mocker.patch("enclave_ci.verify.cli.verify_history", return_value=False)
    result = CliRunner().invoke(
        verify_cli,
        [
            "history",
            "--lz-ip",
            "10.0.0.1",
            "--mode",
            "disconnected",
            "--identity",
            "x",
            "--bootstrap-plugins",
            "lvms",
            "--day2-plugins",
            "rhbk, rhbk,",
            "--checkout",
            str(CHECKOUT),
        ],
    )
    assert result.exit_code == 1
    expectation = run.call_args.args[3]
    assert expectation.bootstrap_plugins == ("lvms",)
    assert expectation.day2_plugins == ("rhbk",)
    assert replace(expectation, descriptors={}).mode == "disconnected"


def test_release_line_invalid(tmp_path: Path) -> None:
    """A checkout without exactly one valid default version is rejected."""
    (tmp_path / "defaults").mkdir()
    platforms = tmp_path / "defaults" / "platforms.yaml"
    platforms.write_text("openshift_versions: []\n", encoding="utf-8")
    with pytest.raises(ValueError, match="exactly one"):
        verify.release_line(tmp_path)
    platforms.write_text(
        "openshift_versions:\n- version: latest\n  default: true\n", encoding="utf-8"
    )
    with pytest.raises(ValueError, match="not valid"):
        verify.release_line(tmp_path)


def test_load_descriptor_not_mapping(tmp_path: Path) -> None:
    """A descriptor that is not a mapping is rejected."""
    (tmp_path / "plugins" / "x").mkdir(parents=True)
    (tmp_path / "plugins" / "x" / "plugin.yaml").write_text("- a\n", encoding="utf-8")
    with pytest.raises(TypeError, match="not a mapping"):
        verify.load_descriptors(tmp_path, ["x"])


def test_day2_mirrored_only_with_content() -> None:
    """Only day-2 plugins with content to mirror expect a mirror entry."""
    assert _expectation("disconnected").day2_mirrored == ("openshift-ai", "rhbk")
    assert _expectation("connected").day2_mirrored == ()


@pytest.mark.parametrize(
    ("descriptor", "expected"),
    [
        ({"operators": [{"name": "a", "version": "1.0.0"}]}, True),
        ({"additionalImages": ["quay.io/a/b:1"]}, True),
        ({"helm": [{"release": "a", "extractImages": True}]}, True),
        (
            {"helm": [{"release": "a", "repo": "https://x", "extractImages": True}]},
            False,
        ),
        ({"helm": [{"release": "a"}]}, False),
        ({"operators": [], "additionalImages": []}, False),
    ],
)
def test_mirrors_content(descriptor: dict[str, Any], expected: bool) -> None:
    """A plugin mirrors content when it has operators, images or extracted charts."""
    assert verify.mirrors_content(descriptor) is expected


def test_missing_day2_mirror(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """A missing mirror entry for a plugin with mirror content fails."""
    entries = [
        e
        for e in good[0]
        if not (e["op"] == "mirror-plugin" and e["details"]["plugin"] == "rhbk")
    ]
    assert any("after bootstrap" in p for p in _problems(entries))


def test_day2_mirror_range_is_fresh(
    good: tuple[list[dict[str, Any]], dict[str, Any]],
) -> None:
    """A day-2 mirror entry with an init_version range fails."""
    entries = copy.deepcopy(good[0])
    mirror = next(e for e in entries if e["op"] == "mirror-plugin")
    name = mirror["details"]["plugin"]
    descriptor = verify.load_descriptors(CHECKOUT, [name])[name]
    mirror["plugins"][name]["mirrored"] = verify.expected_mirrored(
        descriptor, fresh=False
    )
    assert any("mirror-plugin" in p for p in _problems(entries))


def test_skipped_phases(good: tuple[list[dict[str, Any]], dict[str, Any]]) -> None:
    """A deploy-plugin entry whose run skipped phases fails."""
    entries = copy.deepcopy(good[0])
    entries[0]["details"]["skipped_phases"] = ["operators"]
    assert any("skipped phases ['operators']" in p for p in _problems(entries))
