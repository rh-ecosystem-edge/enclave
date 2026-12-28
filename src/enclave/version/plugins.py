"""Plugin versions recorded in the installation history.

Each history entry has a ``plugins`` field holding only the plugins that its
operation touched. A plugin is recorded with up to two parts:

* ``mirrored``: the descriptor's primary channel range per operator package
  (``channel``, ``min``, ``max``), not the complete mirror result: other
  channels a mirror may include (such as ``upgradeFrom``) are not recorded.
  The range runs from the operator's ``init_version`` to its ``version``, or
  is just ``version`` for fresh mirrors.
* ``declared``: the operator versions the operation set for the plugin, per
  operator package, under ``operators``. They are the descriptor's targets,
  not versions read from the cluster.

The values come from the plugin descriptors (``plugins/<name>/plugin.yaml``)
shipped with the running code. Helm chart versions are not recorded, because
they can be templated from plugin configuration. ``target`` says where the
plugin's operators run: ``management`` or ``managed`` (``installOperators:
false``).

:func:`plugin_state` folds a list of entries into the latest recorded
``mirrored`` and ``declared`` parts of each plugin.
"""

import logging
import re
from pathlib import Path
from typing import Any

import yaml

from enclave.utils import package_data_path
from enclave.version.history import RESULT_SUCCESS

logger = logging.getLogger(__name__)

TARGET_MANAGEMENT = "management"
TARGET_MANAGED = "managed"
PLUGIN_PARTS = ("mirrored", "declared")
PLUGIN_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def _load_descriptor(plugins_dir: Path, name: str) -> dict[str, Any] | None:
    """Return the descriptor of plugin ``name``, or None with a warning.

    Names that are not plugin slugs, or whose descriptor resolves outside
    ``plugins_dir``, are rejected.
    """
    if not PLUGIN_NAME_RE.fullmatch(name):
        logger.warning("Not recording plugin %r: invalid plugin name", name)
        return None
    path = plugins_dir / name / "plugin.yaml"
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(plugins_dir.resolve()):
            logger.warning(
                "Not recording plugin %s: %s is outside %s", name, resolved, plugins_dir
            )
            return None
        descriptor = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    except (OSError, RuntimeError, UnicodeDecodeError, yaml.YAMLError) as exc:
        logger.warning("Not recording plugin %s: cannot load %s: %s", name, path, exc)
        return None
    if not isinstance(descriptor, dict):
        logger.warning("Not recording plugin %s: %s is not a mapping", name, path)
        return None
    return descriptor


def _operators(descriptor: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the descriptor's operator entries that have a name and a version."""
    operators = descriptor.get("operators")
    if not isinstance(operators, list):
        return []
    return [
        op
        for op in operators
        if isinstance(op, dict)
        and isinstance(op.get("name"), str)
        and isinstance(op.get("version"), str)
    ]


def _mirrored(operators: list[dict[str, Any]], fresh_mirror: bool) -> dict[str, Any]:
    """Return the mirrored version range of each operator."""
    mirrored: dict[str, Any] = {}
    for op in operators:
        version = op["version"]
        init_version = op.get("init_version")
        minimum = version if fresh_mirror or not init_version else str(init_version)
        mirrored[op["name"]] = {
            "channel": op.get("channel"),
            "min": minimum,
            "max": version,
        }
    return mirrored


def plugin_record(
    name: str,
    *,
    mirrored: bool,
    declared: bool,
    fresh_mirror: bool = False,
    plugins_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Build the history record of plugin ``name`` from its descriptor.

    Returns None (and logs a warning) when the descriptor cannot be loaded, so
    a recording problem never fails an operation that already succeeded.
    """
    descriptor = _load_descriptor(plugins_dir or package_data_path("plugins"), name)
    if descriptor is None:
        return None

    operators = _operators(descriptor)
    record: dict[str, Any] = {
        "type": descriptor.get("type"),
        "target": (
            TARGET_MANAGED
            if descriptor.get("installOperators") is False
            else TARGET_MANAGEMENT
        ),
    }
    if mirrored:
        record["mirrored"] = _mirrored(operators, fresh_mirror)
    if declared:
        record["declared"] = {
            "operators": {op["name"]: op["version"] for op in operators}
        }
    return record


def plugins_field(
    mirrored: list[str],
    declared: list[str],
    *,
    fresh_mirror: bool = False,
    plugins_dir: Path | None = None,
) -> dict[str, Any]:
    """Build the ``plugins`` field of a history entry.

    ``mirrored`` and ``declared`` list the plugins whose content the operation
    mirrored and whose operator versions it set.
    """
    field: dict[str, Any] = {}
    for name in sorted(set(mirrored) | set(declared)):
        record = plugin_record(
            name,
            mirrored=name in mirrored,
            declared=name in declared,
            fresh_mirror=fresh_mirror,
            plugins_dir=plugins_dir,
        )
        if record is not None:
            field[name] = record
    return field


def plugin_state(entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return the latest recorded parts of each plugin across ``entries``.

    ``entries`` are history entries, oldest first. Only successful entries
    count. For each plugin, every part (``mirrored``, ``declared``) comes from
    the newest entry that recorded it; ``<part>_ts`` holds that entry's ``ts``.
    """
    state: dict[str, dict[str, Any]] = {}
    for entry in entries:
        plugins = entry.get("plugins")
        if entry.get("result") != RESULT_SUCCESS or not isinstance(plugins, dict):
            continue
        for name, record in plugins.items():
            if not isinstance(record, dict):
                continue
            current = state.setdefault(name, {})
            for key in ("type", "target"):
                if key in record:
                    current[key] = record[key]
            for part in PLUGIN_PARTS:
                if part in record:
                    current[part] = record[part]
                    current[f"{part}_ts"] = entry.get("ts")
    return state
