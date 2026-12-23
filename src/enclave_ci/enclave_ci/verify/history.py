"""Verify the Enclave installation history left by an e2e deployment.

An e2e run bootstraps the hub one step at a time (``bootstrap.sh --step``) and then
deploys day-2 plugins with ``deploy-plugin.yaml``. Afterwards the history file on
the Landing Zone (``<workingDir>/history/enclave.jsonl``) must hold exactly:

1. One ``deploy-plugin`` entry per plugin deployed during bootstrap (the storage
   plugin), in any order.
2. One ``bootstrap`` entry.
3. Per day-2 plugin, one ``deploy-plugin`` entry. In disconnected mode it is
   preceded by one ``mirror-plugin`` entry if the plugin has content to mirror
   (operators, additional images, or local Helm charts with ``extractImages``).
   Day-2 plugins may interleave.

Every entry must be valid JSON with format version 1 and result ``success``, name
the expected release line and identity, carry a completed cluster version on that
line, and report no skipped phases. Its ``plugins`` field must hold exactly the
plugins of that operation, with the operator versions (``declared``) and mirrored
ranges (``mirrored``) of their descriptors. Mirrors are fresh, so each range covers
only ``version``.

The history is also checked through its consumer: ``enclave version show
--format json`` on the Landing Zone must report the same line, identity, last
operation and per-plugin state.

Expected values are computed from the CI checkout (``defaults/platforms.yaml`` and
``plugins/<name>/plugin.yaml``), independently of the ``enclave`` package that
wrote the history.
"""

import json
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from enclave_ci.verify.common import Item, Report, Runner, last_error

FORMAT_VERSION = 1
HISTORY_FILE = "history/enclave.jsonl"
MODES = ("connected", "disconnected")
_VERSION_RE = re.compile(r"(\d+)\.(\d+)\.\d+(?:-[A-Za-z0-9.]+)?")


@dataclass(frozen=True)
class Expectation:
    """What the history of one e2e run must contain."""

    mode: str
    line: str
    identity: str
    bootstrap_plugins: tuple[str, ...]
    day2_plugins: tuple[str, ...]
    descriptors: dict[str, Item] = field(default_factory=dict)

    @property
    def disconnected(self) -> bool:
        """Whether the run mirrored content to the Landing Zone registry."""
        return self.mode == "disconnected"

    @property
    def day2_mirrored(self) -> tuple[str, ...]:
        """The day-2 plugins whose content the run mirrored."""
        if not self.disconnected:
            return ()
        return tuple(
            name
            for name in self.day2_plugins
            if mirrors_content(self.descriptors[name])
        )


def minor_of(version: object) -> str | None:
    """Return the major.minor of an OpenShift version, or None if it is not one."""
    if not isinstance(version, str):
        return None
    match = _VERSION_RE.fullmatch(version)
    return f"{match.group(1)}.{match.group(2)}" if match else None


def release_line(checkout: Path) -> str:
    """Return the release line of the checkout (its default OpenShift minor)."""
    data = yaml.safe_load(
        (checkout / "defaults" / "platforms.yaml").read_text(encoding="utf-8")
    )
    defaults = [
        entry
        for entry in data["openshift_versions"]
        if isinstance(entry, dict) and entry.get("default") is True
    ]
    if len(defaults) != 1:
        raise ValueError("defaults/platforms.yaml needs exactly one default version")
    line = minor_of(defaults[0].get("version"))
    if line is None:
        raise ValueError("defaults/platforms.yaml default version is not valid")
    return line


def load_descriptors(checkout: Path, names: Iterable[str]) -> dict[str, Item]:
    """Load ``plugins/<name>/plugin.yaml`` from the checkout for each name."""
    descriptors: dict[str, Item] = {}
    for name in names:
        path = checkout / "plugins" / name / "plugin.yaml"
        descriptor = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(descriptor, dict):
            raise TypeError(f"{path} is not a mapping")
        descriptors[name] = descriptor
    return descriptors


def _operators(descriptor: Item) -> list[Item]:
    """Return the descriptor's operators that have a string name and version."""
    return [
        op
        for op in descriptor.get("operators") or []
        if isinstance(op, dict)
        and isinstance(op.get("name"), str)
        and isinstance(op.get("version"), str)
    ]


def mirrors_content(descriptor: Item) -> bool:
    """Whether mirroring the plugin has anything to mirror.

    True when the descriptor lists operators or additional images, or has a
    local Helm chart (no ``repo``) whose images are extracted for mirroring.
    """
    if descriptor.get("operators") or descriptor.get("additionalImages"):
        return True
    return any(
        isinstance(chart, dict)
        and chart.get("extractImages") is True
        and "repo" not in chart
        for chart in descriptor.get("helm") or []
    )


def expected_declared(descriptor: Item) -> Item:
    """The ``declared`` part recorded for a plugin."""
    return {"operators": {op["name"]: op["version"] for op in _operators(descriptor)}}


def expected_mirrored(descriptor: Item, *, fresh: bool) -> Item:
    """The ``mirrored`` part recorded for a plugin (fresh: only ``version``)."""
    mirrored: Item = {}
    for op in _operators(descriptor):
        init_version = op.get("init_version")
        minimum = op["version"] if fresh or not init_version else str(init_version)
        mirrored[op["name"]] = {
            "channel": op.get("channel"),
            "min": minimum,
            "max": op["version"],
        }
    return mirrored


def expected_target(descriptor: Item) -> str:
    """Where the plugin's operators run: ``managed`` or ``management``."""
    return "managed" if descriptor.get("installOperators") is False else "management"


def parse_history(text: str) -> tuple[list[Item], list[str]]:
    """Parse the history file; every non-blank line must be a JSON object."""
    entries: list[Item] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError as exc:
            problems.append(f"line {number}: not valid JSON ({exc.msg})")
            continue
        if not isinstance(entry, dict):
            problems.append(f"line {number}: not a JSON object")
            continue
        entries.append(entry)
    return entries, problems


def _label(index: int, entry: Item) -> str:
    """Name an entry in problem messages: ``#<n> <op>[ <plugin>]``."""
    plugin = (entry.get("details") or {}).get("plugin")
    return f"#{index + 1} {entry.get('op')}" + (f" {plugin}" if plugin else "")


def _entry_problems(index: int, entry: Item, exp: Expectation) -> list[str]:
    """Check the fields every entry must carry."""
    label = _label(index, entry)
    problems = []
    for key, want in (
        ("v", FORMAT_VERSION),
        ("result", "success"),
        ("line", exp.line),
        ("identity", exp.identity),
    ):
        if entry.get(key) != want:
            problems.append(f"{label}: {key} is {entry.get(key)!r}, expected {want!r}")
    cluster_version = entry.get("cluster_version")
    if minor_of(cluster_version) != exp.line:
        problems.append(
            f"{label}: cluster_version {cluster_version!r} is not on line {exp.line}"
        )
    skipped = (entry.get("details") or {}).get("skipped_phases")
    if skipped:
        problems.append(f"{label}: skipped phases {skipped}")
    return problems


def _plugin_record(name: str, parts: dict[str, Item], exp: Expectation) -> Item:
    """The full record expected for plugin ``name`` with the given parts."""
    descriptor = exp.descriptors[name]
    return {
        "type": descriptor.get("type"),
        "target": expected_target(descriptor),
        **parts,
    }


def _expected_plugins(entry: Item, exp: Expectation) -> Item | None:
    """The ``plugins`` field expected for an entry, or None for unexpected ops."""
    op = entry.get("op")
    plugin = (entry.get("details") or {}).get("plugin")
    if op == "bootstrap":
        expected: Item = {}
        for name in exp.bootstrap_plugins:
            descriptor = exp.descriptors[name]
            parts = {"declared": expected_declared(descriptor)}
            if exp.disconnected:
                parts["mirrored"] = expected_mirrored(descriptor, fresh=True)
            expected[name] = _plugin_record(name, parts, exp)
        return expected
    if op == "deploy-plugin" and plugin in exp.descriptors:
        declared = expected_declared(exp.descriptors[plugin])
        return {plugin: _plugin_record(plugin, {"declared": declared}, exp)}
    if op == "mirror-plugin" and plugin in exp.descriptors:
        mirrored = expected_mirrored(exp.descriptors[plugin], fresh=True)
        return {plugin: _plugin_record(plugin, {"mirrored": mirrored}, exp)}
    return None


def _plugins_problems(index: int, entry: Item, exp: Expectation) -> list[str]:
    """Check that an entry's ``plugins`` field matches its operation."""
    expected = _expected_plugins(entry, exp)
    if expected is None:
        return []
    actual = entry.get("plugins")
    if actual == expected:
        return []
    label = _label(index, entry)
    if not isinstance(actual, dict):
        return [f"{label}: plugins is {actual!r}, expected a mapping"]
    problems = []
    for name in sorted(set(actual) | set(expected)):
        if name not in expected:
            problems.append(f"{label}: unexpected plugin {name}")
        elif name not in actual:
            problems.append(f"{label}: missing plugin {name}")
        elif actual[name] != expected[name]:
            problems.append(
                f"{label}: plugin {name} is {json.dumps(actual[name])}, "
                f"expected {json.dumps(expected[name])}"
            )
    return problems


def _sequence_problems(entries: list[Item], exp: Expectation) -> list[str]:
    """Check the operations and their order."""
    ops = [(e.get("op"), (e.get("details") or {}).get("plugin")) for e in entries]
    bootstraps = [i for i, (op, _) in enumerate(ops) if op == "bootstrap"]
    if len(bootstraps) != 1:
        return [f"expected exactly one bootstrap entry, found {len(bootstraps)}"]
    split = bootstraps[0]
    problems = []

    before = sorted(str(plugin) for op, plugin in ops[:split])
    if any(op != "deploy-plugin" for op, _ in ops[:split]) or before != sorted(
        exp.bootstrap_plugins
    ):
        problems.append(
            f"before bootstrap: expected deploy-plugin for "
            f"{sorted(exp.bootstrap_plugins)}, found {ops[:split]}"
        )

    after = ops[split + 1 :]
    expected_after = sorted(
        [("deploy-plugin", name) for name in exp.day2_plugins]
        + [("mirror-plugin", name) for name in exp.day2_mirrored]
    )
    if sorted(after, key=str) != sorted(expected_after, key=str):
        problems.append(
            f"after bootstrap: expected {expected_after}, found {sorted(after, key=str)}"
        )
    else:
        problems.extend(
            f"{name}: mirror-plugin recorded after deploy-plugin"
            for name in exp.day2_mirrored
            if after.index(("mirror-plugin", name))
            > after.index(("deploy-plugin", name))
        )
    return problems


def check_entries(entries: list[Item], exp: Expectation) -> list[str]:
    """Return every problem found in the history entries."""
    if not entries:
        return ["the installation history is empty"]
    problems = _sequence_problems(entries, exp)
    for index, entry in enumerate(entries):
        problems += _entry_problems(index, entry, exp)
        problems += _plugins_problems(index, entry, exp)
    return problems


def _expected_state(exp: Expectation) -> Item:
    """The per-plugin state ``enclave version show`` must report."""
    state: Item = {}
    for name in exp.bootstrap_plugins:
        descriptor = exp.descriptors[name]
        state[name] = {"declared": expected_declared(descriptor)}
        if exp.disconnected:
            state[name]["mirrored"] = expected_mirrored(descriptor, fresh=True)
    for name in exp.day2_plugins:
        descriptor = exp.descriptors[name]
        state[name] = {"declared": expected_declared(descriptor)}
        if name in exp.day2_mirrored:
            state[name]["mirrored"] = expected_mirrored(descriptor, fresh=True)
    return state


def check_consumer(show: Item, entries: list[Item], exp: Expectation) -> list[str]:
    """Check ``enclave version show --format json`` against the expectations."""
    problems = []
    for key, want in (("line", exp.line), ("identity", exp.identity)):
        if show.get(key) != want:
            problems.append(f"version show: {key} is {show.get(key)!r}, want {want!r}")
    if entries and show.get("last_operation") != entries[-1]:
        problems.append("version show: last_operation is not the last history entry")

    plugins = show.get("plugins")
    if not isinstance(plugins, dict):
        return [*problems, f"version show: plugins is {plugins!r}, expected a mapping"]
    expected = _expected_state(exp)
    for name in sorted(set(plugins) | set(expected)):
        if name not in expected:
            problems.append(f"version show: unexpected plugin {name}")
            continue
        actual = plugins.get(name)
        if not isinstance(actual, dict):
            problems.append(f"version show: missing plugin {name}")
            continue
        problems.extend(
            f"version show: plugin {name} {part} is "
            f"{json.dumps(actual.get(part))}, "
            f"expected {json.dumps(expected[name].get(part))}"
            for part in ("declared", "mirrored")
            if actual.get(part) != expected[name].get(part)
        )
    return problems


def verify_history(
    lz: Runner, enclave_dir: str, working_dir: str, exp: Expectation, report: Report
) -> bool:
    """Read the history and its consumer view on the Landing Zone and check both."""
    report.line("### Installation history")
    history_path = f"{working_dir}/{HISTORY_FILE}"
    raw = lz.run(f"cat {shlex.quote(history_path)}")
    if raw.returncode != 0:
        report.line(f"❌ Cannot read {history_path}: {last_error(raw)}")
        return False
    entries, problems = parse_history(raw.stdout)
    problems += check_entries(entries, exp)

    show = lz.run(
        f'cd {shlex.quote(enclave_dir)} && PATH="$HOME/.local/bin:$PATH" '
        f"enclave version show --working-dir {shlex.quote(working_dir)} --format json"
    )
    try:
        show_doc: Any = json.loads(show.stdout) if show.returncode == 0 else None
    except json.JSONDecodeError:
        show_doc = None
    if not isinstance(show_doc, dict):
        problems.append(f"enclave version show failed: {last_error(show)}")
    else:
        problems += check_consumer(show_doc, entries, exp)

    if problems:
        report.line(f"❌ Installation history has {len(problems)} problem(s):")
        for problem in problems:
            report.line(f"  - {problem}")
        return False
    report.line(
        f"✅ Installation history: {len(entries)} entries, line {exp.line}, "
        f"identity {exp.identity}"
    )
    return True
