"""Tests for the plugin versions recorded in the installation history."""

from pathlib import Path
from typing import Any

import pytest

from enclave.version.plugins import (
    TARGET_MANAGED,
    TARGET_MANAGEMENT,
    plugin_record,
    plugin_state,
    plugins_field,
)

AI_DESCRIPTOR = """\
name: openshift-ai
type: addon
installOperators: false
operators:
  - name: rhods-operator
    version: 3.5.6
    channel: stable-3.x
    init_version: 3.3.0
  - name: no-init
    version: 1.0.0
    channel: stable
  - name: missing-version
  - not-a-mapping
"""

LVMS_DESCRIPTOR = """\
name: lvms
type: foundation
operators:
  - name: lvms-operator
    version: 4.21.0
    channel: stable-4.21
"""


@pytest.fixture
def plugins_dir(tmp_path: Path) -> Path:
    """Create a plugins directory with test descriptors."""
    for name, content in (
        ("openshift-ai", AI_DESCRIPTOR),
        ("lvms", LVMS_DESCRIPTOR),
        ("helm-only", "name: helm-only\ntype: addon\nhelm: []\n"),
        ("broken", "name: [\n"),
        ("not-mapping", "- a\n"),
    ):
        (tmp_path / name).mkdir()
        (tmp_path / name / "plugin.yaml").write_text(content, encoding="utf-8")
    (tmp_path / "undecodable").mkdir()
    (tmp_path / "undecodable" / "plugin.yaml").write_bytes(b"name: \xff\n")
    return tmp_path


def test_record_mirrored_range(plugins_dir: Path) -> None:
    """Mirror from init_version to version, or just version without init_version."""
    record = plugin_record(
        "openshift-ai", mirrored=True, deployed=False, plugins_dir=plugins_dir
    )
    assert record == {
        "type": "addon",
        "target": TARGET_MANAGED,
        "mirrored": {
            "rhods-operator": {"channel": "stable-3.x", "min": "3.3.0", "max": "3.5.6"},
            "no-init": {"channel": "stable", "min": "1.0.0", "max": "1.0.0"},
        },
    }


def test_record_fresh_mirror(plugins_dir: Path) -> None:
    """Fresh mirrors cover only each operator's version."""
    record = plugin_record(
        "openshift-ai",
        mirrored=True,
        deployed=False,
        fresh_mirror=True,
        plugins_dir=plugins_dir,
    )
    assert record is not None
    assert record["mirrored"]["rhods-operator"]["min"] == "3.5.6"


def test_record_deployed(plugins_dir: Path) -> None:
    """Record deployed operator versions for management plugins."""
    record = plugin_record(
        "lvms", mirrored=False, deployed=True, plugins_dir=plugins_dir
    )
    assert record == {
        "type": "foundation",
        "target": TARGET_MANAGEMENT,
        "deployed": {"operators": {"lvms-operator": "4.21.0"}},
    }


def test_record_plugin_without_operators(plugins_dir: Path) -> None:
    """Plugins without operators record empty parts."""
    record = plugin_record(
        "helm-only", mirrored=True, deployed=True, plugins_dir=plugins_dir
    )
    assert record == {
        "type": "addon",
        "target": TARGET_MANAGEMENT,
        "mirrored": {},
        "deployed": {"operators": {}},
    }


@pytest.mark.parametrize(
    "name",
    ["absent", "broken", "not-mapping", "undecodable", "../lvms", "Lvms", ""],
)
def test_record_unloadable_descriptor(plugins_dir: Path, name: str) -> None:
    """Return None for missing or invalid descriptors."""
    assert (
        plugin_record(name, mirrored=True, deployed=True, plugins_dir=plugins_dir)
        is None
    )


def test_record_rejects_descriptor_outside_plugins_dir(tmp_path: Path) -> None:
    """Reject a plugin whose descriptor resolves outside the plugins directory."""
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "plugin.yaml").write_text(LVMS_DESCRIPTOR, encoding="utf-8")
    (plugins / "escape").symlink_to(outside)
    assert (
        plugin_record("escape", mirrored=False, deployed=True, plugins_dir=plugins)
        is None
    )


def test_record_descriptor_symlink_loop(tmp_path: Path) -> None:
    """A descriptor symlink loop is skipped instead of failing the record."""
    (tmp_path / "loop").mkdir()
    descriptor = tmp_path / "loop" / "plugin.yaml"
    descriptor.symlink_to(descriptor)
    assert (
        plugin_record("loop", mirrored=False, deployed=True, plugins_dir=tmp_path)
        is None
    )


def test_record_shipped_plugin() -> None:
    """Resolve descriptors from the shipped plugins directory by default."""
    record = plugin_record("openshift-ai", mirrored=False, deployed=True)
    assert record is not None
    assert "rhods-operator" in record["deployed"]["operators"]


def test_plugins_field_merges_lists(plugins_dir: Path) -> None:
    """Record each plugin once, with the parts the operation touched."""
    field = plugins_field(
        ["openshift-ai", "lvms", "absent"],
        ["lvms"],
        plugins_dir=plugins_dir,
    )
    assert sorted(field) == ["lvms", "openshift-ai"]
    assert set(field["lvms"]) == {"type", "target", "mirrored", "deployed"}
    assert "deployed" not in field["openshift-ai"]


def test_plugins_field_empty() -> None:
    """No plugins yields an empty field."""
    assert plugins_field([], []) == {}


def test_plugin_state_takes_newest_part() -> None:
    """Each part comes from the newest successful entry that recorded it."""
    entries: list[dict[str, Any]] = [
        {
            "ts": "t1",
            "result": "success",
            "plugins": {
                "ai": {
                    "type": "addon",
                    "target": "managed",
                    "mirrored": {"op": {"max": "3.3.0"}},
                    "deployed": {"operators": {"op": "3.3.0"}},
                }
            },
        },
        {
            "ts": "t2",
            "result": "success",
            "plugins": {"ai": {"mirrored": {"op": {"max": "3.5.6"}}}},
        },
        {
            "ts": "t3",
            "result": "failure",
            "plugins": {"ai": {"deployed": {"operators": {"op": "9"}}}},
        },
        {"ts": "t4", "result": "success"},
        {"ts": "t5", "result": "success", "plugins": {"ai": "bad"}},
    ]
    assert plugin_state(entries) == {
        "ai": {
            "type": "addon",
            "target": "managed",
            "mirrored": {"op": {"max": "3.5.6"}},
            "mirrored_ts": "t2",
            "deployed": {"operators": {"op": "3.3.0"}},
            "deployed_ts": "t1",
        }
    }


def test_plugin_state_empty() -> None:
    """No entries yield no plugin state."""
    assert plugin_state([]) == {}
