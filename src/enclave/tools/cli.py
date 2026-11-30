"""Click commands for ``enclave tools``."""

import json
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
from enclave.tools.check_certificate_chains import (
    CertificateValidationError,
    check_certificate_chains as check_certificate_chains_helper,
)
from enclave.tools.cluster_resources import (
    ClusterResourcesError,
    materialize,
    placeholder_cluster_resources,
    registries_conf,
)
from enclave.tools.image_presence import (
    ImagePresenceError,
    check_presence,
    load_mirror_rules,
    read_mapping_sources,
    read_release_components,
)
from enclave.tools.mirror_units import (
    KEY_SCHEMA_VERSION,
    MirrorUnitsError,
    render_units,
)
from enclave.tools.node_image_digests import main as collect_node_image_digests_main
from enclave.tools.quay_mirror import (
    QuayMirrorError,
    internal_imageset,
    release_copies,
    release_mirror_sets,
)
from enclave.tools.quay_registry_ca import main as quay_registry_ca_main
from enclave.tools.system_ca import find_system_ca_for_chain
from enclave.tools.unit_metadata import UnitMetadataError, pack
from enclave.tools.validate_units import (
    Registry,
    Runner,
    ValidateUnitsError,
    validate_units,
)
from enclave.utils import KubeconfigGroup, find_plugin_descriptor, package_data_path

logger = logging.getLogger(__name__)


def _load_certs_config(config_path: str) -> dict[str, Any]:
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
    required=True,
    help="Hostname the cert must cover (exact or wildcard). Repeat for multiple names.",
)
def check_certificate_chains(
    cert_type: str,
    config: str,
    hostnames: tuple[str, ...],
) -> None:
    """Check certificate expiry, SAN coverage, and (for api/ingress) chain completeness."""
    try:
        check_certificate_chains_helper(
            config, cert_type=cert_type, hostnames=list(hostnames)
        )
    except CertificateValidationError as exc:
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


def _load_yaml_objects(path: Path) -> list[dict[str, Any]]:
    """Return the objects of a YAML/JSON stream, expanding ``kind: List`` items."""
    try:
        docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError) as exc:
        raise click.ClickException(f"cannot read {path}: {exc}") from exc
    objects: list[dict[str, Any]] = []
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        if doc.get("kind") == "List" or "items" in doc:
            objects.extend(i for i in doc.get("items") or [] if isinstance(i, dict))
        else:
            objects.append(doc)
    return objects


@cli.command("mirror-units", no_args_is_help=True)
@click.option(
    "--input",
    "input_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="JSON render input resolved by Ansible.",
)
@click.option(
    "--plugin",
    "plugins",
    multiple=True,
    help="Only render the units of this plugin (repeatable).",
)
@click.option(
    "--output-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Also write one ImageSetConfiguration per unit (<unit>.yaml) here.",
)
def mirror_units(
    input_path: Path, plugins: tuple[str, ...], output_dir: Path | None
) -> None:
    """Render the mirroring units an installation requires, with their keys."""
    try:
        data = json.loads(input_path.read_text(encoding="utf-8"))
        units = render_units(data, list(plugins) or None)
    except (OSError, json.JSONDecodeError, MirrorUnitsError) as exc:
        raise click.ClickException(str(exc)) from exc
    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        for unit in units:
            (output_dir / f"{unit.name}.yaml").write_text(
                yaml.safe_dump(unit.imageset, sort_keys=False), encoding="utf-8"
            )
    click.echo(
        json.dumps(
            {
                "key_schema_version": KEY_SCHEMA_VERSION,
                "units": [unit.to_dict() for unit in units],
            },
            indent=2,
        )
    )


@cli.command("check-images", no_args_is_help=True)
@click.option(
    "--mirror-set",
    "mirror_sets",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="IDMS/ITMS file mapping sources to the external registry (repeatable).",
)
@click.option(
    "--mapping",
    "mappings",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="oc-mirror dry-run mapping.txt whose sources to check (repeatable).",
)
@click.option(
    "--release-info",
    "release_infos",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="oc adm release info -o json output whose components to check (repeatable).",
)
@click.option(
    "--reference",
    "references",
    multiple=True,
    help="Source image reference to check (repeatable).",
)
@click.option("--authfile", default=None, help="Registry authfile for skopeo.")
@click.option("--cert-dir", default=None, help="Directory with the registry CA.")
@click.option("--parallel", default=8, show_default=True, help="Parallel checks.")
@click.option("--skopeo", default="skopeo", show_default=True, help="skopeo binary.")
def check_images(
    mirror_sets: tuple[Path, ...],
    mappings: tuple[Path, ...],
    release_infos: tuple[Path, ...],
    references: tuple[str, ...],
    authfile: str | None,
    cert_dir: str | None,
    parallel: int,
    skopeo: str,
) -> None:
    """Check that images are present at the pull location the mirror sets give."""
    try:
        rules = load_mirror_rules(list(mirror_sets))
        images = list(references)
        for mapping in mappings:
            images += read_mapping_sources(mapping)
        for release_info in release_infos:
            images += read_release_components(release_info)
    except ImagePresenceError as exc:
        raise click.ClickException(str(exc)) from exc
    result = check_presence(
        images,
        rules,
        authfile=authfile,
        cert_dir=cert_dir,
        skopeo=skopeo,
        parallel=parallel,
    )
    for reference in sorted(result.unmapped):
        click.echo(f"[UNMAPPED] {reference}")
    for reference in sorted(result.missing):
        click.echo(f"[MISSING] {reference}")
    for reference, cause in sorted(result.errors.items()):
        click.echo(f"[ERROR] {reference}: {cause}")
    click.echo(json.dumps(result.to_dict()))
    if not result.ok:
        sys.exit(1)


@cli.command("materialize-cluster-resources", no_args_is_help=True)
@click.option(
    "--unit-dir",
    "unit_dirs",
    multiple=True,
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Extracted unit metadata directory (repeatable).",
)
@click.option(
    "--day2-plugin",
    "day2_plugins",
    multiple=True,
    help="DIR=PLUGIN: unit directory of a plugin deployed on day 2 (repeatable).",
)
@click.option("--endpoint", required=True, help="External registry host:port[/prefix].")
@click.option(
    "--output",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory to write the cluster resources to.",
)
@click.option(
    "--existing",
    "existing",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="IDMS/ITMS already on the cluster, whose entries are kept (repeatable).",
)
def materialize_cluster_resources(
    unit_dirs: tuple[Path, ...],
    day2_plugins: tuple[str, ...],
    endpoint: str,
    output: Path,
    existing: tuple[Path, ...],
) -> None:
    """Write the cluster resources of the selected units with LZ mode names."""
    plugin_map: dict[Path, str] = {}
    for item in day2_plugins:
        directory, sep, plugin = item.rpartition("=")
        if not sep or not directory or not plugin:
            raise click.UsageError(f"--day2-plugin expects DIR=PLUGIN, got {item!r}")
        plugin_map[Path(directory)] = plugin
    existing_objects = [obj for path in existing for obj in _load_yaml_objects(path)]
    try:
        written = materialize(
            list(unit_dirs),
            endpoint,
            output,
            existing_mirror_sets=existing_objects,
            day2_plugins=plugin_map,
        )
    except ClusterResourcesError as exc:
        raise click.ClickException(str(exc)) from exc
    for name in written:
        click.echo(name)


@cli.command("mirror-registries-conf", no_args_is_help=True)
@click.option(
    "--mirror-set",
    "mirror_sets",
    multiple=True,
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="IDMS/ITMS file (repeatable).",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="registries.conf file to write.",
)
@click.option(
    "--allow-source/--blocked",
    default=False,
    show_default=True,
    help="Let a mirror miss fall back to the source (default: blocked).",
)
def mirror_registries_conf(
    mirror_sets: tuple[Path, ...], output: Path, allow_source: bool
) -> None:
    """Render a registries.conf from IDMS/ITMS, blocking every source by default."""
    objects = [obj for path in mirror_sets for obj in _load_yaml_objects(path)]
    output.write_text(
        registries_conf(objects, blocked=not allow_source), encoding="utf-8"
    )
    click.echo(f"[OK] wrote {output}")


@cli.command("unit-metadata-pack", no_args_is_help=True)
@click.option(
    "--source",
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    help="Unit metadata directory (meta.json, cluster-resources/, ...).",
)
@click.option(
    "--layout",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="OCI image layout directory to write.",
)
@click.option(
    "--placeholder-endpoint",
    default=None,
    help="Replace this registry endpoint with a placeholder in cluster-resources/.",
)
def unit_metadata_pack(
    source: Path, layout: Path, placeholder_endpoint: str | None
) -> None:
    """Pack a unit metadata directory as a one-layer OCI image layout."""
    if placeholder_endpoint:
        placeholder_cluster_resources(
            source / "cluster-resources", placeholder_endpoint
        )
    try:
        digest = pack(source, layout)
    except UnitMetadataError as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(digest)


@cli.command("validate-units", no_args_is_help=True)
@click.option(
    "--units",
    "units_path",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Output of `enclave tools mirror-units`.",
)
@click.option("--endpoint", required=True, help="External registry host:port[/prefix].")
@click.option(
    "--authfile", required=True, help="Pull authfile for the external registry."
)
@click.option(
    "--cert-dir", default=None, help="Directory with the registry CA (ca.crt)."
)
@click.option(
    "--ca-bundle", default=None, help="CA bundle file for oc (SSL_CERT_FILE)."
)
@click.option(
    "--work-dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for extracted metadata and temporary files.",
)
@click.option(
    "--output",
    default=None,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the outcomes as JSON here.",
)
@click.option("--oc", default="oc", show_default=True, help="oc binary.")
@click.option(
    "--oc-mirror", default="oc-mirror", show_default=True, help="oc-mirror binary."
)
@click.option("--skopeo", default="skopeo", show_default=True, help="skopeo binary.")
@click.option(
    "--parallel", default=8, show_default=True, help="Parallel presence checks."
)
def validate_units_command(
    units_path: Path,
    endpoint: str,
    authfile: str,
    cert_dir: str | None,
    ca_bundle: str | None,
    work_dir: Path,
    output: Path | None,
    oc: str,
    oc_mirror: str,
    skopeo: str,
    parallel: int,
) -> None:
    """Select and validate the metadata of every unit in the external registry."""
    try:
        units = json.loads(units_path.read_text(encoding="utf-8"))["units"]
    except (OSError, json.JSONDecodeError, KeyError) as exc:
        raise click.ClickException(
            f"cannot read units from {units_path}: {exc}"
        ) from exc
    registry = Registry(
        endpoint=endpoint,
        authfile=authfile,
        cert_dir=cert_dir,
        ca_bundle=ca_bundle,
        skopeo=skopeo,
        oc=oc,
        oc_mirror=oc_mirror,
        parallel=parallel,
    )
    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        outcomes = validate_units(Runner(registry), units, work_dir)
    except ValidateUnitsError as exc:
        raise click.ClickException(str(exc)) from exc
    result = [outcome.to_dict() for outcome in outcomes]
    if output is not None:
        output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    for outcome in outcomes:
        if outcome.ok:
            exact = "exact key" if outcome.selected_key == outcome.key else "other key"
            click.echo(f"[OK] {outcome.unit}: {outcome.selected_key} ({exact})")
        else:
            click.echo(
                f"[FAIL] {outcome.unit}: no valid metadata for key {outcome.key}"
            )
            for tag, reason in outcome.rejected.items():
                click.echo(f"       {tag}: {reason}")
    if not all(outcome.ok for outcome in outcomes):
        click.echo(
            "Build the missing units with `external-registry.sh build` "
            "(or `external-registry.sh build --plugin <name>`)."
        )
        sys.exit(1)


@cli.command("quay-imageset", no_args_is_help=True)
@click.option(
    "--selected",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Output of `enclave tools validate-units --output`.",
)
@click.option("--endpoint", required=True, help="External registry host:port[/prefix].")
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="ImageSetConfiguration to write.",
)
@click.option("--unit", "units", multiple=True, help="Only these units (repeatable).")
def quay_imageset(
    selected: Path, endpoint: str, output: Path, units: tuple[str, ...]
) -> None:
    """Write the imageset mirroring the selected catalog and image units to Quay."""
    try:
        imageset = internal_imageset(selected, endpoint, list(units) or None)
    except (QuayMirrorError, UnitMetadataError) as exc:
        raise click.ClickException(str(exc)) from exc
    output.write_text(yaml.safe_dump(imageset, sort_keys=False), encoding="utf-8")
    click.echo(f"[OK] wrote {output}")


@cli.command("quay-release-copies", no_args_is_help=True)
@click.option(
    "--selected",
    required=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Output of `enclave tools validate-units --output`.",
)
@click.option("--endpoint", required=True, help="External registry host:port[/prefix].")
@click.option("--quay", required=True, help="Quay Enterprise registry hostname.")
@click.option(
    "--work-dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory for temporary files.",
)
@click.option(
    "--output",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="File to write 'SOURCE DESTINATION' copy lines to.",
)
@click.option(
    "--mirror-sets-dir",
    required=True,
    type=click.Path(file_okay=False, path_type=Path),
    help="Directory whose idms-oc-mirror.yaml / itms-oc-mirror.yaml get the release mirror sets.",
)
def quay_release_copies(
    selected: Path,
    endpoint: str,
    quay: str,
    work_dir: Path,
    output: Path,
    mirror_sets_dir: Path,
) -> None:
    """List the OCP content to copy to Quay and add the release mirror sets."""
    try:
        copies = release_copies(selected, endpoint, quay, work_dir)
    except (QuayMirrorError, UnitMetadataError, ImagePresenceError) as exc:
        raise click.ClickException(str(exc)) from exc
    output.write_text(
        "".join(f"{src} {dst}\n" for src, dst in copies), encoding="utf-8"
    )
    if copies:
        mirror_sets_dir.mkdir(parents=True, exist_ok=True)
        for kind, doc in release_mirror_sets(quay).items():
            path = mirror_sets_dir / f"{kind}-oc-mirror.yaml"
            docs = (
                [
                    d
                    for d in yaml.safe_load_all(path.read_text(encoding="utf-8"))
                    if isinstance(d, dict)
                    and d["metadata"]["name"] != doc["metadata"]["name"]
                ]
                if path.is_file()
                else []
            )
            path.write_text(
                yaml.safe_dump_all([*docs, doc], sort_keys=False), encoding="utf-8"
            )
    click.echo(f"[OK] {len(copies)} copies written to {output}")


check_certificate_chains.no_kubeconfig = True  # type: ignore[attr-defined]
get_root_ca.no_kubeconfig = True  # type: ignore[attr-defined]
check_root_ca.no_kubeconfig = True  # type: ignore[attr-defined]
add_enabled_plugin.no_kubeconfig = True  # type: ignore[attr-defined]
mirror_units.no_kubeconfig = True  # type: ignore[attr-defined]
check_images.no_kubeconfig = True  # type: ignore[attr-defined]
materialize_cluster_resources.no_kubeconfig = True  # type: ignore[attr-defined]
mirror_registries_conf.no_kubeconfig = True  # type: ignore[attr-defined]
unit_metadata_pack.no_kubeconfig = True  # type: ignore[attr-defined]
validate_units_command.no_kubeconfig = True  # type: ignore[attr-defined]
quay_imageset.no_kubeconfig = True  # type: ignore[attr-defined]
quay_release_copies.no_kubeconfig = True  # type: ignore[attr-defined]

if __name__ == "__main__":
    cli()
