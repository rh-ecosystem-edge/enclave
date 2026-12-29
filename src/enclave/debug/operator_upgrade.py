"""Inspect one Enclave operator's upgrade state without changing the cluster."""

import json
import re
from pathlib import Path

import click
import yaml

from enclave.debug.olm import (
    CatalogGraphError,
    JsonObject,
    Snapshot,
    olm_endpoint,
    read_catalog,
    read_catalog_graph,
)
from enclave.debug.operator_report import findings, format_report
from enclave.reconcile.operator_config import (
    OperatorEntry,
    read_operator_config,
    validate_operator_entries,
)
from enclave.reconcile.operator_versions import (
    check_plan_versions,
    csv_version_map,
    target_csv_names,
)
from enclave.utils import (
    KubeconfigNotFoundError,
    enclave_checkout_root,
    package_data_path,
    setup_kubeconfig,
)


def _operator_candidates(
    path: Path, plugin: str | None
) -> tuple[list[JsonObject], bool]:
    """Read the operator mappings and management install setting from a descriptor."""
    try:
        config = read_operator_config(path)
    except OSError as exc:
        raise click.ClickException(f"Cannot read {path}: {exc.strerror}") from exc
    installs = plugin is None or config.get("installOperators") is not False
    operators = config.get("operators")
    if plugin is not None and not operators:
        return [], installs
    if not isinstance(operators, list) or not operators:
        raise click.ClickException(f"{path} defines no operators")
    return [op for op in operators if isinstance(op, dict)], installs


def _find_operator(name: str) -> tuple[OperatorEntry, Path, str | None, bool]:
    """Resolve a configured operator name or one of its CSV base names."""
    defaults = package_data_path("defaults", "operators.yaml")
    descriptors = sorted(package_data_path("plugins").glob("*/plugin.yaml"))
    exact_matches: list[tuple[JsonObject, Path, str | None, bool]] = []
    csv_matches: list[tuple[JsonObject, Path, str | None, bool]] = []
    for path in [defaults, *descriptors]:
        plugin = path.parent.name if path != defaults else None
        operators, installs = _operator_candidates(path, plugin)
        for op in operators:
            if op.get("name") == name:
                exact_matches.append((op, path, plugin, installs))
            elif isinstance(op.get("csvNames"), list) and name in op["csvNames"]:
                csv_matches.append((op, path, plugin, installs))
    matches = exact_matches or csv_matches
    if not matches:
        raise click.ClickException(
            f"Operator {name!r} not found in defaults or plugins"
        )
    if len(matches) > 1:
        sources = ", ".join(
            f"{path} ({op.get('namespace')}/{op.get('name')})"
            for op, path, _, _ in matches
        )
        raise click.ClickException(f"Operator {name!r} is ambiguous: {sources}")
    op, path, plugin, installs = matches[0]
    entry = validate_operator_entries([op], str(path), require_namespace=installs)[0]
    return entry, path, plugin, installs


def _subscription_summary(subscription: JsonObject) -> JsonObject:
    """Select Subscription state and the recorded manager of its channel."""
    metadata = subscription["metadata"]
    spec = subscription.get("spec") or {}
    status = subscription.get("status") or {}
    channel_managers = [
        {"manager": field.get("manager"), "time": field.get("time")}
        for field in metadata.get("managedFields") or []
        if "f:channel" in (field.get("fieldsV1") or {}).get("f:spec", {})
    ]
    return {
        "name": metadata["name"],
        "package": spec.get("name"),
        "channel": spec.get("channel"),
        "channel_manager": max(
            channel_managers, key=lambda manager: manager["time"] or "", default=None
        ),
        "source": spec.get("source"),
        "source_namespace": spec.get("sourceNamespace"),
        "approval": spec.get("installPlanApproval"),
        "installed_csv": status.get("installedCSV"),
        "current_csv": status.get("currentCSV"),
        "state": status.get("state"),
        "install_plan": (status.get("installPlanRef") or {}).get("name"),
        "conditions": status.get("conditions") or [],
    }


def _plan_assessment(
    approved: bool, phase: str | None, csvs: list[str], versions: dict[str, str]
) -> tuple[str, str | None]:
    """Describe how the reconciler would treat a plan in its current state."""
    if approved:
        return "already_approved", None
    if not phase:
        return "pending_status", None
    if phase != "RequiresApproval":
        return "not_pending_approval", None
    try:
        reason, name, version = check_plan_versions(csvs, versions)
    except ValueError as exc:
        return "rejected", f"Cannot compare CSV versions: {exc}"
    if reason is None:
        return "eligible", None
    if reason == "newer_csv":
        detail = f"{name}.v{version} is newer than target {versions[name]}"
    elif reason == "unmanaged_csv":
        detail = f"Unmanaged CSV: {name}.v{version}"
    else:
        detail = f"Malformed CSV name: {name}"
    return "rejected", detail


def _plan_summaries(
    plans: list[JsonObject],
    operator: str,
    plan_ref: str | None,
    versions: dict[str, str],
    targets: set[str],
) -> list[JsonObject]:
    """Select related plans and assess every CSV in each plan."""
    summaries = []
    for plan in plans:
        metadata = plan["metadata"]
        spec = plan.get("spec") or {}
        status = plan.get("status") or {}
        csvs = spec.get("clusterServiceVersionNames") or []
        owners = metadata.get("ownerReferences") or []
        related = (
            metadata["name"] == plan_ref
            or any(
                owner.get("kind") == "Subscription" and owner.get("name") == operator
                for owner in owners
            )
            or any(csv.rpartition(".v")[0] in versions for csv in csvs)
        )
        if not related:
            continue
        phase = status.get("phase")
        approved = spec.get("approved", False)
        assessment, reason = _plan_assessment(approved, phase, csvs, versions)
        summaries.append({
            "name": metadata["name"],
            "created_at": metadata.get("creationTimestamp"),
            "phase": phase,
            "approved": approved,
            "csvs": csvs,
            "target_csvs": sorted(targets.intersection(csvs)),
            "assessment": assessment,
            "reason": reason,
            "conditions": status.get("conditions") or [],
        })
    return summaries


def _target_csv_summaries(
    csvs: list[JsonObject], targets: set[str]
) -> list[JsonObject]:
    """Report status for every configured target, including missing CSVs."""
    by_name = {csv["metadata"]["name"]: csv for csv in csvs}
    summaries = []
    for name in sorted(targets):
        status = by_name.get(name, {}).get("status") or {}
        summaries.append({
            "name": name,
            "present": name in by_name,
            "phase": status.get("phase"),
            "reason": status.get("reason"),
            "message": status.get("message"),
        })
    return summaries


def _inspect(name: str, catalog_graph: bool, config: Path | None) -> JsonObject:
    """Collect a single report from the configured operator and live evidence."""
    entry, path, plugin, install_on_management = _find_operator(name)
    checkout = enclave_checkout_root()
    if checkout and path.is_relative_to(checkout):
        path = path.relative_to(checkout)
    versions = csv_version_map(entry.version, entry.csv_names)
    csv_alias = name != entry.name
    targets = target_csv_names({name: versions[name]} if csv_alias else versions)
    snapshot = Snapshot()
    report: JsonObject = {
        "desired_state": {
            "name": name,
            "config": str(path),
            "plugin": plugin,
            "install_on_management": install_on_management,
            "namespace": entry.namespace or None,
            "channel": entry.channel,
            "version": entry.version,
            "target_csvs": sorted(targets),
        },
        "subscription": None,
        "install_plans": None,
        "csvs": None,
        "catalog": None,
        "catalog_graph": None,
        "errors": snapshot.errors,
    }
    if csv_alias:
        report["desired_state"]["configured_operator"] = entry.name
    if entry.namespace:
        setup_kubeconfig()
        _collect_live_state(report, snapshot, entry, versions, targets)
    if catalog_graph:
        _add_catalog_graph(report, targets, config, checkout)
    return {"findings": findings(report), **report}


def _read_subscription(
    snapshot: Snapshot, entry: OperatorEntry, package: str
) -> JsonObject | None:
    """Find a Subscription for the package, falling back to the configured operator."""
    endpoint = olm_endpoint(entry.namespace, "subscriptions")
    if package == entry.name:
        subscriptions = snapshot.items(
            "subscription", endpoint, fieldSelector=f"metadata.name={entry.name}"
        )
        return _subscription_summary(subscriptions[0]) if subscriptions else None

    subscriptions = snapshot.items("subscription", endpoint) or []
    matches = [
        sub for sub in subscriptions if (sub.get("spec") or {}).get("name") == package
    ]
    if len(matches) > 1:
        names = ", ".join(sorted(sub["metadata"]["name"] for sub in matches))
        snapshot.errors["subscription"] = {
            "code": "ambiguous_subscription",
            "message": f"Multiple Subscriptions for {package}: {names}",
        }
        return None
    if matches:
        return _subscription_summary(matches[0])
    return next(
        (
            _subscription_summary(sub)
            for sub in subscriptions
            if sub["metadata"]["name"] == entry.name
        ),
        None,
    )


def _collect_live_state(
    report: JsonObject,
    snapshot: Snapshot,
    entry: OperatorEntry,
    versions: dict[str, str],
    targets: set[str],
) -> None:
    """Populate the report from the Subscription, plans, CSVs and source."""
    name = report["desired_state"]["name"]
    # The first CSV is the starting CSV of the configured package.
    package = entry.name if name == entry.csv_names[0] else name
    subscription = _read_subscription(snapshot, entry, package)
    report["subscription"] = subscription
    plans = snapshot.items(
        "install_plans", olm_endpoint(entry.namespace, "installplans")
    )
    if plans is not None:
        report["install_plans"] = _plan_summaries(
            plans,
            entry.name,
            (subscription or {}).get("install_plan"),
            versions,
            targets,
        )
    csvs = snapshot.items(
        "csvs", olm_endpoint(entry.namespace, "clusterserviceversions")
    )
    if csvs is not None:
        report["csvs"] = _target_csv_summaries(csvs, targets)
    if subscription and subscription["source"] and subscription["source_namespace"]:
        if package == entry.name:
            package = subscription["package"] or package
        report["catalog"] = read_catalog(
            snapshot,
            subscription["source"],
            subscription["source_namespace"],
            package,
        )


def _load_mirror_config(config: Path | None, checkout: Path | None) -> tuple[Path, str]:
    """Resolve the working directory and trusted mirror from Enclave config."""
    path = config or (checkout / "config/global.yaml" if checkout else None)
    if path is None:
        raise CatalogGraphError(
            "Pass --config with the Enclave global.yaml "
            "to load the mirror CA and pull secret."
        )
    try:
        with path.open(encoding="utf-8") as stream:
            data = yaml.safe_load(stream)
    except FileNotFoundError as exc:
        raise CatalogGraphError(
            f"Config file not found: {path}. Pass --config with the Enclave global.yaml."
        ) from exc
    except OSError as exc:
        raise CatalogGraphError(f"Cannot read {path}: {exc.strerror}") from exc
    except (yaml.YAMLError, UnicodeError) as exc:
        raise CatalogGraphError(f"Cannot parse {path} as YAML") from exc
    if not isinstance(data, dict):
        raise CatalogGraphError(f"{path} must contain a YAML mapping")
    working_dir = data.get("workingDir")
    if not isinstance(working_dir, str) or not working_dir.strip():
        raise CatalogGraphError(f"{path} must define a non-empty workingDir")
    try:
        directory = Path(working_dir).expanduser()
    except RuntimeError as exc:
        raise CatalogGraphError(f"{path} workingDir could not be expanded") from exc
    if not directory.is_absolute():
        raise CatalogGraphError(f"{path} workingDir must be an absolute path")
    domain = data.get("baseDomain")
    if (
        not isinstance(domain, str)
        or re.fullmatch(r"[a-zA-Z0-9-]+(\.[a-zA-Z0-9-]+)*", domain) is None
    ):
        raise CatalogGraphError(f"{path} must define a valid baseDomain")
    return directory, f"mirror.{domain}:8443"


def _add_catalog_graph(
    report: JsonObject,
    targets: set[str],
    config: Path | None,
    checkout: Path | None,
) -> None:
    """Populate the optional graph or record why it was unavailable."""
    subscription = report["subscription"] or {}
    desired = report["desired_state"]
    channel = desired["channel"] or subscription.get("channel")
    if report["catalog"] is None or not channel:
        report["errors"]["catalog_graph"] = {
            "code": "graph_unavailable",
            "message": "A Subscription catalog and channel are required.",
        }
        return
    try:
        working_dir, registry = _load_mirror_config(config, checkout)
        report["catalog_graph"] = read_catalog_graph(
            report["catalog"],
            report["catalog"]["package"],
            channel,
            targets,
            working_dir,
            registry,
        )
    except CatalogGraphError as exc:
        report["errors"]["catalog_graph"] = {
            "code": "graph_unavailable",
            "message": str(exc),
        }


@click.command()
@click.argument("name")
@click.option(
    "--output",
    type=click.Choice(["text", "json", "yaml"]),
    default="text",
    show_default=True,
    help="Format of the diagnostic report.",
)
@click.option(
    "--catalog-graph",
    is_flag=True,
    help="Inspect the served catalog image from the configured Enclave mirror.",
)
@click.option(
    "--config",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help=(
        "Enclave global.yaml for catalog registry access. "
        "Defaults to config/global.yaml in the active checkout."
    ),
)
def operator_upgrade(
    name: str, output: str, catalog_graph: bool, config: Path | None
) -> None:
    """Diagnose the upgrade of operator package or CSV base name NAME."""
    try:
        report = _inspect(name, catalog_graph, config)
    except KubeconfigNotFoundError as exc:
        raise click.ClickException(str(exc)) from exc

    match output:
        case "json":
            click.echo(json.dumps(report, indent=2))
        case "yaml":
            click.echo(yaml.safe_dump(report, sort_keys=False), nl=False)
        case _:
            click.echo(format_report(report))

    if {"subscription", "install_plans", "csvs"} <= report["errors"].keys():
        raise click.exceptions.Exit(1)


if __name__ == "__main__":
    operator_upgrade()
