"""Materialize the cluster resources of selected units with LZ mode names.

The unit metadata stores the ``cluster-resources/`` oc-mirror generated for each
unit, with a placeholder instead of the registry endpoint. This module turns the
selected units into the files LZ mode produces, so every consumer reads the same
names in both modes:

- IDMS/ITMS of the units required by the config are merged into
  ``idms-oc-mirror.yaml`` / ``itms-oc-mirror.yaml`` keeping oc-mirror's object
  names; the units of a plugin deployed on day 2 go to
  ``*-oc-mirror-plugin-<name>.yaml`` with a ``-plugin-<name>`` suffix. Every
  source gets ``mirrorSourcePolicy: NeverContactSource``, and entries of the
  objects already on the cluster are kept, so applying never drops a mapping.
- CatalogSources are named ``cs-<targetCatalog>-v<x>-<y>`` after the catalog
  source tag and reference the validated catalog by digest.
- Release signature ConfigMaps of every OCP unit are merged into one.

It also renders registries.conf files from mirror sets, with every source
blocked so a mirror miss fails instead of reaching the source registry.
"""

import json
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

import yaml

ENDPOINT_PLACEHOLDER = "@@ENCLAVE_REGISTRY@@"
NEVER_CONTACT_SOURCE = "NeverContactSource"
MIRROR_SET_KINDS = {
    "ImageDigestMirrorSet": ("idms", "imageDigestMirrors"),
    "ImageTagMirrorSet": ("itms", "imageTagMirrors"),
}
SIGNATURE_CONFIGMAP = "signature-configmap.yaml"


class ClusterResourcesError(RuntimeError):
    """Raised when unit cluster resources are missing or inconsistent."""


def _load_docs(path: Path, endpoint: str) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8").replace(ENDPOINT_PLACEHOLDER, endpoint)
        return [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
    except (OSError, yaml.YAMLError) as exc:
        raise ClusterResourcesError(f"cannot read {path}: {exc}") from exc


def _dump(docs: list[dict[str, Any]]) -> str:
    return yaml.safe_dump_all(docs, sort_keys=False, explicit_start=True)


def catalog_source_name(target_catalog: str, source_tag: str) -> str:
    """Return the LZ mode CatalogSource name for a catalog and its source tag."""
    return f"cs-{target_catalog.rsplit('/', 1)[-1]}-{source_tag.replace('.', '-')}"


def _merge_entries(
    merged: "OrderedDict[str, list[str]]", entries: list[dict[str, Any]]
) -> None:
    for entry in entries:
        mirrors = merged.setdefault(entry["source"], [])
        mirrors.extend(m for m in entry.get("mirrors", []) if m not in mirrors)


def merge_mirror_sets(
    docs: list[dict[str, Any]],
    existing: list[dict[str, Any]] | None = None,
    suffix: str = "",
) -> dict[str, list[dict[str, Any]]]:
    """Merge IDMS/ITMS objects by name, keep existing entries, block every source.

    ``docs`` carry oc-mirror's object names; the merged objects are named with
    ``suffix`` appended. Entries of ``existing`` objects with the same resulting
    name are kept. Returns ``{"idms": [...], "itms": [...]}``.
    """
    merged: dict[tuple[str, str], OrderedDict[str, list[str]]] = {}
    for doc in docs:
        kind = doc.get("kind")
        if kind in MIRROR_SET_KINDS:
            _, field = MIRROR_SET_KINDS[kind]
            _merge_entries(
                merged.setdefault(
                    (kind, doc["metadata"]["name"] + suffix), OrderedDict()
                ),
                (doc.get("spec") or {}).get(field) or [],
            )
    for doc in existing or []:
        key = (doc.get("kind"), doc.get("metadata", {}).get("name"))
        if key in merged:
            _, field = MIRROR_SET_KINDS[key[0]]
            _merge_entries(merged[key], (doc.get("spec") or {}).get(field) or [])

    result: dict[str, list[dict[str, Any]]] = {"idms": [], "itms": []}
    for (kind, name), entries in sorted(merged.items()):
        prefix, field = MIRROR_SET_KINDS[kind]
        result[prefix].append({
            "apiVersion": "config.openshift.io/v1",
            "kind": kind,
            "metadata": {"name": name},
            "spec": {
                field: [
                    {
                        "mirrors": mirrors,
                        "mirrorSourcePolicy": NEVER_CONTACT_SOURCE,
                        "source": source,
                    }
                    for source, mirrors in entries.items()
                ]
            },
        })
    return result


def _merge_signatures(configmaps: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not configmaps:
        return None
    merged = json.loads(json.dumps(configmaps[0]))
    for configmap in configmaps[1:]:
        merged.setdefault("binaryData", {}).update(configmap.get("binaryData") or {})
        merged.setdefault("data", {}).update(configmap.get("data") or {})
    return merged


def materialize(
    unit_dirs: list[Path],
    endpoint: str,
    output: Path,
    *,
    existing_mirror_sets: list[dict[str, Any]] | None = None,
    day2_plugins: dict[Path, str] | None = None,
) -> list[str]:
    """Write the cluster resources of ``unit_dirs`` to ``output`` with LZ names.

    Each unit directory holds ``meta.json`` and ``cluster-resources/``.
    ``day2_plugins`` maps the unit directories of plugins deployed on day 2 to the
    plugin name. Returns the written file names.
    """
    output.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    core_sets: list[dict[str, Any]] = []
    plugin_sets: dict[str, list[dict[str, Any]]] = {}
    signatures: list[dict[str, Any]] = []

    plugins = {path.resolve(): name for path, name in (day2_plugins or {}).items()}
    unmatched = set(plugins) - {path.resolve() for path in unit_dirs}
    if unmatched:
        raise ClusterResourcesError(
            f"day-2 plugin directories match no unit directory: {sorted(map(str, unmatched))}"
        )
    for unit_dir in unit_dirs:
        plugin = plugins.get(unit_dir.resolve())
        mirror_sets = plugin_sets.setdefault(plugin, []) if plugin else core_sets
        written += _collect_unit(unit_dir, endpoint, output, mirror_sets, signatures)

    existing = existing_mirror_sets or []
    outputs = {"": merge_mirror_sets(core_sets, existing)}
    for plugin, docs in plugin_sets.items():
        outputs[f"-plugin-{plugin}"] = merge_mirror_sets(
            docs, existing, suffix=f"-plugin-{plugin}"
        )
    for suffix, sets in outputs.items():
        for prefix, docs in sets.items():
            if docs:
                file_name = f"{prefix}-oc-mirror{suffix}.yaml"
                (output / file_name).write_text(_dump(docs), encoding="utf-8")
                written.append(file_name)

    merged = _merge_signatures(signatures)
    if merged is not None:
        (output / SIGNATURE_CONFIGMAP).write_text(_dump([merged]), encoding="utf-8")
        written.append(SIGNATURE_CONFIGMAP)
    return sorted(written)


def _collect_unit(
    unit_dir: Path,
    endpoint: str,
    output: Path,
    mirror_sets: list[dict[str, Any]],
    signatures: list[dict[str, Any]],
) -> list[str]:
    """Write a unit's CatalogSources and collect its mirror sets and signatures."""
    try:
        meta = json.loads((unit_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ClusterResourcesError(f"cannot read {unit_dir}/meta.json: {exc}") from exc
    written: list[str] = []
    for path in sorted((unit_dir / "cluster-resources").glob("*.yaml")):
        if path.name.startswith(("idms-", "itms-")):
            mirror_sets.extend(_load_docs(path, endpoint))
        elif path.name.startswith("cs-"):
            written.append(_write_catalog_source(path, meta, endpoint, output))
        elif path.name == SIGNATURE_CONFIGMAP:
            signatures.extend(_load_docs(path, endpoint))
    return written


def _write_catalog_source(
    path: Path, meta: dict[str, Any], endpoint: str, output: Path
) -> str:
    catalog = meta.get("catalog") or {}
    for key in ("target_catalog", "source_tag", "digest"):
        if not catalog.get(key):
            raise ClusterResourcesError(
                f"unit {meta.get('unit')!r} metadata has no catalog {key}"
            )
    docs = _load_docs(path, endpoint)
    if len(docs) != 1 or docs[0].get("kind") != "CatalogSource":
        raise ClusterResourcesError(f"{path} must hold exactly one CatalogSource")
    source = docs[0]
    name = catalog_source_name(catalog["target_catalog"], catalog["source_tag"])
    source["metadata"]["name"] = name
    source["spec"]["image"] = (
        f"{endpoint}/{catalog['target_catalog']}@{catalog['digest']}"
    )
    file_name = f"{name}.yaml"
    (output / file_name).write_text(_dump([source]), encoding="utf-8")
    return file_name


def registries_conf(mirror_sets: list[dict[str, Any]], *, blocked: bool = True) -> str:
    """Render a containers registries.conf from IDMS/ITMS objects.

    IDMS entries become ``digest-only`` mirrors and ITMS entries ``tag-only``
    mirrors. With ``blocked`` every source is blocked: the mirrors are used and the
    source is never contacted.
    """
    by_source: OrderedDict[str, list[tuple[str, str]]] = OrderedDict()
    for doc in mirror_sets:
        kind = doc.get("kind")
        if kind not in MIRROR_SET_KINDS:
            continue
        _, field = MIRROR_SET_KINDS[kind]
        pull_from = "digest-only" if kind == "ImageDigestMirrorSet" else "tag-only"
        for entry in (doc.get("spec") or {}).get(field) or []:
            mirrors = by_source.setdefault(entry["source"], [])
            for mirror in entry.get("mirrors") or []:
                if (mirror, pull_from) not in mirrors:
                    mirrors.append((mirror, pull_from))

    lines: list[str] = []
    for source in sorted(by_source):
        lines += ["[[registry]]", f'  location = "{source}"']
        if blocked:
            lines.append("  blocked = true")
        for mirror, pull_from in by_source[source]:
            lines += [
                "",
                "  [[registry.mirror]]",
                f'    location = "{mirror}"',
                f'    pull-from-mirror = "{pull_from}"',
            ]
        lines.append("")
    return "\n".join(lines)


def placeholder_cluster_resources(directory: Path, endpoint: str) -> None:
    """Replace the registry endpoint with the placeholder in a unit's resources."""
    # Only whole references: the endpoint not preceded by a host character, and
    # followed by "/", a quote, whitespace or the end of the line.
    pattern = re.compile(
        r"(?<![A-Za-z0-9.-])" + re.escape(endpoint) + r"(?=[/\s\"']|$)", re.MULTILINE
    )
    for path in directory.glob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        path.write_text(pattern.sub(ENDPOINT_PLACEHOLDER, text), encoding="utf-8")
