"""Click commands for OSAC CI tooling."""

from pathlib import Path

import click

from enclave_ci.osac.chart import (
    ChartResolutionError,
    list_tags,
    load_tags_file,
    select_chart_version,
)


@click.group()
def cli() -> None:
    """OSAC-related CI tooling."""


@cli.command("resolve-chart-version")
@click.option(
    "--line",
    required=True,
    metavar="MAJOR.MINOR",
    help="OSAC chart release line, e.g. 0.4.",
)
@click.option(
    "--tags-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Read skopeo list-tags JSON from this file instead of querying the registry.",
)
def resolve_chart_version(line: str, tags_file: Path | None) -> None:
    """Print the newest chart version for a release line."""
    try:
        tags = load_tags_file(tags_file) if tags_file is not None else list_tags()
        version = select_chart_version(tags, line)
    except (ChartResolutionError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(version)
