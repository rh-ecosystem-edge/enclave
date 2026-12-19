"""Operator subscription channel and InstallPlan reconciliation."""

import json
import logging
import re
import time
from typing import Any, Literal

from enclave.utils import (
    log_subprocess_output,
    run_oc_command,
    semver_key,
    wait_for_resource_status,
)

logger = logging.getLogger(__name__)


def csv_version_map(version: str, csv_names: list[str]) -> dict[str, str]:
    """Map each managed CSV base name to its target version in OLM format."""
    return dict.fromkeys(csv_names, version.replace("+", "-"))


def target_csv_names(versions: dict[str, str]) -> set[str]:
    """Build the full CSV resource names for a target version map."""
    return {f"{name}.v{version}" for name, version in versions.items()}


def _update_subscription_channel(
    dry_run: bool,
    namespace: str,
    subscription_name: str,
    channel: str,
) -> tuple[bool, str | None]:
    """Update a Subscription channel and report its change state.

    Returns a (changed, current_csv) tuple.
    """
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", channel) is None:
        raise ValueError(f"Invalid operator channel {channel!r}")

    result = run_oc_command([
        "oc",
        "get",
        "subscription.operators.coreos.com",
        subscription_name,
        "-n",
        namespace,
        "-o",
        "json",
    ])
    if result.returncode != 0:
        log_subprocess_output(
            f"oc get subscription/{subscription_name} failed "
            f"(exit {result.returncode})",
            result.stderr or "",
        )
        raise RuntimeError(
            f"oc get subscription/{subscription_name} in {namespace} failed "
            f"(exit {result.returncode})"
        )
    try:
        subscription = json.loads(result.stdout)
        spec = subscription.get("spec") or {}
        current_channel = spec.get("channel")
        current_csv = (subscription.get("status") or {}).get("currentCSV")
    except (json.JSONDecodeError, AttributeError) as exc:
        raise RuntimeError(
            f"oc get subscription/{subscription_name} in {namespace} "
            "returned unexpected output"
        ) from exc

    if current_channel == channel:
        logger.info(
            "Subscription %s in namespace %s already uses channel %s.",
            subscription_name,
            namespace,
            channel,
        )
        return False, current_csv

    logger.info(
        "Updating Subscription %s in namespace %s from channel %s to %s.",
        subscription_name,
        namespace,
        current_channel,
        channel,
    )
    logger.info("[UPDATE] %s/%s channel=%s", namespace, subscription_name, channel)
    if dry_run:
        return True, current_csv

    patch_result = run_oc_command([
        "oc",
        "patch",
        "subscription.operators.coreos.com",
        subscription_name,
        "-n",
        namespace,
        "--type",
        "merge",
        "-p",
        json.dumps({"spec": {"channel": channel}}),
    ])
    if patch_result.returncode != 0:
        log_subprocess_output(
            f"oc patch subscription/{subscription_name} failed "
            f"(exit {patch_result.returncode})",
            patch_result.stderr or "",
        )
        raise RuntimeError(
            f"oc patch subscription/{subscription_name} in {namespace} failed "
            f"(exit {patch_result.returncode})"
        )
    logger.info(
        "Updated Subscription %s in namespace %s to channel %s.",
        subscription_name,
        namespace,
        channel,
    )
    return True, current_csv


def check_plan_versions(
    csv_names: list[str],
    approved_op_version_map: dict[str, str],
) -> tuple[Literal["malformed_csv", "unmanaged_csv", "newer_csv"] | None, str, str]:
    """Return the first rejection reason and CSV, or the last accepted CSV."""
    csv_op_name = ""
    csv_version = ""
    for csv in csv_names:
        try:
            csv_op_name, csv_version = csv.rsplit(".v", 1)
        except ValueError:
            return "malformed_csv", csv, ""
        desired_op_version = approved_op_version_map.get(csv_op_name)
        if desired_op_version is None:
            return "unmanaged_csv", csv_op_name, csv_version
        if semver_key(csv_version) > semver_key(desired_op_version):
            return "newer_csv", csv_op_name, csv_version
    return None, csv_op_name, csv_version


def _plan_version_ok(
    install_plan_name: str,
    csv_names: list[str],
    approved_op_version_map: dict[str, str],
) -> tuple[bool, str, str]:
    """Log the first version rejection for an InstallPlan."""
    reason, csv_op_name, csv_version = check_plan_versions(
        csv_names, approved_op_version_map
    )
    if reason == "malformed_csv":
        logger.info(
            "Install plan %s has malformed CSV name %s. Skipping.",
            install_plan_name,
            csv_op_name,
        )
        return False, "", ""
    if reason == "unmanaged_csv":
        logger.info(
            "Install plan %s includes unmanaged CSV %s. Skipping.",
            install_plan_name,
            csv_op_name,
        )
    if reason == "newer_csv":
        logger.info(
            "Install plan %s for %s %s is not at desired version %s. Skipping.",
            install_plan_name,
            csv_op_name,
            csv_version,
            approved_op_version_map[csv_op_name],
        )
    return reason is None, csv_op_name, csv_version


def _approve_plan(
    dry_run: bool,
    namespace: str,
    install_plan_name: str,
    csv_op_name: str,
    csv_version: str,
) -> None:
    """Patch a single InstallPlan's spec.approved field to True.

    Logs the approval intent before acting. In dry-run mode the patch is
    skipped. Raises RuntimeError if the oc patch command fails.
    """
    logger.info(
        "Approving InstallPlan %s for %s %s.",
        install_plan_name,
        csv_op_name,
        csv_version,
    )
    logger.info("[UPDATE] %s/%s:%s", namespace, csv_op_name, csv_version)
    if not dry_run:
        patch_result = run_oc_command([
            "oc",
            "patch",
            "installplan.operators.coreos.com",
            install_plan_name,
            "-n",
            namespace,
            "--type",
            "merge",
            "-p",
            json.dumps({"spec": {"approved": True}}),
        ])
        if patch_result.returncode != 0:
            log_subprocess_output(
                f"oc patch installplan/{install_plan_name} failed (exit {patch_result.returncode})",
                patch_result.stderr or "",
            )
            raise RuntimeError(
                f"oc patch installplan/{install_plan_name} failed (exit {patch_result.returncode})"
            )
        logger.info(
            "Approved InstallPlan %s for %s %s.",
            install_plan_name,
            csv_op_name,
            csv_version,
        )


def _retry_install_plan_poll(
    deadline: float,
    failure_message: str,
    timeout_message: str,
    cause: Exception | None = None,
) -> None:
    """Sleep before retrying InstallPlan retrieval, or raise at the deadline."""
    if time.monotonic() >= deadline:
        if cause is not None:
            raise TimeoutError(timeout_message) from cause
        raise TimeoutError(timeout_message)
    logger.warning("%s; retrying in 10 seconds.", failure_message)
    time.sleep(10)


def _get_install_plans(
    namespace: str,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Fetch InstallPlans in a namespace.

    When deadline is set, failed or timed-out queries are retried until it is
    reached; otherwise they raise immediately.
    """
    while True:
        try:
            result = run_oc_command([
                "oc",
                "get",
                "installplan.operators.coreos.com",
                "-n",
                namespace,
                "-o",
                "json",
            ])
        except TimeoutError as exc:
            if deadline is None:
                raise
            _retry_install_plan_poll(
                deadline,
                f"oc get installplan in {namespace} timed out",
                f"oc get installplan in {namespace} timed out for 30 minutes",
                exc,
            )
            continue

        if result.returncode != 0:
            log_subprocess_output(
                f"oc get installplan failed (exit {result.returncode})",
                result.stderr or "",
            )
            if deadline is None:
                raise RuntimeError(
                    f"oc get installplan in {namespace} failed "
                    f"(exit {result.returncode})"
                )
            _retry_install_plan_poll(
                deadline,
                f"oc get installplan in {namespace} failed",
                f"oc get installplan in {namespace} failed for 30 minutes "
                f"(exit {result.returncode})",
            )
            continue

        try:
            return json.loads(result.stdout)["items"]
        except (json.JSONDecodeError, KeyError) as exc:
            raise RuntimeError(
                f"oc get installplan in {namespace} returned unexpected output"
            ) from exc


def _approve_pending_plans(
    dry_run: bool,
    namespace: str,
    install_plans: list[dict[str, Any]],
    approved_op_version_map: dict[str, str],
) -> set[str]:
    """Approve RequiresApproval plans whose CSVs are within the approved range.

    Plans in other phases, plans already approved, or plans with unmanaged /
    too-new CSVs are skipped with an info log. Returns the CSV names of the
    plans approved by this call.
    """
    approved_csvs: set[str] = set()
    for install_plan in install_plans:
        install_plan_name = install_plan["metadata"]["name"]
        install_plan_status_phase = install_plan["status"]["phase"]
        install_plan_spec_csv_names = install_plan["spec"]["clusterServiceVersionNames"]
        if install_plan_status_phase != "RequiresApproval":
            logger.info(
                "Install plan %s is in phase %s with csvNames %s",
                install_plan_name,
                install_plan_status_phase,
                install_plan_spec_csv_names,
            )
            continue
        if install_plan["spec"].get("approved"):
            logger.info(
                "Install plan %s is already approved with csvNames %s",
                install_plan_name,
                install_plan_spec_csv_names,
            )
            continue
        ok, csv_op_name, csv_version = _plan_version_ok(
            install_plan_name, install_plan_spec_csv_names, approved_op_version_map
        )
        if ok:
            _approve_plan(
                dry_run, namespace, install_plan_name, csv_op_name, csv_version
            )
            approved_csvs.update(install_plan_spec_csv_names)
    return approved_csvs


def approve_install_plans(
    dry_run: bool,
    namespace: str,
    approved_op_version_map: dict[str, str],
) -> None:
    """Approve pending InstallPlans whose CSV versions are within the approved range.

    Fetches all InstallPlans in the namespace once and approves those in
    RequiresApproval phase whose CSVs are all known (present in
    approved_op_version_map) and do not exceed the desired version.

    Raises RuntimeError on oc command failures or unexpected API output.
    """
    install_plans = _get_install_plans(namespace, None)
    _approve_pending_plans(dry_run, namespace, install_plans, approved_op_version_map)


def _approve_upgrade_path(
    namespace: str,
    approved_op_version_map: dict[str, str],
    target_csvs: set[str],
) -> None:
    """Approve InstallPlans along the upgrade path until the targets are approved.

    OLM may only reach the target CSVs through intermediate versions (for
    example, a channel head whose skipRange does not cover the installed CSV),
    offering one InstallPlan per hop. Each poll approves the pending plans that
    are within the approved range, then stops once every target CSV belongs to
    an approved plan. The 30-minute deadline restarts whenever a plan is
    approved. Failed or timed-out queries are retried until the deadline.

    Raises TimeoutError if no approvable progress is made within the deadline.
    """
    deadline = time.monotonic() + 30 * 60
    while True:
        install_plans = _get_install_plans(namespace, deadline)
        approved_now = _approve_pending_plans(
            dry_run=False,
            namespace=namespace,
            install_plans=install_plans,
            approved_op_version_map=approved_op_version_map,
        )
        approved_csvs = approved_now | {
            csv_name
            for install_plan in install_plans
            if install_plan["spec"].get("approved")
            for csv_name in install_plan["spec"]["clusterServiceVersionNames"]
        }
        if target_csvs.issubset(approved_csvs):
            return
        if approved_now:
            logger.info(
                "Approved intermediate CSVs %s on the upgrade path to %s in "
                "namespace %s.",
                sorted(approved_now),
                sorted(target_csvs),
                namespace,
            )
            deadline = time.monotonic() + 30 * 60
        _retry_install_plan_poll(
            deadline,
            "Waiting for InstallPlans on the upgrade path to target CSVs "
            f"{sorted(target_csvs)} in namespace {namespace}",
            f"No InstallPlan containing target CSVs {sorted(target_csvs)} "
            f"appeared in namespace {namespace} within 30 minutes",
        )


def _present_csvs(namespace: str) -> set[str]:
    """Return the names of the ClusterServiceVersions in a namespace."""
    result = run_oc_command([
        "oc",
        "get",
        "clusterserviceversion.operators.coreos.com",
        "-n",
        namespace,
        "-o",
        "json",
    ])
    if result.returncode != 0:
        log_subprocess_output(
            f"oc get clusterserviceversion failed (exit {result.returncode})",
            result.stderr or "",
        )
        raise RuntimeError(
            f"oc get clusterserviceversion in {namespace} failed "
            f"(exit {result.returncode})"
        )
    try:
        return {csv["metadata"]["name"] for csv in json.loads(result.stdout)["items"]}
    except (json.JSONDecodeError, KeyError, TypeError) as exc:
        raise RuntimeError(
            f"oc get clusterserviceversion in {namespace} returned unexpected output"
        ) from exc


def reconcile(
    version: str,
    namespace: str,
    csv_names: list[str],
    dry_run: bool,
    channel: str | None = None,
    subscription_name: str | None = None,
) -> None:
    """Reconcile an operator Subscription and wait for each CSV to reach Succeeded.

    Normalises the version string ('+' → '-') to match the format OLM uses
    in CSV names. When a channel is provided, updates the Subscription before
    approving InstallPlans. While target CSVs are missing from the namespace,
    approves InstallPlans along the upgrade path until the missing CSVs are
    approved; OLM may have deleted the InstallPlans of CSVs that already exist.
    Deciding on the CSVs rather than the Subscription status
    lets a rerun resume from any stage: OLM reports the target as currentCSV
    before its InstallPlan is approved, and dependency InstallPlans can still be
    pending after the primary CSV is installed. For each CSV, waits up to 30
    minutes (polling every 10 s) for its phase to become Succeeded. The writes
    and CSV wait are skipped in dry-run mode.
    """
    op_version_map = csv_version_map(version, csv_names)
    upgrade_path_targets: set[str] | None = None
    if channel is not None:
        name = subscription_name or (csv_names[0] if csv_names else "")
        if not name:
            raise ValueError("A Subscription name is required when a channel is set")
        _update_subscription_channel(dry_run, namespace, name, channel)
        target_csvs = target_csv_names(op_version_map)
        if not dry_run:
            missing_csvs = target_csvs - _present_csvs(namespace)
            if missing_csvs:
                upgrade_path_targets = missing_csvs
    if upgrade_path_targets is None:
        approve_install_plans(dry_run, namespace, op_version_map)
    else:
        _approve_upgrade_path(namespace, op_version_map, upgrade_path_targets)
    for csv_name, csv_version in op_version_map.items():
        if not dry_run:
            logger.info(
                "Waiting for CSV %s.v%s in namespace %s to reach status.phase=Succeeded.",
                csv_name,
                csv_version,
                namespace,
            )
            wait_for_resource_status(
                "clusterserviceversion.operators.coreos.com",
                f"{csv_name}.v{csv_version}",
                "phase",
                "Succeeded",
                namespace=namespace,
                timeout_minutes=30,
                sleep_interval=10,
            )
            logger.info(
                "CSV %s.v%s in namespace %s reached status.phase=Succeeded.",
                csv_name,
                csv_version,
                namespace,
            )
