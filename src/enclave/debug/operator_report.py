"""Summarize operator upgrade evidence and render the text report."""

from collections.abc import Iterator

from enclave.debug.catalog_graph import has_possible_upgrade_path
from enclave.debug.olm import JsonObject


def _catalog_subscription(report: JsonObject) -> JsonObject:
    """Return the Subscription if it tracks the inspected catalog package."""
    subscription = report["subscription"] or {}
    package = subscription.get("package") or subscription.get("name")
    return subscription if package == report["catalog"]["package"] else {}


def _selected_package(catalog: JsonObject) -> JsonObject | None:
    """Find the package advertised by the selected CatalogSource."""
    return next(
        (
            package
            for package in catalog["packages"] or []
            if package["source"] == catalog["name"]
            and package["source_namespace"] == catalog["namespace"]
        ),
        None,
    )


def _catalog_findings(report: JsonObject) -> Iterator[tuple[str, str]]:
    """Yield findings about CatalogSource health and advertised packages and channels."""
    catalog = report["catalog"]
    if not catalog:
        return
    source = f"{catalog['namespace']}/{catalog['name']}"
    if catalog["present"] is False:
        yield "catalog_missing", f"CatalogSource {source} is absent."
    elif catalog["state"] and catalog["state"] != "READY":
        yield "catalog_not_ready", f"CatalogSource {source} reports {catalog['state']}."

    if catalog["packages"] is None or catalog["present"] is not True:
        return
    package = _selected_package(catalog)
    if package is None:
        yield (
            "package_not_advertised",
            f"The selected catalog {source} does not advertise the package.",
        )
        return
    channels = {channel["name"]: channel["head_csv"] for channel in package["channels"]}
    live = _catalog_subscription(report).get("channel")
    desired = report["desired_state"]["channel"]
    if live and live not in channels:
        message = (
            f"The selected catalog does not advertise the Subscription channel {live}."
        )
        if desired in channels:
            message += f" It advertises {desired} with head {channels[desired]}."
        yield "live_channel_not_advertised", message
    if desired and desired != live and desired not in channels:
        yield (
            "desired_channel_not_advertised",
            f"The selected catalog does not advertise the desired channel {desired}.",
        )


def _plan_findings(report: JsonObject) -> Iterator[tuple[str, str]]:
    """Yield findings about InstallPlan status, approval, and target CSV coverage."""
    plans = report["install_plans"]
    if plans is None:
        return
    for plan in plans:
        if plan["assessment"] == "pending_status":
            yield (
                "install_plan_status_pending",
                f"InstallPlan {plan['name']} exists but OLM has not set a phase yet.",
            )
        if plan["assessment"] == "rejected":
            yield (
                "install_plan_rejected",
                f"Enclave would skip InstallPlan {plan['name']}: {plan['reason']}.",
            )
        if plan["assessment"] == "eligible":
            yield (
                "install_plan_requires_approval",
                f"InstallPlan {plan['name']} is awaiting approval and meets the configured CSV version limits.",
            )
        if plan["phase"] == "Failed":
            yield "install_plan_failed", f"InstallPlan {plan['name']} reports Failed."
    csvs = report["csvs"]
    if csvs is None:
        return
    planned = {csv for plan in plans for csv in plan["target_csvs"]}
    succeeded = {csv["name"] for csv in csvs if csv["phase"] == "Succeeded"}
    missing = set(report["desired_state"]["target_csvs"]) - planned - succeeded
    if missing:
        yield (
            "target_plan_missing",
            f"No InstallPlan contains the remaining target CSVs: {', '.join(sorted(missing))}.",
        )


def _graph_findings(report: JsonObject) -> Iterator[tuple[str, str]]:
    """Flag advertised targets that lack an upgrade path from the installed CSV."""
    graph = report["catalog_graph"]
    if graph is None:
        return
    installed = _catalog_subscription(report).get("installed_csv")
    if not installed:
        return
    for target in graph["target_csvs_in_channel"]:
        if not has_possible_upgrade_path(graph["entries"], installed, target):
            yield (
                "catalog_upgrade_path_missing",
                (
                    f"Target {target} is in the catalog, but channel {graph['channel']} "
                    f"has no upgrade path from installed CSV {installed}."
                ),
            )


def _findings(report: JsonObject) -> Iterator[tuple[str, str]]:
    """Yield finding codes and messages from the collected upgrade evidence."""
    desired = report["desired_state"]
    subscription = report["subscription"]
    if not desired["install_on_management"]:
        yield (
            "plugin_install_disabled",
            f"Plugin {desired['plugin']} sets installOperators: false for the management cluster.",
        )
    if report["csvs"] and all(csv["phase"] == "Succeeded" for csv in report["csvs"]):
        yield "targets_succeeded", "All configured target CSVs have Succeeded."
    if (
        subscription is None
        and desired["namespace"]
        and "subscription" not in report["errors"]
    ):
        name = desired.get("configured_operator", desired["name"])
        yield (
            "subscription_missing",
            f"Subscription {desired['namespace']}/{name} is absent.",
        )
    if (
        subscription
        and desired["channel"]
        and subscription["channel"] != desired["channel"]
    ):
        actual = subscription["channel"] or "unset"
        yield (
            "channel_mismatch",
            f"The Subscription channel is {actual}; Enclave expects {desired['channel']}.",
        )

    yield from _catalog_findings(report)
    yield from _graph_findings(report)
    for condition in (subscription or {}).get("conditions", []):
        if (
            condition.get("type") == "ResolutionFailed"
            and condition.get("status") == "True"
        ):
            detail = (
                condition.get("message")
                or condition.get("reason")
                or "no details reported"
            )
            yield "resolution_failed", f"OLM reports resolution failure: {detail}"
    yield from _plan_findings(report)
    if report["errors"]:
        yield (
            "incomplete_snapshot",
            "Some evidence could not be collected; see collection errors.",
        )


def findings(report: JsonObject) -> list[dict[str, str]]:
    """Return machine-readable findings in report order."""
    return [{"code": code, "message": message} for code, message in _findings(report)]


def _value(value: object) -> str:
    """Convert a value to display text, labeling falsey values as unset."""
    return str(value) if value else "unset"


def _subscription_lines(
    subscription: JsonObject | None, unavailable: bool
) -> Iterator[str]:
    """Render the Subscription state or indicate why no state can be shown."""
    yield "Subscription"
    if subscription is None:
        yield "  Unavailable" if unavailable else "  Absent"
        return
    yield f"  Name: {subscription['name']}"
    yield f"  Channel: {_value(subscription['channel'])}"
    if manager := subscription["channel_manager"]:
        yield f"  Channel field manager: {_value(manager['manager'])} ({_value(manager['time'])})"
    yield f"  Installed CSV: {_value(subscription['installed_csv'])}"
    yield f"  Current CSV: {_value(subscription['current_csv'])}"
    yield f"  State: {_value(subscription['state'])}"
    yield f"  Approval: {_value(subscription['approval'])}"
    yield f"  Referenced InstallPlan: {_value(subscription['install_plan'])}"
    for condition in subscription["conditions"]:
        yield f"  {condition.get('type')}={condition.get('status')}: {_value(condition.get('reason'))}"
        if condition.get("message") and condition.get("status") == "True":
            yield f"    {condition['message']}"


def _plan_lines(report: JsonObject) -> Iterator[str]:
    """Render InstallPlan status and the state of each target CSV."""
    yield "InstallPlans and CSVs"
    plans = report["install_plans"]
    if not plans:
        yield "  InstallPlans: unavailable" if plans is None else "  InstallPlans: none"
    for plan in plans or []:
        approval = "approved" if plan["approved"] else "unapproved"
        phase = plan["phase"] or "phase unset"
        yield f"  {plan['name']}  {phase}  {approval}  {', '.join(plan['csvs'])}"
        if plan["reason"]:
            yield f"    {plan['reason']}"
        elif plan["assessment"] == "eligible":
            yield "    Eligible under the configured CSV version limits."
        for condition in plan["conditions"]:
            if condition.get("message"):
                yield f"    {condition['message']}"
    if report["csvs"] is None:
        yield "  Target CSVs: unavailable"
    for csv in report["csvs"] or []:
        state = (csv["phase"] or "phase unset") if csv["present"] else "absent"
        yield f"  Target CSV {csv['name']}: {state}"
        if csv["message"] and state != "Succeeded":
            yield f"    {csv['message']}"


def _catalog_lines(catalog: JsonObject | None) -> Iterator[str]:
    """Render the CatalogSource, its pod images, and advertised package channels."""
    yield "Catalog"
    if catalog is None:
        yield "  No Subscription catalog available."
        return
    yield f"  Source: {catalog['namespace']}/{catalog['name']}"
    if catalog["present"] is False:
        yield "  CatalogSource absent."
    else:
        yield f"  State: {_value(catalog['state'])}"
        yield f"  Configured image: {_value(catalog['image'])}"
    if catalog["message"]:
        yield f"  {catalog['message']}"
    for pod in catalog["pods"] or []:
        for container in pod["containers"]:
            ready = "ready" if container["ready"] else "not ready"
            if pod["terminating"]:
                ready += ", terminating"
            yield f"  {pod['name']}/{container['name']} ({ready}): {_value(container['image_id'])}"
    if catalog["packages"] is None:
        yield "  Package channels: unavailable"
    elif not catalog["packages"]:
        yield "  Package channels: none advertised"
    for package in catalog["packages"] or []:
        source = f"{package['source_namespace']}/{package['source']}"
        channels = ", ".join(
            f"{channel['name']} → {_value(channel['head_csv'])}"
            for channel in package["channels"]
        )
        yield f"  {source}: {channels or 'no channels'}"


def _graph_lines(graph: JsonObject) -> Iterator[str]:
    """Render the catalog graph's channel, targets, and upgrade edges."""
    yield "Catalog graph"
    yield f"  Image: {graph['image']}"
    if not graph["channel_present"]:
        yield f"  Channel {graph['channel']} is absent."
        return
    present = ", ".join(graph["target_csvs_in_channel"]) or "none"
    yield f"  Channel {graph['channel']} — target CSVs in channel: {present}"
    for entry in graph["entries"]:
        skips = ", ".join(entry["skips"]) or "—"
        yield f"  {entry['name']}: replaces={entry['replaces'] or '—'}, skips={skips}, skipRange={entry['skip_range'] or '—'}"


def format_report(report: JsonObject) -> str:
    """Render the same snapshot used for the structured output."""
    desired = report["desired_state"]
    lines = [f"Finding: {result['message']}" for result in report["findings"]]
    lines.extend([
        "",
        "Desired state",
        f"  Config: {desired['config']}",
        f"  Operator: {desired['name']}",
    ])
    if "configured_operator" in desired:
        lines.append(f"  Configured operator: {desired['configured_operator']}")
    lines.extend([
        f"  Namespace: {_value(desired['namespace'])}",
        f"  Version: {desired['version']}",
        f"  Channel: {_value(desired['channel'])}",
        f"  Target CSVs: {', '.join(desired['target_csvs'])}",
        "",
    ])
    lines.extend(
        _subscription_lines(
            report["subscription"],
            "subscription" in report["errors"] or not desired["namespace"],
        )
    )
    lines.extend(["", *_plan_lines(report), "", *_catalog_lines(report["catalog"])])
    if report["catalog_graph"] is not None:
        lines.extend(["", *_graph_lines(report["catalog_graph"])])
    if report["errors"]:
        lines.extend(["", "Collection errors"])
        lines.extend(
            f"  {section}: {error['message']}"
            for section, error in report["errors"].items()
        )
    return "\n".join(lines).lstrip("\n")
