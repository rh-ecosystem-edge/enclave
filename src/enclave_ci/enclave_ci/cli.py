"""Unified CLI entry point for the enclave-ci tooling."""

import click

from enclave_ci.ansible_collections_checksums import (
    cli as ansible_collections_checksums_cli,
)
from enclave_ci.catalog_upgrade import cli as catalog_upgrade_cli
from enclave_ci.cert_gen.main import cli as cert_gen_cli
from enclave_ci.environment.cli import cli as environment_cli
from enclave_ci.osac.cli import cli as osac_cli
from enclave_ci.verify.cli import cli as verify_cli


@click.group()
def cli() -> None:
    """Red Hat Sovereign Enclave CI tooling."""


cli.add_command(cert_gen_cli, name="cert-gen")
cli.add_command(environment_cli, name="environment")
cli.add_command(catalog_upgrade_cli, name="operator-upgrade-check")
cli.add_command(osac_cli, name="osac")
cli.add_command(ansible_collections_checksums_cli, name="update-collection-checksums")
cli.add_command(verify_cli, name="verify")
