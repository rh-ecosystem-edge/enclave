"""Click commands for ``enclave tools``."""

import logging
import sys
from pathlib import Path
from typing import Any

import click
import yaml

from enclave.tools.add_enabled_plugin import (
    AddEnabledPluginError,
    add_enabled_plugin as add_enabled_plugin_helper,
)
from enclave.tools.cert_utils import pem_blocks
from enclave.tools.check_certificate_authority import (
    CertificateAuthorityError,
    check_certificate_authority as check_certificate_authority_helper,
)
from enclave.tools.check_certificate_chains import (
    CertificateValidationError,
    check_certificate_chains as check_certificate_chains_helper,
)
from enclave.tools.node_image_digests import main as collect_node_image_digests_main
from enclave.tools.quay_registry_ca import main as quay_registry_ca_main
from enclave.tools.system_ca import find_system_ca_for_chain
from enclave.tools.validate_plugin import (
    InvalidPluginNameError,
    PluginValidationError,
    validate_plugins,
)
from enclave.utils import KubeconfigGroup, find_plugin_descriptor, package_data_path

logger = logging.getLogger(__name__)


def _load_certs_config(config_path: str) -> dict[str, Any]:
    """Load the certificate settings as a YAML mapping and report errors through Click."""
    try:
        raw = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except OSError as exc:
        raise click.ClickException(f"cannot read {config_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise click.ClickException(f"cannot parse {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise click.ClickException(
            f"{config_path}: expected a YAML mapping, got {type(raw).__name__}"
        )
    return raw


@click.group(cls=KubeconfigGroup)
def cli() -> None:
    """Enclave tools CLI."""


@cli.command("resolve-quay-registry-ca", no_args_is_help=True)
@click.option("--hostname", required=True, help="Quay registry route hostname.")
@click.option(
    "--oc",
    default="oc",
    show_default=True,
    help="Path to the oc binary.",
)
@click.option(
    "--ca-pem",
    default=None,
    help="PEM-encoded CA certificate to complete an incomplete TLS chain.",
)
@click.option(
    "--certificates-config",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to certificates.yaml; sslCACertificate is used to complete the TLS chain.",
)
def resolve_quay_registry_ca(
    hostname: str, oc: str, ca_pem: str | None, certificates_config: str | None
) -> None:
    """Print the CA PEM that trusts the Quay registry route TLS certificate."""
    if ca_pem is not None and certificates_config is not None:
        raise click.UsageError(
            "--ca-pem and --certificates-config are mutually exclusive"
        )
    resolved_ca_pem = ca_pem or ""
    if certificates_config is not None:
        raw = _load_certs_config(certificates_config)
        ca_raw = raw.get("sslCACertificate")
        resolved_ca_pem = (ca_raw if isinstance(ca_raw, str) else "").strip()
    if ca_pem is not None and not ca_pem.strip():
        raise click.BadParameter("must not be empty", param_hint="--ca-pem")
    try:
        quay_registry_ca_main(hostname, oc=oc, ca_pem=resolved_ca_pem)
    except RuntimeError as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command("collect-node-image-digests", no_args_is_help=True)
@click.option("--node", required=True, help="Node name.")
@click.option(
    "--oc",
    default="oc",
    show_default=True,
    help="Path to the oc binary.",
)
@click.option(
    "--exclude-contains",
    default=None,
    help="JSON array of substrings; matching digest refs are skipped.",
)
@click.option(
    "--raw-output-file",
    default=None,
    help="File path for raw oc debug/crictl output when no digest refs are collected.",
)
def collect_node_image_digests(
    node: str,
    oc: str,
    exclude_contains: str | None,
    raw_output_file: str | None,
) -> None:
    """Collect digest pull specs from images on a node via oc debug + crictl."""
    try:
        collect_node_image_digests_main(
            node,
            oc=oc,
            exclude_contains_raw=exclude_contains,
            raw_output_file=raw_output_file,
        )
    except (TimeoutError, ValueError, TypeError) as exc:
        raise click.ClickException(str(exc)) from exc


@cli.command("check-certificate-chains")
@click.argument("cert_type", type=click.Choice(["api", "ingress", "ironic"]))
@click.option(
    "--config",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to certificates.yaml.",
)
@click.option(
    "--hostname",
    "hostnames",
    multiple=True,
    required=False,
    help="Hostname the cert must cover (exact or wildcard). Repeat for multiple names. Required for api/ingress/ironic.",
)
def check_certificate_chains(
    cert_type: str,
    config: str,
    hostnames: tuple[str, ...],
) -> None:
    """Check certificate expiry, SAN coverage, and chain completeness.

    api/ingress verify chain completeness; ironic does leaf checks only.
    """
    try:
        check_certificate_chains_helper(
            config, cert_type=cert_type, hostnames=list(hostnames)
        )
    except CertificateValidationError as exc:
        logger.error("%s", exc)  # ruff: ignore[error-instead-of-exception] — traceback is unwanted for user-facing errors
        sys.exit(1)


@cli.command("check-certificate-authority")
@click.option(
    "--ca-pem",
    default=None,
    help="Inline PEM CA certificate or bundle to validate.",
)
@click.option(
    "--file",
    "config_path",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="YAML config file holding the PEM CA bundle (used with --key).",
)
@click.option(
    "--key",
    default=None,
    help="Config key holding the PEM CA bundle (used with --file).",
)
def check_certificate_authority(
    ca_pem: str | None, config_path: str | None, key: str | None
) -> None:
    """Check that a CA certificate or bundle is valid (parses, unexpired, CA:TRUE)."""
    if ca_pem is not None:
        if config_path is not None or key is not None:
            raise click.UsageError("--ca-pem cannot be combined with --file or --key")
        if not ca_pem.strip():
            raise click.BadParameter("must not be empty", param_hint="--ca-pem")
        pem, field = ca_pem.strip(), "ca-pem"
    else:
        if config_path is None or key is None:
            raise click.UsageError(
                "either --ca-pem or both --file and --key are required"
            )
        raw = _load_certs_config(config_path)
        value = raw.get(key)
        if value is None or (isinstance(value, str) and not value.strip()):
            logger.info("%s: no certificate configured; skipping", key)
            return
        if not isinstance(value, str):
            raise click.ClickException(
                f"{key}: expected a string value, got {type(value).__name__}"
            )
        pem, field = value.strip(), key
    try:
        check_certificate_authority_helper(field, pem)
    except CertificateAuthorityError as exc:
        logger.error("%s", exc)  # ruff: ignore[error-instead-of-exception] — traceback is unwanted for user-facing errors
        sys.exit(1)


@cli.command("get-root-ca")
@click.option(
    "--config",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to certificates.yaml; sslAPICertificateFullChain or sslIngressCertificateFullChain is used.",
)
@click.option(
    "--chain-pem",
    default=None,
    help="Inline PEM of the certificate fullchain to look up.",
)
def get_root_ca(config: str | None, chain_pem: str | None) -> None:
    """Print the root CA PEM from the RHEL 10 system trust store that signs the given chain."""
    if config is not None and chain_pem is not None:
        raise click.UsageError("--config and --chain-pem are mutually exclusive")
    if config is None and chain_pem is None:
        raise click.UsageError("one of --config or --chain-pem is required")
    resolved_chain = chain_pem or ""
    if config is not None:
        raw = _load_certs_config(config)
        api_chain = raw.get("sslAPICertificateFullChain")
        ingress_chain = raw.get("sslIngressCertificateFullChain")
        resolved_chain = (
            (api_chain if isinstance(api_chain, str) else None)
            or (ingress_chain if isinstance(ingress_chain, str) else None)
            or ""
        )
        if not resolved_chain:
            raise click.ClickException(
                f"{config}: sslAPICertificateFullChain and sslIngressCertificateFullChain are both unset or empty"
            )
    try:
        ca_pem = find_system_ca_for_chain(resolved_chain)
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if ca_pem is None:
        raise click.ClickException("no matching CA found in system trust store")
    click.echo(ca_pem, nl=False)


@cli.command("check-root-ca")
@click.option(
    "--config",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to certificates.yaml.",
)
def check_root_ca(config: str) -> None:
    """Check that a root CA is available for the configured certificate chains."""
    raw = _load_certs_config(config)
    api_chain = raw.get("sslAPICertificateFullChain")
    ingress_chain = raw.get("sslIngressCertificateFullChain")
    chain_pem = (
        (api_chain if isinstance(api_chain, str) else None)
        or (ingress_chain if isinstance(ingress_chain, str) else None)
        or ""
    )
    if not chain_pem:
        logger.info("No TLS certificate chains configured; skipping root CA check.")
        return
    ca_raw = raw.get("sslCACertificate")
    ca_pem = (ca_raw if isinstance(ca_raw, str) else "").strip()
    if ca_pem:
        if not pem_blocks(ca_pem):
            raise click.ClickException(
                "sslCACertificate contains no valid PEM certificate blocks"
            )
        return
    try:
        ca_result = find_system_ca_for_chain(chain_pem)
    except (ValueError, RuntimeError) as exc:
        raise click.ClickException(str(exc)) from exc
    if ca_result is None:
        raise click.ClickException(
            "sslCACertificate is not set and no matching CA was found in the "
            "system trust store (/etc/pki/tls/certs/ca-bundle.crt). "
            "Set sslCACertificate in certificates.yaml."
        )


@cli.command("add-enabled-plugin")
@click.option(
    "--config",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="Path to the enclave global config (config/global.yaml).",
)
@click.option(
    "--plugin",
    required=True,
    help="Plugin name to add to the enabled_plugins list.",
)
def add_enabled_plugin(config: str, plugin: str) -> None:
    """Record a plugin in enabled_plugins in the global config, preserving comments."""
    find_plugin_descriptor(package_data_path("plugins"), plugin)
    try:
        changed = add_enabled_plugin_helper(Path(config), plugin)
    except AddEnabledPluginError as exc:
        raise click.ClickException(str(exc)) from exc
    if changed:
        click.echo(f"[UPDATE] added {plugin!r} to enabled_plugins in {config}")
    else:
        click.echo(f"[OK] {plugin!r} already in enabled_plugins in {config}")


@cli.command("validate-plugin")
@click.option(
    "--all", "all_plugins", is_flag=True, help="Validate all plugin directories."
)
@click.option(
    "--name", "names", multiple=True, help="Plugin directory name. Repeatable."
)
@click.option(
    "--enclave-dir",
    type=click.Path(file_okay=False, path_type=Path),
    help="Enclave installation directory. Defaults to the enclosing installation.",
)
def validate_plugin(
    all_plugins: bool, names: tuple[str, ...], enclave_dir: Path | None
) -> None:
    """Validate plugin descriptors and directory structure offline."""
    if all_plugins == bool(names):
        raise click.UsageError("specify either --all or one or more --name options")
    try:
        count = validate_plugins(enclave_dir, names)
    except InvalidPluginNameError as exc:
        raise click.BadParameter(str(exc), param_hint="--name") from exc
    except PluginValidationError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(f"Validated {count} plugin(s)")


check_certificate_chains.no_kubeconfig = True  # type: ignore[attr-defined]
check_certificate_authority.no_kubeconfig = True  # type: ignore[attr-defined]
get_root_ca.no_kubeconfig = True  # type: ignore[attr-defined]
check_root_ca.no_kubeconfig = True  # type: ignore[attr-defined]
add_enabled_plugin.no_kubeconfig = True  # type: ignore[attr-defined]
validate_plugin.no_kubeconfig = True  # type: ignore[attr-defined]

if __name__ == "__main__":
    cli()
