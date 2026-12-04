"""Tests for mirroring units and unit keys."""

import copy
from collections.abc import Callable
from typing import Any

import pytest

from enclave.tools import mirror_units
from enclave.tools.mirror_units import MirrorUnitsError, render_units, unit_key


def _input() -> dict[str, Any]:
    return {
        "oc_mirror_version": "4.21.32",
        "openshift_versions": ["4.21.32", "4.21.30"],
        "catalogs": {
            "rh_operator_catalog": "registry.redhat.io/redhat/redhat-operator-index",
            "rh_operator_catalog_version": "v4.21",
            "certified_operator_catalog": "registry.redhat.io/redhat/certified-operator-index",
            "certified_operator_catalog_version": "v4.21",
            "mirror_rh_operator_catalog": "redhat-operator-index",
            "mirror_certified_rh_operator_catalog": "mirror-certified-operators",
        },
        "operators": [
            {
                "name": "quay-operator",
                "channel": "stable-3.18",
                "version": "3.18.2",
                "init_version": "3.18.0",
            },
            {
                "name": "cincinnati-operator",
                "channel": "v1",
                "version": "5.0.3",
                "csvMirror": True,
                "csvNames": ["update-service-operator"],
            },
            {
                "name": "metallb-operator",
                "channel": "stable",
                "version": "4.21.0",
                "extraMirrorPackages": ["kubevirt-hyperconverged"],
            },
        ],
        "core_additional_images": [
            "registry.redhat.io/ubi8/ubi:latest",
            "quay.io/argoproj/argocd:v2.2.2",
        ],
        "core_blocked_images": ["registry.redhat.io/quay/quay-builder-rhel8"],
        "plugins": [
            {
                "name": "lvms",
                "operators": [
                    {
                        "name": "lvms-operator",
                        "channel": "stable-4.21",
                        "version": "4.21.2",
                    }
                ],
            },
            {
                "name": "rhbk",
                "operators": [
                    {
                        "name": "rhbk-operator",
                        "channel": "stable-v26",
                        "version": "26.4.1",
                    }
                ],
                "additionalImages": ["registry.redhat.io/rhel9/postgresql-15:9.8"],
            },
            {
                "name": "partner",
                "catalog": "certified",
                "operators": [
                    {
                        "name": "partner-operator",
                        "channel": "stable",
                        "version": "1.0.0",
                    }
                ],
            },
        ],
    }


def _keys(data: dict[str, Any]) -> dict[str, str]:
    return {unit.name: unit.key for unit in render_units(data)}


def test_units_required_by_config() -> None:
    """The config requires one unit per release, the core and each plugin."""
    names = [unit.name for unit in render_units(_input())]
    assert names == [
        "ocp-4.21.30",
        "ocp-4.21.32",
        "catalog-core",
        "images-core",
        "catalog-lvms",
        "catalog-partner",
        "catalog-rhbk",
        "images-rhbk",
    ]


def test_catalog_unit_imageset() -> None:
    """The core catalog unit reproduces the imageset template packages."""
    unit = next(u for u in render_units(_input()) if u.name == "catalog-core")
    catalog = unit.imageset["mirror"]["operators"][0]
    assert catalog["catalog"] == "registry.redhat.io/redhat/redhat-operator-index:v4.21"
    assert catalog["targetCatalog"] == "redhat/redhat-operator-index"
    assert catalog["targetTag"] == unit.key
    packages = {p["name"]: p for p in catalog["packages"]}
    assert set(packages) == {
        "quay-operator",
        "cincinnati-operator",
        "update-service-operator",
        "metallb-operator",
        "kubevirt-hyperconverged",
    }
    assert packages["quay-operator"]["channels"][0] == {
        "name": "stable-3.18",
        "minVersion": "3.18.0",
        "maxVersion": "3.18.2",
    }
    assert packages["kubevirt-hyperconverged"] == {"name": "kubevirt-hyperconverged"}
    assert unit.imageset["mirror"]["blockedImages"] == [
        {"name": "registry.redhat.io/quay/quay-builder-rhel8"}
    ]
    assert "targetTag" not in unit.definition["operators"][0]


def test_plugin_and_certified_catalogs() -> None:
    """Plugin catalogs read the upstream index with a per-plugin target."""
    units = {u.name: u for u in render_units(_input())}
    lvms = units["catalog-lvms"].imageset["mirror"]["operators"][0]
    assert lvms["catalog"] == "registry.redhat.io/redhat/redhat-operator-index:v4.21"
    assert lvms["targetCatalog"] == "redhat/redhat-operator-index-lvms"
    partner = units["catalog-partner"].imageset["mirror"]["operators"][0]
    assert partner["catalog"].startswith(
        "registry.redhat.io/redhat/certified-operator-index"
    )
    assert partner["targetCatalog"] == "redhat/mirror-certified-operators-partner"


def test_ocp_unit_imageset() -> None:
    """An OCP unit selects exactly one release."""
    unit = next(u for u in render_units(_input()) if u.name == "ocp-4.21.32")
    assert unit.kind == "ocp"
    assert unit.imageset["mirror"]["platform"] == {
        "channels": [
            {"name": "stable-4.21", "minVersion": "4.21.32", "maxVersion": "4.21.32"}
        ],
        "graph": True,
    }


@pytest.mark.parametrize(
    "change",
    [
        lambda d: d["plugins"].reverse(),
        lambda d: d["operators"].reverse(),
        lambda d: d["core_additional_images"].reverse(),
        lambda d: d["openshift_versions"].reverse(),
    ],
)
def test_keys_are_stable(change: Callable[[dict[str, Any]], object]) -> None:
    """Reordering inputs never changes a key."""
    data = _input()
    changed = copy.deepcopy(data)
    change(changed)
    assert _keys(data) == _keys(changed)


@pytest.mark.parametrize(
    ("change", "affected"),
    [
        (lambda d: d["operators"][0].update(version="3.18.3"), {"catalog-core"}),
        (
            lambda d: d["plugins"][0]["operators"][0].update(version="4.21.3"),
            {"catalog-lvms"},
        ),
        (
            lambda d: d["core_additional_images"].append("quay.io/x/y:1"),
            {"images-core"},
        ),
        (
            lambda d: d["plugins"][1]["additionalImages"].append("quay.io/x/z:1"),
            {"images-rhbk"},
        ),
        (
            lambda d: d["core_blocked_images"].append("quay.io/x/blocked"),
            {
                "catalog-core",
                "images-core",
                "catalog-lvms",
                "catalog-partner",
                "catalog-rhbk",
                "images-rhbk",
            },
        ),
    ],
)
def test_keys_are_sensitive(
    change: Callable[[dict[str, Any]], object], affected: set[str]
) -> None:
    """A content change only changes the keys of the affected units."""
    data = _input()
    changed = copy.deepcopy(data)
    change(changed)
    before, after = _keys(data), _keys(changed)
    assert {name for name in before if before[name] != after[name]} == affected


def test_new_release_and_plugin_add_units_only() -> None:
    """New releases and plugins add units without changing others."""
    data = _input()
    changed = copy.deepcopy(data)
    changed["openshift_versions"].append("4.21.33")
    changed["plugins"].append({
        "name": "cnv",
        "operators": [
            {
                "name": "kubevirt-hyperconverged",
                "channel": "stable",
                "version": "4.21.1",
            }
        ],
    })
    before, after = _keys(data), _keys(changed)
    assert set(after) - set(before) == {"ocp-4.21.33", "catalog-cnv"}
    assert all(after[name] == key for name, key in before.items())


def test_oc_mirror_version_changes_every_key() -> None:
    """An oc-mirror upgrade changes every key."""
    data = _input()
    changed = copy.deepcopy(data)
    changed["oc_mirror_version"] = "4.22.0"
    before, after = _keys(data), _keys(changed)
    assert all(before[name] != after[name] for name in before)


def test_schema_version_changes_every_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key schema bump changes every key."""
    before = _keys(_input())
    monkeypatch.setattr(mirror_units, "KEY_SCHEMA_VERSION", 2)
    after = _keys(_input())
    assert all(before[name] != after[name] for name in before)


def test_floating_tags_are_hashed_as_written() -> None:
    """Tags are hashed as written, never resolved."""
    definition = {"additionalImages": [{"name": "registry.redhat.io/ubi8/ubi:latest"}]}
    assert unit_key("images-core", definition, "4.21.32") == unit_key(
        "images-core", definition, "4.21.32"
    )
    assert len(unit_key("images-core", definition, "4.21.32")) == 32


def test_plugins_only() -> None:
    """Plugin builds render only that plugin's units."""
    names = [u.name for u in render_units(_input(), ["rhbk"])]
    assert names == ["catalog-rhbk", "images-rhbk"]


def test_unknown_plugin_fails() -> None:
    """Asking for an unknown plugin fails."""
    with pytest.raises(MirrorUnitsError, match="unknown plugins"):
        render_units(_input(), ["missing"])


def test_missing_input_fails() -> None:
    """A missing render input fails with its name."""
    data = _input()
    del data["oc_mirror_version"]
    with pytest.raises(MirrorUnitsError, match="oc_mirror_version"):
        render_units(data)


def test_unit_to_dict() -> None:
    """Units serialize with every field."""
    unit = render_units(_input())[0]
    assert set(unit.to_dict()) == {"name", "kind", "key", "definition", "imageset"}
