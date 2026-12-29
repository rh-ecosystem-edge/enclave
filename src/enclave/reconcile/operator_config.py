"""Read and validate Enclave operator definitions."""

from pathlib import Path
from typing import NamedTuple

import click
import yaml


class OperatorEntry(NamedTuple):
    """Validated operator definition."""

    name: str
    version: str
    namespace: str
    csv_names: list[str]
    channel: str | None
    csv_mirror: bool = False


def read_operator_config(path: Path) -> dict[str, object]:
    """Read a YAML mapping containing operator configuration."""
    try:
        with path.open(encoding="utf-8") as stream:
            config = yaml.safe_load(stream)
    except yaml.YAMLError as exc:
        raise click.ClickException(f"Failed to parse {path}") from exc
    if not isinstance(config, dict):
        raise click.ClickException(f"{path} must be a mapping")
    return config


def validate_operator_entries(
    operators: object, source: str, *, require_namespace: bool = True
) -> list[OperatorEntry]:
    """Validate operator entries and supply the default CSV base name."""
    if not isinstance(operators, list) or not operators:
        raise click.ClickException(f"{source} defines no operators")

    validated: list[OperatorEntry] = []
    for idx, op in enumerate(operators):
        if not isinstance(op, dict):
            raise click.ClickException(
                f"{source}: operator entry {idx} is not a mapping"
            )
        for field in ("name", "version", "namespace"):
            value = op.get(field)
            if field == "namespace" and value is None and not require_namespace:
                continue
            if not isinstance(value, str) or not value.strip():
                raise click.ClickException(
                    f"{source}: operator entry {idx} has invalid or missing "
                    f"'{field}': {value!r}"
                )
        channel = op.get("channel")
        if channel is not None and (
            not isinstance(channel, str) or not channel.strip()
        ):
            raise click.ClickException(
                f"{source}: operator entry {idx} has invalid 'channel': {channel!r}"
            )
        csv_names = op.get("csvNames")
        if csv_names is not None and (
            not isinstance(csv_names, list)
            or not all(isinstance(n, str) and n.strip() for n in csv_names)
        ):
            raise click.ClickException(
                f"{source}: operator entry {idx} has invalid 'csvNames': must be "
                "a list of non-blank strings"
            )
        csv_mirror = op.get("csvMirror", False)
        if not isinstance(csv_mirror, bool):
            raise click.ClickException(
                f"{source}: operator entry {idx} has invalid 'csvMirror': "
                f"{csv_mirror!r}"
            )
        validated.append(
            OperatorEntry(
                op["name"],
                op["version"],
                op.get("namespace") or "",
                csv_names or [op["name"]],
                channel,
                csv_mirror,
            )
        )
    return validated
