"""Tests for materializing unit cluster resources with LZ mode names."""

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from enclave.tools.cluster_resources import (
    ENDPOINT_PLACEHOLDER,
    ClusterResourcesError,
    catalog_source_name,
    materialize,
    merge_mirror_sets,
    placeholder_cluster_resources,
    registries_conf,
)

P = ENDPOINT_PLACEHOLDER
ENDPOINT = "reg.example.com:8443/enclave"
DIGEST = "sha256:" + "c" * 64


def _idms(name: str, entries: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "apiVersion": "config.openshift.io/v1",
        "kind": "ImageDigestMirrorSet",
        "metadata": {"name": name},
        "spec": {
            "imageDigestMirrors": [
                {"mirrors": [mirror], "source": source} for source, mirror in entries
            ]
        },
    }


def _unit(
    root: Path,
    name: str,
    files: dict[str, Any],
    catalog: dict[str, str] | None = None,
) -> Path:
    unit = root / name
    resources = unit / "cluster-resources"
    resources.mkdir(parents=True)
    meta: dict[str, Any] = {"format_version": 1, "unit": name}
    if catalog:
        meta["catalog"] = catalog
    (unit / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    for file_name, docs in files.items():
        (resources / file_name).write_text(yaml.safe_dump_all(docs), encoding="utf-8")
    return unit


def _read(path: Path) -> list[dict[str, Any]]:
    return list(yaml.safe_load_all(path.read_text(encoding="utf-8")))


def test_catalog_source_name() -> None:
    """CatalogSource names follow the LZ mode convention."""
    assert (
        catalog_source_name("redhat/redhat-operator-index-lvms", "v4.21")
        == "cs-redhat-operator-index-lvms-v4-21"
    )


def test_merge_mirror_sets_union_policy_and_existing() -> None:
    """Merging keeps every entry, existing ones included, and blocks sources."""
    docs = [
        _idms("idms-operator-0", [("registry.redhat.io/a", "reg/a")]),
        _idms("idms-operator-0", [("registry.redhat.io/b", "reg/b")]),
        _idms("idms-release-0", [("quay.io/r", "reg/r")]),
    ]
    existing = [
        _idms("idms-operator-0", [("registry.redhat.io/old", "reg/old")]),
        _idms("idms-unrelated", [("x", "y")]),
    ]
    merged = merge_mirror_sets(docs, existing)
    names = [d["metadata"]["name"] for d in merged["idms"]]
    assert names == ["idms-operator-0", "idms-release-0"]
    entries = merged["idms"][0]["spec"]["imageDigestMirrors"]
    assert [e["source"] for e in entries] == [
        "registry.redhat.io/a",
        "registry.redhat.io/b",
        "registry.redhat.io/old",
    ]
    assert {e["mirrorSourcePolicy"] for e in entries} == {"NeverContactSource"}
    assert merged["itms"] == []


def test_merge_mirror_sets_suffix() -> None:
    """Day-2 plugin objects get the plugin suffix."""
    merged = merge_mirror_sets(
        [_idms("idms-operator-0", [("s", "m")])],
        [_idms("idms-operator-0-plugin-rhbk", [("old", "m2")])],
        suffix="-plugin-rhbk",
    )
    doc = merged["idms"][0]
    assert doc["metadata"]["name"] == "idms-operator-0-plugin-rhbk"
    assert [e["source"] for e in doc["spec"]["imageDigestMirrors"]] == ["s", "old"]


def test_materialize(tmp_path: Path) -> None:
    """Units become the LZ mode files with the endpoint substituted."""
    catalog = {
        "target_catalog": "redhat/redhat-operator-index",
        "source_tag": "v4.21",
        "digest": DIGEST,
    }
    core = _unit(
        tmp_path,
        "catalog-core",
        {
            "idms-oc-mirror.yaml": [
                _idms("idms-operator-0", [("registry.redhat.io/a", f"{P}/a")])
            ],
            "cs-redhat-operator-index-0123.yaml": [
                {
                    "apiVersion": "operators.coreos.com/v1alpha1",
                    "kind": "CatalogSource",
                    "metadata": {
                        "name": "cs-redhat-operator-index-0123",
                        "namespace": "openshift-marketplace",
                    },
                    "spec": {
                        "image": f"{P}/redhat/redhat-operator-index:0123",
                        "sourceType": "grpc",
                    },
                }
            ],
            "cc-redhat-operator-index-0123.yaml": [{"kind": "ClusterCatalog"}],
        },
        catalog=catalog,
    )
    ocp_a = _unit(
        tmp_path,
        "ocp-4.21.30",
        {
            "idms-oc-mirror.yaml": [
                _idms("idms-release-0", [("quay.io/r", f"{P}/openshift/release")])
            ],
            "signature-configmap.yaml": [
                {
                    "kind": "ConfigMap",
                    "metadata": {"name": "mirrored-release-signatures"},
                    "binaryData": {"a": "1"},
                }
            ],
        },
    )
    ocp_b = _unit(
        tmp_path,
        "ocp-4.21.32",
        {
            "signature-configmap.yaml": [
                {
                    "kind": "ConfigMap",
                    "metadata": {"name": "mirrored-release-signatures"},
                    "binaryData": {"b": "2"},
                }
            ]
        },
    )
    plugin = _unit(
        tmp_path,
        "images-rhbk",
        {
            "idms-oc-mirror.yaml": [
                _idms("idms-generic-0", [("registry.redhat.io/rhel9", f"{P}/rhel9")])
            ]
        },
    )
    output = tmp_path / "out"
    written = materialize(
        [core, ocp_a, ocp_b, plugin],
        ENDPOINT,
        output,
        day2_plugins={plugin: "rhbk"},
    )
    assert written == [
        "cs-redhat-operator-index-v4-21.yaml",
        "idms-oc-mirror-plugin-rhbk.yaml",
        "idms-oc-mirror.yaml",
        "signature-configmap.yaml",
    ]
    source = _read(output / "cs-redhat-operator-index-v4-21.yaml")[0]
    assert source["metadata"]["name"] == "cs-redhat-operator-index-v4-21"
    assert (
        source["spec"]["image"] == f"{ENDPOINT}/redhat/redhat-operator-index@{DIGEST}"
    )
    core_sets = _read(output / "idms-oc-mirror.yaml")
    assert [d["metadata"]["name"] for d in core_sets] == [
        "idms-operator-0",
        "idms-release-0",
    ]
    assert core_sets[0]["spec"]["imageDigestMirrors"][0]["mirrors"] == [f"{ENDPOINT}/a"]
    plugin_sets = _read(output / "idms-oc-mirror-plugin-rhbk.yaml")
    assert plugin_sets[0]["metadata"]["name"] == "idms-generic-0-plugin-rhbk"
    signatures = _read(output / "signature-configmap.yaml")[0]
    assert signatures["binaryData"] == {"a": "1", "b": "2"}


def test_materialize_requires_catalog_digest(tmp_path: Path) -> None:
    """A catalog unit without a digest fails."""
    unit = _unit(
        tmp_path,
        "catalog-core",
        {
            "cs-x.yaml": [
                {"kind": "CatalogSource", "metadata": {"name": "x"}, "spec": {}}
            ]
        },
        catalog={"target_catalog": "redhat/x", "source_tag": "v4.21"},
    )
    with pytest.raises(ClusterResourcesError, match="digest"):
        materialize([unit], ENDPOINT, tmp_path / "out")


def test_materialize_rejects_bad_catalog_source(tmp_path: Path) -> None:
    """A CatalogSource file must hold one CatalogSource."""
    unit = _unit(
        tmp_path,
        "catalog-core",
        {"cs-x.yaml": [{"kind": "ConfigMap"}]},
        catalog={"target_catalog": "redhat/x", "source_tag": "v4.21", "digest": DIGEST},
    )
    with pytest.raises(ClusterResourcesError, match="exactly one CatalogSource"):
        materialize([unit], ENDPOINT, tmp_path / "out")


def test_materialize_missing_meta(tmp_path: Path) -> None:
    """A unit without meta.json fails."""
    unit = tmp_path / "unit"
    (unit / "cluster-resources").mkdir(parents=True)
    with pytest.raises(ClusterResourcesError, match=r"meta\.json"):
        materialize([unit], ENDPOINT, tmp_path / "out")


def test_registries_conf() -> None:
    """registries.conf blocks the source and keeps digest and tag mirrors."""
    sets = [
        _idms(
            "idms-release-0",
            [("quay.io/openshift-release-dev/ocp-release", "reg/release-images")],
        ),
        {
            "kind": "ImageTagMirrorSet",
            "metadata": {"name": "itms-release-0"},
            "spec": {
                "imageTagMirrors": [
                    {
                        "mirrors": ["reg/release-images"],
                        "source": "quay.io/openshift-release-dev/ocp-release",
                    }
                ]
            },
        },
        {"kind": "ConfigMap"},
    ]
    conf = registries_conf(sets)
    assert conf == (
        "[[registry]]\n"
        '  location = "quay.io/openshift-release-dev/ocp-release"\n'
        "  blocked = true\n"
        "\n"
        "  [[registry.mirror]]\n"
        '    location = "reg/release-images"\n'
        '    pull-from-mirror = "digest-only"\n'
        "\n"
        "  [[registry.mirror]]\n"
        '    location = "reg/release-images"\n'
        '    pull-from-mirror = "tag-only"\n'
    )
    assert "blocked" not in registries_conf(sets, blocked=False)


def test_placeholder_cluster_resources(tmp_path: Path) -> None:
    """Only whole endpoint occurrences become the placeholder."""
    path = tmp_path / "idms-oc-mirror.yaml"
    path.write_text(
        f"mirrors:\n- {ENDPOINT}/a\n- {ENDPOINT}x/b\nimage: '{ENDPOINT}'\n",
        encoding="utf-8",
    )
    placeholder_cluster_resources(tmp_path, ENDPOINT)
    assert path.read_text(encoding="utf-8") == (
        f"mirrors:\n- {P}/a\n- {ENDPOINT}x/b\nimage: '{P}'\n"
    )


def test_placeholder_keeps_other_registries(tmp_path: Path) -> None:
    """A registry whose name ends with the endpoint is not replaced."""
    path = tmp_path / "idms-oc-mirror.yaml"
    path.write_text(
        f"mirrors:\n- upstream-{ENDPOINT}/a\n- {ENDPOINT}/b\n", encoding="utf-8"
    )
    placeholder_cluster_resources(tmp_path, ENDPOINT)
    assert (
        path.read_text(encoding="utf-8")
        == f"mirrors:\n- upstream-{ENDPOINT}/a\n- {P}/b\n"
    )


def test_materialize_day2_paths_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Day-2 plugin directories match their unit in any spelling, and unmatched ones fail."""
    unit = _unit(
        tmp_path,
        "images-rhbk",
        {"idms-oc-mirror.yaml": [_idms("idms-generic-0", [("s", f"{P}/m")])]},
    )
    monkeypatch.chdir(tmp_path)
    written = materialize(
        [unit], ENDPOINT, tmp_path / "out", day2_plugins={Path("images-rhbk"): "rhbk"}
    )
    assert written == ["idms-oc-mirror-plugin-rhbk.yaml"]
    with pytest.raises(ClusterResourcesError, match="match no unit"):
        materialize(
            [unit], ENDPOINT, tmp_path / "out2", day2_plugins={tmp_path / "other": "x"}
        )
