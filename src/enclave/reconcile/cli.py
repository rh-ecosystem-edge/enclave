"""Click commands for ``enclave reconcile``."""

import re
from pathlib import Path
from typing import cast

import click
import yaml

from enclave.reconcile.cluster_upgrade import (
    ClusterUpgradeError,
    InvalidVersionError,
    parse_version,
    reconcile as cluster_upgrade_reconcile,
)
from enclave.reconcile.fleet_operator_approval import (
    FleetOperatorApprovalError,
    enable_automatic_approvals,
    fleet_operator_target,
    restore_manual_approval,
)
from enclave.reconcile.operator_config import (
    OperatorEntry,
    read_operator_config,
    validate_operator_entries,
)
from enclave.reconcile.operator_versions import reconcile as operator_versions_reconcile
from enclave.reconcile.release_signatures import (
    ReleaseSignaturesError,
    reconcile as release_signatures_reconcile,
)
from enclave.utils import (
    LOG_LEVELS,
    KubeconfigGroup,
    KubeconfigNotFoundError,
    configure_logging,
    enclave_checkout_root,
    find_plugin_descriptor,
    package_data_path,
    semver_key,
    setup_kubeconfig,
)

OPENSHIFT_VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(-[A-Za-z0-9.]+)?")


def defaults_path(filename: str) -> Path:
    """Resolve a defaults file from the active checkout or installed package."""
    return package_data_path("defaults", filename)


def config_path(filename: str) -> Path:
    """Resolve config from the Enclave checkout used by its Ansible playbooks."""
    checkout = enclave_checkout_root()
    if checkout is not None:
        return checkout / "config" / filename

    enclave_pkg = Path(__file__).resolve().parent.parent
    return enclave_pkg.parent.parent / "config" / filename


def _validate_openshift_versions(
    versions: object, source_file: Path
) -> list[dict[str, object]]:
    """Validate a version list and require exactly one default entry."""
    if not isinstance(versions, list) or not versions:
        raise click.ClickException(
            f"{source_file} must define a non-empty 'openshift_versions' list"
        )
    if not all(isinstance(version, dict) for version in versions):
        raise click.ClickException(
            f"{source_file} 'openshift_versions' entries must be mappings"
        )

    version_entries = cast("list[dict[str, object]]", versions)
    for index, entry in enumerate(version_entries):
        version = entry.get("version")
        if not isinstance(version, str) or not version:
            raise click.ClickException(
                f"{source_file} openshift_versions[{index}] requires a non-empty 'version'"
            )
        if OPENSHIFT_VERSION_PATTERN.fullmatch(version) is None:
            raise click.ClickException(
                f"{source_file} openshift_versions[{index}].version must match "
                "the platforms schema version format"
            )
        try:
            parse_version(version, f"{source_file} openshift_versions[{index}].version")
        except InvalidVersionError as exc:
            raise click.ClickException(str(exc)) from exc
        if "default" in entry and not isinstance(entry["default"], bool):
            raise click.ClickException(
                f"{source_file} version 'default' values must be boolean"
            )

    default_count = sum(entry.get("default") is True for entry in version_entries)
    if default_count != 1:
        raise click.ClickException(
            f"{source_file} must have exactly one version with 'default: true', "
            f"found {default_count}"
        )
    return version_entries


def load_openshift_versions(
    platforms_vars_file: Path | None = None,
) -> list[dict[str, object]]:
    """Load default OpenShift versions and apply an optional config override."""
    defaults_file = defaults_path("platforms.yaml")
    try:
        with defaults_file.open(encoding="utf-8") as fh:
            platforms = yaml.safe_load(fh)
    except FileNotFoundError as exc:
        raise click.ClickException(
            f"{defaults_file} not found; run from the repo root"
        ) from exc
    except yaml.YAMLError as exc:
        raise click.ClickException(f"Failed to parse {defaults_file}: {exc}") from exc

    if not isinstance(platforms, dict):
        raise click.ClickException(
            f"{defaults_file} must be a mapping with an 'openshift_versions' list"
        )
    openshift_versions = _validate_openshift_versions(
        platforms.get("openshift_versions"), defaults_file
    )

    config_file = platforms_vars_file or config_path("platforms.yaml")
    if config_file.exists():
        try:
            with config_file.open(encoding="utf-8") as fh:
                config_platforms = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            raise click.ClickException(
                f"Failed to parse {config_file} as YAML"
            ) from exc

        if config_platforms is None:
            config_platforms = {}
        if not isinstance(config_platforms, dict):
            raise click.ClickException(f"{config_file} must contain a YAML mapping")
        if "openshift_versions" in config_platforms:
            openshift_versions = _validate_openshift_versions(
                config_platforms["openshift_versions"], config_file
            )

    return openshift_versions


def _reconcile_operator_entries(entries: list[OperatorEntry], dry_run: bool) -> None:
    """Reconcile each operator entry in order."""
    for entry in entries:
        operator_versions_reconcile(
            entry.version,
            entry.namespace,
            entry.csv_names,
            dry_run,
            channel=entry.channel,
            subscription_name=entry.name,
            csv_mirror=entry.csv_mirror,
        )


def _load_plugin_descriptor(plugin_name: str) -> dict[str, object]:
    """Read the descriptor for a selected plugin."""
    plugin_file = find_plugin_descriptor(package_data_path("plugins"), plugin_name)
    try:
        return read_operator_config(plugin_file)
    except FileNotFoundError as exc:
        raise click.ClickException(f"Plugin {plugin_name!r} not found") from exc


def _load_plugin_operators(plugin_name: str) -> list[OperatorEntry]:
    """Load the selected plugin's hub operators."""
    descriptor = _load_plugin_descriptor(plugin_name)
    if descriptor.get("installOperators") is not False:
        return validate_operator_entries(
            descriptor.get("operators"), f"Plugin {plugin_name!r}"
        )
    if descriptor.get("type") != "addon":
        raise click.ClickException(
            f"Plugin {plugin_name!r} has installOperators set to false"
        )
    return []


def _enable_plugin_fleet_approvals(plugins: tuple[str, ...], dry_run: bool) -> None:
    """Recheck selected descriptors before opening any fleet approval windows."""
    targets = [
        target
        for plugin in plugins
        if (target := fleet_operator_target(plugin, _load_plugin_descriptor(plugin)))
        is not None
    ]
    if targets:
        setup_kubeconfig()
        enable_automatic_approvals(targets, dry_run=dry_run)


@click.group(cls=KubeconfigGroup)
@click.option(
    "--log-level",
    default="INFO",
    type=click.Choice(LOG_LEVELS, case_sensitive=False),
    help="Set the logging level.",
)
def cli(log_level: str) -> None:
    """Reconcile CLI."""
    # Configure logging only if not already configured by the parent enclave CLI
    configure_logging(log_level)


@cli.command(no_args_is_help=True)
@click.option("--name", help="Operator package name")
@click.option("--version", help="Operator version")
@click.option("--namespace", help="Operator namespace")
@click.option("--channel", help="Subscription channel to reconcile")
@click.option(
    "--csv-name",
    "csv_names",
    multiple=True,
    help="CSV name(s); defaults to operator name if omitted",
)
@click.option(
    "--use-defaults",
    is_flag=True,
    default=False,
    help=(
        "Load all operators from defaults/operators.yaml (mutually exclusive "
        "with --name, --version, --namespace, --channel, --csv-name)"
    ),
)
@click.option("--dry-run/--no-dry-run", default=False)
def operator_versions(
    name: str,
    version: str,
    namespace: str,
    channel: str | None,
    csv_names: tuple[str, ...],
    use_defaults: bool,
    dry_run: bool,
) -> None:
    """Reconcile operator versions using explicit options or bundled defaults."""
    if use_defaults and any([name, version, namespace, channel, csv_names]):
        raise click.UsageError(
            "--use-defaults is mutually exclusive with --name, --version, "
            "--namespace, --channel, --csv-name"
        )

    if not use_defaults:
        missing = [
            f"--{f}"
            for f, v in [("name", name), ("version", version), ("namespace", namespace)]
            if not v
        ]
        if missing:
            raise click.UsageError(f"Missing option(s): {', '.join(missing)}")
        if channel is None:
            operator_versions_reconcile(
                version, namespace, list(csv_names) or [name], dry_run
            )
        else:
            operator_versions_reconcile(
                version,
                namespace,
                list(csv_names) or [name],
                dry_run,
                channel=channel,
                subscription_name=name,
            )
        return

    defaults_file = defaults_path("operators.yaml")

    try:
        operators = read_operator_config(defaults_file).get("operators")
    except FileNotFoundError as exc:
        raise click.ClickException(
            f"{defaults_file} not found; run from the repo root"
        ) from exc

    _reconcile_operator_entries(
        validate_operator_entries(operators, str(defaults_file)), dry_run
    )


@cli.command(no_args_is_help=True)
@click.option(
    "--plugin",
    "plugins",
    multiple=True,
    required=True,
    help="Plugin name under plugins/; repeat to reconcile several plugins",
)
@click.option("--dry-run/--no-dry-run", default=False)
def plugin_operator_versions(plugins: tuple[str, ...], dry_run: bool) -> None:
    """Reconcile selected plugin operator versions on the hub."""
    selected = [_load_plugin_operators(plugin) for plugin in plugins]
    _reconcile_operator_entries(
        [entry for entries in selected for entry in entries], dry_run
    )


@cli.command()
@click.argument("mode", type=click.Choice(("manual", "automatic")))
@click.option(
    "--plugin",
    "plugins",
    multiple=True,
    help="Plugin name for automatic mode; repeat to select several plugins",
)
@click.option("--dry-run", is_flag=True, help="Preview changes in automatic mode")
def toggle_install_plan_approval(
    mode: str, plugins: tuple[str, ...], dry_run: bool
) -> None:
    """Open approval windows for selected addons or restore recorded changes."""
    if mode == "manual" and (plugins or dry_run):
        raise click.UsageError("manual mode does not accept --plugin or --dry-run")
    if mode == "automatic" and not plugins:
        raise click.UsageError("automatic mode requires at least one --plugin")

    try:
        if mode == "manual":
            setup_kubeconfig()
            restore_manual_approval()
        else:
            _enable_plugin_fleet_approvals(plugins, dry_run)
    except (KubeconfigNotFoundError, FleetOperatorApprovalError) as exc:
        raise click.ClickException(str(exc)) from exc


toggle_install_plan_approval.no_kubeconfig = True  # type: ignore[attr-defined]


@cli.command(no_args_is_help=True)
@click.option(
    "--version", "version", default=None, help="OpenShift version to upgrade to"
)
@click.option(
    "--use-defaults",
    is_flag=True,
    default=False,
    help=(
        "Load the default version from the configured OpenShift list "
        "(mutually exclusive with --version, --latest)"
    ),
)
@click.option(
    "--latest",
    "use_latest",
    is_flag=True,
    default=False,
    help=(
        "Upgrade to the highest semver version in the configured OpenShift list "
        "(mutually exclusive with --version, --use-defaults)"
    ),
)
@click.option("--dry-run/--no-dry-run", default=False)
@click.option(
    "--timeout-minutes",
    default=180,
    type=click.IntRange(min=1),
    help="Timeout for waiting operations in minutes (default: 180 = 3 hours)",
)
@click.option(
    "--sleep-interval",
    default=60,
    type=click.IntRange(min=1),
    help="Sleep interval between polling attempts in seconds (default: 60)",
)
@click.option(
    "--allow-not-recommended",
    is_flag=True,
    default=False,
    help="Allow upgrade to not-recommended versions",
)
@click.option(
    "--platforms-vars-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="Load OpenShift version overrides from this platforms config file",
)
def mgmt_cluster_version(
    version: str | None,
    use_defaults: bool,
    use_latest: bool,
    dry_run: bool,
    timeout_minutes: int,
    sleep_interval: int,
    allow_not_recommended: bool,
    platforms_vars_file: Path | None,
) -> None:
    """Upgrade the management cluster to an explicit, default, or latest version."""
    if sum([version is not None, use_defaults, use_latest]) > 1:
        raise click.UsageError(
            "--version, --use-defaults, and --latest are mutually exclusive"
        )

    if not use_defaults and not use_latest and not version:
        raise click.UsageError(
            "One of --version, --use-defaults, or --latest must be provided"
        )

    openshift_versions = load_openshift_versions(platforms_vars_file)

    if use_defaults:
        default_entry = next(
            (v for v in openshift_versions if v.get("default") is True), None
        )
        if default_entry is None:
            raise click.ClickException(
                "No default version found in the configured OpenShift list; "
                "set 'default: true' on one entry"
            )
        resolved_version: str = str(default_entry["version"])
    elif use_latest:
        resolved_version = str(
            max(openshift_versions, key=lambda v: semver_key(str(v["version"])))[
                "version"
            ]
        )
    else:
        resolved_version = cast("str", version)
        allowed_versions = {str(v["version"]) for v in openshift_versions}
        if resolved_version not in allowed_versions:
            raise click.UsageError(
                f"Version '{resolved_version}' is not in the effective "
                "openshift_versions list. "
                f"Allowed: {', '.join(sorted(allowed_versions))}"
            )

    try:
        cluster_upgrade_reconcile(
            resolved_version,
            dry_run,
            timeout_minutes,
            sleep_interval,
            allow_not_recommended,
        )
    except (ClusterUpgradeError, RuntimeError, TimeoutError) as e:
        raise click.ClickException(str(e)) from e


@cli.command()
@click.option("--dry-run/--no-dry-run", default=False)
def release_signatures(dry_run: bool) -> None:
    """Check release Sigstore signatures in the mirrors and ack the 4.21 Sigstore gate.

    Every release image tag at 4.20 or later in each ImageDigestMirrorSet mirror of
    quay.io/openshift-release-dev/ocp-release must have its sha256-<digest>.sig tag.
    When all are present and the cluster defines the ack-4.20-sigstore-in-4.21 admin
    gate, the gate is acknowledged. With --dry-run, nothing on the cluster is changed.
    """
    # The group only sets up the kubeconfig when the subcommand has arguments.
    try:
        setup_kubeconfig()
    except KubeconfigNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc

    try:
        release_signatures_reconcile(dry_run)
    except (ReleaseSignaturesError, TimeoutError) as e:
        raise click.ClickException(str(e)) from e


if __name__ == "__main__":
    cli()
