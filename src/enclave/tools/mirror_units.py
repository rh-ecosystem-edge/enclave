"""Split the content an installation needs into mirroring units and key them.

A mirroring unit is one oc-mirror imageset that is built, keyed and validated on
its own: one OpenShift release (``ocp-<version>``), the core operator catalog
(``catalog-core``), one plugin catalog (``catalog-<plugin>``), and the core or a
plugin's additional images (``images-core``, ``images-<plugin>``).

The unit key hashes the unit definition (what it selects), the oc-mirror version
and the key schema version. The definition is canonicalized first, so the order
of packages, channels or images never changes the key, and it never contains
deployment-specific values such as registry hosts or credentials.
"""

import hashlib
import json
import operator
from dataclasses import dataclass
from typing import Any

KEY_SCHEMA_VERSION = 1
KEY_LENGTH = 32
ISC_API_VERSION = "mirror.openshift.io/v2alpha1"


class MirrorUnitsError(RuntimeError):
    """Raised when the render input is incomplete or inconsistent."""


@dataclass(frozen=True)
class MirrorUnit:
    """One mirroring unit: its name, kind, key and oc-mirror imageset."""

    name: str
    kind: str
    key: str
    definition: dict[str, Any]
    imageset: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Return the unit as a JSON-serializable dict."""
        return {
            "name": self.name,
            "kind": self.kind,
            "key": self.key,
            "definition": self.definition,
            "imageset": self.imageset,
        }


def _require(data: dict[str, Any], key: str) -> Any:  # ruff: ignore[any-type]
    value = data.get(key)
    if value is None or (isinstance(value, str) and not value):
        raise MirrorUnitsError(f"render input is missing {key!r}")
    return value


def _packages(operators: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the oc-mirror package list for operators, as the imageset template does."""
    packages: list[dict[str, Any]] = []
    for entry in operators:
        names = [entry["name"]]
        if entry.get("csvMirror"):
            names += list(entry.get("csvNames", []))
        packages.extend(
            {
                "name": name,
                "defaultChannel": entry["channel"],
                "channels": [
                    {
                        "name": entry["channel"],
                        "minVersion": entry.get("init_version", entry["version"]),
                        "maxVersion": entry["version"],
                    }
                ],
            }
            for name in names
        )
        packages.extend({"name": pkg} for pkg in entry.get("extraMirrorPackages", []))
    return packages


def _images(names: list[str]) -> list[dict[str, str]]:
    return [{"name": name} for name in names]


def canonicalize(definition: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of an imageset ``mirror`` section with every list sorted."""
    canonical = json.loads(json.dumps(definition))
    for catalog in canonical.get("operators", []):
        for package in catalog.get("packages", []):
            package.get("channels", []).sort(key=operator.itemgetter("name"))
        catalog.get("packages", []).sort(key=operator.itemgetter("name"))
    canonical.get("operators", []).sort(key=operator.itemgetter("targetCatalog"))
    for section in ("additionalImages", "blockedImages"):
        if section in canonical:
            canonical[section] = sorted({i["name"] for i in canonical[section]})
            canonical[section] = _images(canonical[section])
    platform = canonical.get("platform")
    if platform:
        platform.get("channels", []).sort(key=operator.itemgetter("name", "minVersion"))
    return canonical


def unit_key(name: str, definition: dict[str, Any], oc_mirror_version: str) -> str:
    """Return the key of a unit from its definition."""
    payload = json.dumps(
        {
            "key_schema_version": KEY_SCHEMA_VERSION,
            "oc_mirror_version": oc_mirror_version,
            "unit": name,
            "definition": canonicalize(definition),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:KEY_LENGTH]


def _imageset(mirror: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": "ImageSetConfiguration",
        "apiVersion": ISC_API_VERSION,
        "mirror": mirror,
    }


def _make_unit(
    name: str, kind: str, definition: dict[str, Any], oc_mirror_version: str
) -> MirrorUnit:
    key = unit_key(name, definition, oc_mirror_version)
    mirror = canonicalize(definition)
    for catalog in mirror.get("operators", []):
        catalog["targetTag"] = key
    return MirrorUnit(
        name=name,
        kind=kind,
        key=key,
        definition=canonicalize(definition),
        imageset=_imageset(mirror),
    )


def _ocp_definition(version: str) -> dict[str, Any]:
    major_minor = ".".join(version.split(".")[:2])
    return {
        "platform": {
            "channels": [
                {
                    "name": f"stable-{major_minor}",
                    "minVersion": version,
                    "maxVersion": version,
                }
            ],
            "graph": True,
        }
    }


def _catalog_definition(
    catalogs: dict[str, Any],
    *,
    certified: bool,
    target_suffix: str,
    operators: list[dict[str, Any]],
    blocked: list[str],
) -> dict[str, Any]:
    if certified:
        source = _require(catalogs, "certified_operator_catalog")
        version = _require(catalogs, "certified_operator_catalog_version")
        target = _require(catalogs, "mirror_certified_rh_operator_catalog")
    else:
        source = _require(catalogs, "rh_operator_catalog")
        version = _require(catalogs, "rh_operator_catalog_version")
        target = _require(catalogs, "mirror_rh_operator_catalog")
    definition: dict[str, Any] = {
        "operators": [
            {
                "catalog": f"{source}:{version}",
                "targetCatalog": f"redhat/{target}{target_suffix}",
                "packages": _packages(operators),
            }
        ]
    }
    if blocked:
        definition["blockedImages"] = _images(blocked)
    return definition


def _images_definition(additional: list[str], blocked: list[str]) -> dict[str, Any]:
    definition: dict[str, Any] = {"additionalImages": _images(additional)}
    if blocked:
        definition["blockedImages"] = _images(blocked)
    return definition


def render_units(
    data: dict[str, Any], plugins_only: list[str] | None = None
) -> list[MirrorUnit]:
    """Return the mirroring units the render input requires.

    ``data`` holds the values Ansible resolved for the installation:
    ``oc_mirror_version``, ``openshift_versions``, ``catalogs``, ``operators``,
    ``core_additional_images``, ``core_blocked_images`` and ``plugins`` (each with
    ``name``, optional ``catalog``, ``operators``, ``additionalImages`` including
    Helm-extracted images, and ``blockedImages``). When ``plugins_only`` is set,
    only the units of those plugins are returned.
    """
    oc_mirror_version = str(_require(data, "oc_mirror_version"))
    catalogs = _require(data, "catalogs")
    core_blocked = list(data.get("core_blocked_images", []))
    units: list[MirrorUnit] = []

    if plugins_only is None:
        units.extend(
            _make_unit(
                f"ocp-{version}", "ocp", _ocp_definition(version), oc_mirror_version
            )
            for version in sorted(set(_require(data, "openshift_versions")))
        )
        units.append(
            _make_unit(
                "catalog-core",
                "catalog",
                _catalog_definition(
                    catalogs,
                    certified=False,
                    target_suffix="",
                    operators=list(data.get("operators", [])),
                    blocked=core_blocked,
                ),
                oc_mirror_version,
            )
        )
        if data.get("core_additional_images"):
            units.append(
                _make_unit(
                    "images-core",
                    "images",
                    _images_definition(
                        list(data["core_additional_images"]), core_blocked
                    ),
                    oc_mirror_version,
                )
            )

    known = {plugin["name"] for plugin in data.get("plugins", [])}
    missing = sorted(set(plugins_only or []) - known)
    if missing:
        raise MirrorUnitsError(f"unknown plugins in render input: {missing}")

    for plugin in sorted(data.get("plugins", []), key=operator.itemgetter("name")):
        name = plugin["name"]
        if plugins_only is not None and name not in plugins_only:
            continue
        blocked = core_blocked + list(plugin.get("blockedImages", []))
        if plugin.get("operators"):
            units.append(
                _make_unit(
                    f"catalog-{name}",
                    "catalog",
                    _catalog_definition(
                        catalogs,
                        certified=plugin.get("catalog") == "certified",
                        target_suffix=f"-{name}",
                        operators=list(plugin["operators"]),
                        blocked=blocked,
                    ),
                    oc_mirror_version,
                )
            )
        if plugin.get("additionalImages"):
            units.append(
                _make_unit(
                    f"images-{name}",
                    "images",
                    _images_definition(list(plugin["additionalImages"]), blocked),
                    oc_mirror_version,
                )
            )
    return units
