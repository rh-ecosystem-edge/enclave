"""Validate plugins against the descriptor schema in an Enclave installation.

Checks are read-only and also cover directory layout, schema property names,
and Ansible task-list syntax. Errors from multiple plugins are reported together.
"""

import re
from collections.abc import Iterator
from pathlib import Path

import yaml
from jsonschema import Draft7Validator  # type: ignore[import-untyped]
from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]

from enclave.utils import enclave_checkout_root

_PLUGIN_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PLUGIN_FILES = {"plugin.yaml", "defaults.yaml"}
_PLUGIN_DIRS = {"tasks", "files", "charts", "templates", "schemas", "test-fixtures"}


class PluginValidationError(ValueError):
    """Raised when an installation or plugin file cannot be validated."""


class InvalidPluginNameError(PluginValidationError):
    """Raised when a requested name cannot identify a plugin directory."""


def validate_plugins(
    enclave_dir: Path | None = None, names: tuple[str, ...] = ()
) -> int:
    """Validate the selected plugins, or every plugin if no names were provided.

    Use the enclosing installation when no directory is given. Return the
    number of plugins checked, or raise PluginValidationError on failure.
    """
    if enclave_dir is None:
        enclave_dir = enclave_checkout_root()
        if enclave_dir is None or not Path.cwd().is_relative_to(enclave_dir):
            raise PluginValidationError(
                "no Enclave installation found; use --enclave-dir"
            )

    try:
        plugin_dirs = _plugin_directories(enclave_dir / "plugins", names)
        validator = _plugin_validator(enclave_dir / "schemas" / "plugin.yaml")
    except OSError as exc:
        raise PluginValidationError(str(exc)) from exc

    errors: list[str] = []
    for plugin_dir in plugin_dirs:
        try:
            errors.extend(_plugin_issues(plugin_dir, validator))
        except (PluginValidationError, OSError) as exc:
            errors.append(str(exc))
    if errors:
        raise PluginValidationError("plugin validation failed:\n" + "\n".join(errors))
    return len(plugin_dirs)


def _read_plugin_yaml(path: Path) -> object:
    """Read YAML without including source contents in parse errors."""
    if path.exists() and not path.is_file():
        raise PluginValidationError(f"{path}: expected a regular file")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PluginValidationError(f"{path}: file not found") from exc
    except OSError as exc:
        raise PluginValidationError(f"{path}: {exc.strerror}") from exc
    except UnicodeError as exc:
        raise PluginValidationError(f"{path}: expected UTF-8 text") from exc
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        location = f":{mark.line + 1}:{mark.column + 1}" if mark is not None else ""
        raise PluginValidationError(f"{path}{location}: invalid YAML") from exc


def _plugin_schema_prefixes(name: str) -> tuple[str, ...]:
    """Return the accepted prefixes for top-level plugin schema properties."""
    first, *rest = re.findall(r"[A-Za-z0-9]+", name)
    first = first.lower()
    if not rest:
        return (first,)
    return (
        "_".join([first, *(part.lower() for part in rest)]),
        first + "".join(part.capitalize() for part in rest),
        first + "".join(part.upper() for part in rest),
    )


def _descriptor_issues(plugin_dir: Path, validator: Draft7Validator) -> Iterator[str]:
    """Check the descriptor schema and its agreement with the directory."""
    name = plugin_dir.name
    descriptor_path = plugin_dir / "plugin.yaml"
    descriptor = _read_plugin_yaml(descriptor_path)
    for error in validator.iter_errors(descriptor):
        match error.validator:
            case "additionalProperties" | "required":
                detail = error.message
            case "enum" | "pattern" | "type":
                detail = f"expected {error.validator} {error.validator_value!r}"
            case _:
                detail = f"violates the {error.validator!r} schema rule"
        yield f"{descriptor_path}: {error.json_path}: {detail}"
    if isinstance(descriptor, dict):
        if "name" in descriptor and descriptor["name"] != name:
            yield f"{descriptor_path}: name must match the directory name {name!r}"
        if "defaults" in descriptor and (plugin_dir / "defaults.yaml").is_file():
            yield f"{descriptor_path}: defaults and defaults.yaml are mutually exclusive"


def _plugin_layout_issues(plugin_dir: Path) -> Iterator[str]:
    """Check the names and types of top-level plugin entries."""
    for entry in sorted(plugin_dir.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.name in _PLUGIN_FILES and entry.is_file():
            continue
        if entry.name in _PLUGIN_DIRS and entry.is_dir():
            continue
        yield f"{entry}: unexpected file or directory"


def _plugin_prefix_issues(plugin_dir: Path) -> Iterator[str]:
    """Check the shape and property names of the optional plugin schemas."""
    prefixes = _plugin_schema_prefixes(plugin_dir.name)
    for filename in ("config.yaml", "defaults.yaml"):
        path = plugin_dir / "schemas" / filename
        if not path.exists():
            continue
        schema = _read_plugin_yaml(path)
        properties = schema.get("properties", {}) if isinstance(schema, dict) else None
        if not isinstance(properties, dict):
            yield f"{path}: expected a schema mapping with an optional properties mapping"
            continue
        for prop in properties:
            if not isinstance(prop, str) or not prop.startswith(prefixes):
                yield f"{path}: property {prop!r} must start with one of {prefixes}"


def _plugin_task_issues(tasks_dir: Path) -> Iterator[str]:
    """Check that each top-level task file contains a YAML list of mappings."""
    for path in sorted(tasks_dir.glob("*.yaml")):
        if path.name.startswith(".") or not path.is_file():
            continue
        tasks = _read_plugin_yaml(path)
        if not isinstance(tasks, list):
            yield f"{path}: expected a YAML list of tasks"
            continue
        for index, task in enumerate(tasks, start=1):
            if not isinstance(task, dict):
                yield f"{path}: task {index} must be a mapping"


def _plugin_issues(plugin_dir: Path, validator: Draft7Validator) -> Iterator[str]:
    """Check a plugin directory and report its validation errors."""
    if not _PLUGIN_NAME.fullmatch(plugin_dir.name):
        yield f"{plugin_dir}: invalid plugin directory name"
        return
    if not plugin_dir.is_dir():
        yield f"{plugin_dir}: plugin directory not found"
        return

    yield from _descriptor_issues(plugin_dir, validator)
    yield from _plugin_layout_issues(plugin_dir)
    yield from _plugin_prefix_issues(plugin_dir)
    yield from _plugin_task_issues(plugin_dir / "tasks")


def _plugin_validator(schema_path: Path) -> Draft7Validator:
    """Load and check the installation's descriptor schema."""
    schema = _read_plugin_yaml(schema_path)
    if not isinstance(schema, dict):
        raise PluginValidationError(f"{schema_path}: expected a schema mapping")
    try:
        Draft7Validator.check_schema(schema)
    except SchemaError as exc:
        raise PluginValidationError(
            f"{schema_path}: invalid JSON Schema: {exc.message}"
        ) from exc
    return Draft7Validator(schema)


def _plugin_directories(plugins_dir: Path, names: tuple[str, ...]) -> list[Path]:
    """Resolve the named plugins or discover all non-hidden plugin directories."""
    if names:
        for name in names:
            if not _PLUGIN_NAME.fullmatch(name):
                raise InvalidPluginNameError(f"invalid plugin name {name!r}")
        return [plugins_dir / name for name in dict.fromkeys(names)]
    return sorted(
        path
        for path in plugins_dir.iterdir()
        if not path.name.startswith(".") and path.is_dir()
    )
