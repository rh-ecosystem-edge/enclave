"""Mirror the selected units from the external registry to Quay Enterprise.

Catalog and image units are mirrored with oc-mirror from an imageset built from
the selected unit metadata: catalogs referenced by the validated digest and
published under their source tag (the names LZ mode gives them in Quay
Enterprise), and the listed additional images.

OCP units are not mirrored with oc-mirror's platform section, which queries the
Cincinnati graph and reads the release from its source. Their release image,
component images and graph image are copied by digest from the external
registry to the Quay Enterprise repositories LZ mode uses, and the matching
release mirror sets are generated.
"""

import json
from pathlib import Path
from typing import Any

import yaml

from enclave.tools.cluster_resources import ENDPOINT_PLACEHOLDER
from enclave.tools.image_presence import (
    load_mirror_rules,
    pull_location,
    read_release_components,
)
from enclave.tools.mirror_units import ISC_API_VERSION
from enclave.tools.unit_metadata import read_meta

RELEASE_SOURCE = "quay.io/openshift-release-dev/ocp-release"
COMPONENT_SOURCE = "quay.io/openshift-release-dev/ocp-v4.0-art-dev"


class QuayMirrorError(RuntimeError):
    """Raised when the selected units cannot be read."""


def _selected(path: Path, units: list[str] | None) -> list[tuple[dict[str, Any], Path]]:
    try:
        outcomes = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise QuayMirrorError(f"cannot read {path}: {exc}") from exc
    selected: list[tuple[dict[str, Any], Path]] = []
    for outcome in outcomes:
        if units is not None and outcome["unit"] not in units:
            continue
        if not outcome.get("directory"):
            raise QuayMirrorError(f"unit {outcome['unit']} has no selected metadata")
        directory = Path(outcome["directory"])
        selected.append((read_meta(directory / "meta.json"), directory))
    return selected


def internal_imageset(
    selected_path: Path, endpoint: str, units: list[str] | None = None
) -> dict[str, Any]:
    """Return the oc-mirror imageset that mirrors the selected catalog and image units."""
    mirror: dict[str, Any] = {}
    blocked: set[str] = set()
    for meta, _ in _selected(selected_path, units):
        definition = meta["imageset"]["mirror"]
        blocked |= {i["name"] for i in definition.get("blockedImages", [])}
        if meta["kind"] == "catalog":
            catalog = meta["catalog"]
            for entry in definition.get("operators", []):
                mirror.setdefault("operators", []).append({
                    "catalog": f"{endpoint}/{catalog['target_catalog']}@{catalog['digest']}",
                    "targetCatalog": catalog["target_catalog"],
                    "targetTag": catalog["source_tag"],
                    "packages": entry.get("packages", []),
                })
        elif meta["kind"] == "images":
            mirror.setdefault("additionalImages", []).extend(
                definition.get("additionalImages", [])
            )
    if blocked:
        mirror["blockedImages"] = [{"name": name} for name in sorted(blocked)]
    return {
        "kind": "ImageSetConfiguration",
        "apiVersion": ISC_API_VERSION,
        "mirror": mirror,
    }


def _unit_rules_file(directory: Path, endpoint: str, work: Path) -> Path:
    docs: list[Any] = []
    for path in sorted((directory / "cluster-resources").glob("i[dt]ms-*.yaml")):
        text = path.read_text(encoding="utf-8").replace(ENDPOINT_PLACEHOLDER, endpoint)
        docs += list(yaml.safe_load_all(text))
    rules = work / f"{directory.parent.name}-rules.yaml"
    rules.write_text(yaml.safe_dump_all(docs), encoding="utf-8")
    return rules


def release_copies(
    selected_path: Path, endpoint: str, quay: str, work: Path
) -> list[tuple[str, str]]:
    """Return ``(source, destination)`` copies of the selected OCP units to Quay.

    The release info of each unit is read from the validation work directory
    (``<metadata directory>.check/release-info.json``).
    """
    work.mkdir(parents=True, exist_ok=True)
    copies: list[tuple[str, str]] = []
    graphs: list[tuple[str, str]] = []
    for meta, directory in _selected(selected_path, None):
        if meta["kind"] != "ocp":
            continue
        rules = load_mirror_rules([_unit_rules_file(directory, endpoint, work)])
        release = f"{RELEASE_SOURCE}@{meta['release']['digest']}"
        info = Path(f"{directory}.check") / "release-info.json"
        references = [release, *read_release_components(info)]
        for reference in references:
            source = pull_location(reference, rules)
            if source is None:
                raise QuayMirrorError(f"{meta['unit']}: no mirror for {reference}")
            digest = reference.split("@", 1)[1]
            if reference == release:
                destination = f"{quay}/openshift/release-images:{meta['release']['version']}-x86_64"
            else:
                destination = f"{quay}/openshift/release:{digest.replace(':', '-')}"
            copies.append((source, destination))
        if meta.get("graph_image_digest"):
            graphs.append((str(meta.get("built_at", "")), meta["graph_image_digest"]))
    # One graph image under the tag OSUS reads: the one of the newest OCP unit build,
    # whose graph data includes what the older builds had.
    if graphs:
        _, digest = max(graphs)
        copies.append((
            f"{endpoint}/openshift/graph-image@{digest}",
            f"{quay}/openshift/graph-image:latest",
        ))
    return sorted(set(copies))


def release_mirror_sets(quay: str) -> dict[str, dict[str, Any]]:
    """Return the release IDMS/ITMS pointing at Quay Enterprise, with oc-mirror's names."""
    return {
        "idms": {
            "apiVersion": "config.openshift.io/v1",
            "kind": "ImageDigestMirrorSet",
            "metadata": {"name": "idms-release-0"},
            "spec": {
                "imageDigestMirrors": [
                    {
                        "mirrors": [f"{quay}/openshift/release"],
                        "source": COMPONENT_SOURCE,
                    },
                    {
                        "mirrors": [f"{quay}/openshift/release-images"],
                        "source": RELEASE_SOURCE,
                    },
                ]
            },
        },
        "itms": {
            "apiVersion": "config.openshift.io/v1",
            "kind": "ImageTagMirrorSet",
            "metadata": {"name": "itms-release-0"},
            "spec": {
                "imageTagMirrors": [
                    {
                        "mirrors": [f"{quay}/openshift/release-images"],
                        "source": RELEASE_SOURCE,
                    }
                ]
            },
        },
    }
