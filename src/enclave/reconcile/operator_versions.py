"""Operator subscription channel and InstallPlan reconciliation."""

import json
import logging
import re
import time
from collections.abc import Generator
from contextlib import contextmanager
from subprocess import CompletedProcess
from typing import Any, Literal

from enclave.utils import (
    log_subprocess_output,
    run_oc_command,
    semver_key,
)

logger = logging.getLogger(__name__)

RESTORE_APPROVAL_ANNOTATION = "enclave.redhat.com/restore-install-plan-approval"
NOT_UPGRADEABLE_REASON = "OperatorConditionNotUpgradeable"
NOT_UPGRADEABLE_GRACE_SECONDS = 5 * 60


class OperatorVersionsError(RuntimeError):
    """Base error for operator version reconciliation."""


class OperatorCommandError(OperatorVersionsError):
    """An oc command exited unsuccessfully."""


class OperatorOutputError(OperatorVersionsError):
    """An oc query returned unexpected output."""


class OperatorInputError(OperatorVersionsError, ValueError):
    """A Subscription reconciliation argument is invalid."""


class OperatorTimeoutError(OperatorVersionsError, TimeoutError):
    """An oc command or reconciliation wait timed out."""


class OperatorNotUpgradeableError(OperatorVersionsError):
    """OLM holds a target CSV because the installed operator is not upgradeable."""


def _run_oc(args: list[str]) -> CompletedProcess[str]:
    """Run an oc command and translate its timeout into an operator error."""
    try:
        return run_oc_command(args)
    except TimeoutError as exc:
        raise OperatorTimeoutError(str(exc)) from exc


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
        raise OperatorInputError(f"Invalid operator channel {channel!r}")

    result = _run_oc([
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
        raise OperatorCommandError(
            f"oc get subscription/{subscription_name} in {namespace} failed "
            f"(exit {result.returncode})"
        )
    try:
        subscription = json.loads(result.stdout)
        spec = subscription.get("spec") or {}
        current_channel = spec.get("channel")
        current_csv = (subscription.get("status") or {}).get("currentCSV")
    except (json.JSONDecodeError, AttributeError) as exc:
        raise OperatorOutputError(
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

    patch_result = _run_oc([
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
        raise OperatorCommandError(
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
    skipped. Raises OperatorCommandError if the oc patch command fails.
    """
    logger.info(
        "Approving InstallPlan %s for %s %s.",
        install_plan_name,
        csv_op_name,
        csv_version,
    )
    logger.info("[UPDATE] %s/%s:%s", namespace, csv_op_name, csv_version)
    if not dry_run:
        patch_result = _run_oc([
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
            raise OperatorCommandError(
                f"oc patch installplan/{install_plan_name} failed (exit {patch_result.returncode})"
            )
        logger.info(
            "Approved InstallPlan %s for %s %s.",
            install_plan_name,
            csv_op_name,
            csv_version,
        )


def _retry_poll(
    deadline: float,
    failure_message: str,
    timeout_message: str,
    cause: Exception | None = None,
) -> None:
    """Sleep 10 s before polling again, or raise at the deadline."""
    if time.monotonic() >= deadline:
        raise OperatorTimeoutError(timeout_message) from cause
    logger.warning("%s; retrying in 10 seconds.", failure_message)
    time.sleep(10)


def _list_resources(
    resource: str,
    namespace: str,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Fetch the items of an OLM resource type in a namespace.

    When deadline is set, failed or timed-out queries are retried until it is
    reached; otherwise they raise immediately.
    """
    kind = resource.split(".", 1)[0]
    while True:
        try:
            result = run_oc_command([
                "oc",
                "get",
                resource,
                "-n",
                namespace,
                "-o",
                "json",
            ])
        except TimeoutError as exc:
            if deadline is None:
                raise OperatorTimeoutError(str(exc)) from exc
            _retry_poll(
                deadline,
                f"oc get {kind} in {namespace} timed out",
                f"oc get {kind} in {namespace} timed out for 30 minutes",
                exc,
            )
            continue

        if result.returncode != 0:
            log_subprocess_output(
                f"oc get {kind} failed (exit {result.returncode})",
                result.stderr or "",
            )
            if deadline is None:
                raise OperatorCommandError(
                    f"oc get {kind} in {namespace} failed (exit {result.returncode})"
                )
            _retry_poll(
                deadline,
                f"oc get {kind} in {namespace} failed",
                f"oc get {kind} in {namespace} failed for 30 minutes "
                f"(exit {result.returncode})",
            )
            continue

        try:
            items = json.loads(result.stdout)["items"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            raise OperatorOutputError(
                f"oc get {kind} in {namespace} returned unexpected output"
            ) from exc
        if not isinstance(items, list):
            raise OperatorOutputError(
                f"oc get {kind} in {namespace} returned unexpected output"
            )
        return items


def _get_install_plans(
    namespace: str,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Fetch InstallPlans in a namespace, retrying until deadline when it is set."""
    return _list_resources("installplan.operators.coreos.com", namespace, deadline)


def _get_csvs(
    namespace: str,
    deadline: float | None,
) -> list[dict[str, Any]]:
    """Fetch ClusterServiceVersions in a namespace, retrying until deadline if set."""
    return _list_resources(
        "clusterserviceversion.operators.coreos.com", namespace, deadline
    )


def _not_upgradeable_csvs(
    csvs: list[dict[str, Any]], op_version_map: dict[str, str]
) -> dict[str, str]:
    """Map managed CSVs that OLM holds as not upgradeable to their status message.

    OLM leaves a replacing CSV in phase Pending with reason
    OperatorConditionNotUpgradeable while the operator it replaces reports
    Upgradeable=False.
    """
    prefixes = tuple(f"{name}.v" for name in op_version_map)
    blocked: dict[str, str] = {}
    for csv in csvs:
        name = (csv.get("metadata") or {}).get("name") or ""
        status = csv.get("status") or {}
        if (
            name.startswith(prefixes)
            and status.get("phase") == "Pending"
            and status.get("reason") == NOT_UPGRADEABLE_REASON
        ):
            blocked[name] = status.get("message") or NOT_UPGRADEABLE_REASON
    return blocked


def _check_upgradeable(
    namespace: str,
    csvs: list[dict[str, Any]],
    op_version_map: dict[str, str],
    blocked_since: float | None,
) -> float | None:
    """Track how long managed CSVs are held as not upgradeable.

    Returns the monotonic time the hold was first seen, or None when no CSV is
    held. Logs each hold as a warning and raises OperatorNotUpgradeableError
    once it has lasted NOT_UPGRADEABLE_GRACE_SECONDS.
    """
    blocked = _not_upgradeable_csvs(csvs, op_version_map)
    if not blocked:
        return None
    now = time.monotonic()
    if blocked_since is None:
        blocked_since = now
    details = "; ".join(
        f"{name}: {message}" for name, message in sorted(blocked.items())
    )
    if now - blocked_since >= NOT_UPGRADEABLE_GRACE_SECONDS:
        raise OperatorNotUpgradeableError(
            f"OLM is holding CSVs in namespace {namespace} because the installed "
            f"operator reports it is not upgradeable: {details}"
        )
    logger.warning(
        "OLM is holding CSVs in namespace %s because the installed operator "
        "reports it is not upgradeable: %s",
        namespace,
        details,
    )
    return blocked_since


def _approve_pending_plans(
    dry_run: bool,
    namespace: str,
    install_plans: list[dict[str, Any]],
    approved_op_version_map: dict[str, str],
) -> set[str]:
    """Approve RequiresApproval plans whose CSVs are within the approved range.

    Plans without a status phase, plans in other phases, plans already
    approved, or plans with unmanaged / too-new CSVs are skipped with an info
    log. OLM leaves a plan without a status until it first processes it, and
    may abandon such a plan when it creates a replacement. Returns the CSV
    names of the plans approved by this call.
    """
    approved_csvs: set[str] = set()
    for install_plan in install_plans:
        install_plan_name = install_plan["metadata"]["name"]
        install_plan_status_phase = (install_plan.get("status") or {}).get("phase")
        install_plan_spec_csv_names = install_plan["spec"]["clusterServiceVersionNames"]
        if install_plan_status_phase is None:
            logger.info(
                "Install plan %s has no status phase yet with csvNames %s",
                install_plan_name,
                install_plan_spec_csv_names,
            )
            continue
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

    Raises OperatorVersionsError on oc command failures, timeouts, or
    unexpected API output.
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

    Raises OperatorTimeoutError if no approvable progress is made within the
    deadline, and OperatorNotUpgradeableError if a managed CSV is held as not
    upgradeable for NOT_UPGRADEABLE_GRACE_SECONDS.
    """
    deadline = time.monotonic() + 30 * 60
    blocked_since: float | None = None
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
        blocked_since = _check_upgradeable(
            namespace,
            _get_csvs(namespace, deadline),
            approved_op_version_map,
            blocked_since,
        )
        _retry_poll(
            deadline,
            "Waiting for InstallPlans on the upgrade path to target CSVs "
            f"{sorted(target_csvs)} in namespace {namespace}",
            f"No InstallPlan containing target CSVs {sorted(target_csvs)} "
            f"appeared in namespace {namespace} within 30 minutes",
        )


def _present_csvs(namespace: str) -> set[str]:
    """Return the names of the ClusterServiceVersions in a namespace."""
    try:
        return {csv["metadata"]["name"] for csv in _get_csvs(namespace, None)}
    except (KeyError, TypeError) as exc:
        raise OperatorOutputError(
            f"oc get clusterserviceversion in {namespace} returned unexpected output"
        ) from exc


def _get_install_plan_approval(
    namespace: str, subscription_name: str
) -> tuple[str | None, str | None]:
    """Return a Subscription's installPlanApproval and restore annotation."""
    result = _run_oc([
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
        raise OperatorCommandError(
            f"oc get subscription/{subscription_name} in {namespace} failed "
            f"(exit {result.returncode})"
        )
    try:
        subscription = json.loads(result.stdout)
        approval = (subscription.get("spec") or {}).get("installPlanApproval")
        annotations = (subscription.get("metadata") or {}).get("annotations") or {}
        restore_to = annotations.get(RESTORE_APPROVAL_ANNOTATION)
    except (json.JSONDecodeError, AttributeError) as exc:
        raise OperatorOutputError(
            f"oc get subscription/{subscription_name} in {namespace} "
            "returned unexpected output"
        ) from exc
    return approval, restore_to


def _set_install_plan_approval(
    namespace: str, subscription_name: str, approval: str, restore_to: str | None
) -> None:
    """Set a Subscription's installPlanApproval and its restore annotation.

    A restore_to of None removes the annotation.
    """
    patch = {
        "metadata": {"annotations": {RESTORE_APPROVAL_ANNOTATION: restore_to}},
        "spec": {"installPlanApproval": approval},
    }
    result = _run_oc([
        "oc",
        "patch",
        "subscription.operators.coreos.com",
        subscription_name,
        "-n",
        namespace,
        "--type",
        "merge",
        "-p",
        json.dumps(patch),
    ])
    if result.returncode != 0:
        log_subprocess_output(
            f"oc patch subscription/{subscription_name} failed "
            f"(exit {result.returncode})",
            result.stderr or "",
        )
        raise OperatorCommandError(
            f"oc patch subscription/{subscription_name} in {namespace} failed "
            f"(exit {result.returncode})"
        )
    logger.info(
        "[UPDATE] %s/%s installPlanApproval=%s", namespace, subscription_name, approval
    )


@contextmanager
def _automatic_approval_window(
    namespace: str, subscription_name: str, *, open_window: bool
) -> Generator[None]:
    """Use Automatic InstallPlan approval for a Manual Subscription, then restore it.

    With open_window, a Manual Subscription is switched to Automatic and
    annotated with the approval to restore. On exit, a Subscription carrying
    the annotation, set here or left by an interrupted run, is set back to
    Manual and the annotation is removed. The restore also runs when the
    switch to Automatic fails, since the API may have applied that patch.
    When the body or the switch raises, a failed restore is logged and the
    original exception propagates; otherwise a failed restore raises.
    """
    approval, restore_to = _get_install_plan_approval(namespace, subscription_name)
    open_automatic = open_window and approval == "Manual"
    restore = open_automatic or restore_to == "Manual"

    def restore_manual() -> None:
        """Set the Subscription back to Manual and remove the annotation."""
        logger.info(
            "Restoring Manual InstallPlan approval on Subscription %s in namespace %s.",
            subscription_name,
            namespace,
        )
        _set_install_plan_approval(namespace, subscription_name, "Manual", None)

    try:
        if open_automatic:
            logger.info(
                "Switching Subscription %s in namespace %s to Automatic "
                "InstallPlan approval until the upgrade completes.",
                subscription_name,
                namespace,
            )
            _set_install_plan_approval(
                namespace, subscription_name, "Automatic", "Manual"
            )
        yield
    except BaseException:
        if restore:
            try:
                restore_manual()
            except OperatorVersionsError:
                logger.warning(
                    "Manual InstallPlan approval was not restored on Subscription "
                    "%s in namespace %s; the next reconcile retries it.",
                    subscription_name,
                    namespace,
                    exc_info=True,
                )
        raise
    else:
        if restore:
            restore_manual()


def reconcile(
    version: str,
    namespace: str,
    csv_names: list[str],
    dry_run: bool,
    channel: str | None = None,
    subscription_name: str | None = None,
    csv_mirror: bool = False,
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
    pending after the primary CSV is installed. Then waits for every CSV to
    reach phase Succeeded, polling every 10 s with a 30-minute deadline that
    restarts on progress. Either wait fails early when OLM holds a managed CSV
    as not upgradeable for NOT_UPGRADEABLE_GRACE_SECONDS. The writes and CSV
    wait are skipped in dry-run mode.

    For a csvMirror operator with a channel, the Subscription uses Automatic
    InstallPlan approval while an upgrade is approved and installed, and is set
    back to Manual afterwards. The operator approves the InstallPlans of the
    packages it manages as soon as OLM creates them, and that write can keep
    OLM from ever processing a Manual plan.
    """
    op_version_map = csv_version_map(version, csv_names)
    upgrade_path_targets: set[str] | None = None
    name = ""
    if channel is not None:
        name = subscription_name or (csv_names[0] if csv_names else "")
        if not name:
            raise OperatorInputError(
                "A Subscription name is required when a channel is set"
            )
        _update_subscription_channel(dry_run, namespace, name, channel)
        target_csvs = target_csv_names(op_version_map)
        if not dry_run:
            missing_csvs = target_csvs - _present_csvs(namespace)
            if missing_csvs:
                upgrade_path_targets = missing_csvs
    if csv_mirror and name and not dry_run:
        with _automatic_approval_window(
            namespace, name, open_window=upgrade_path_targets is not None
        ):
            _approve_and_wait(dry_run, namespace, op_version_map, upgrade_path_targets)
    else:
        _approve_and_wait(dry_run, namespace, op_version_map, upgrade_path_targets)


def _approve_and_wait(
    dry_run: bool,
    namespace: str,
    op_version_map: dict[str, str],
    upgrade_path_targets: set[str] | None,
) -> None:
    """Approve InstallPlans, then wait for each target CSV to reach Succeeded."""
    if upgrade_path_targets is None:
        approve_install_plans(dry_run, namespace, op_version_map)
    else:
        _approve_upgrade_path(namespace, op_version_map, upgrade_path_targets)
    if not dry_run:
        _wait_for_csvs(namespace, op_version_map)


def _wait_for_csvs(namespace: str, op_version_map: dict[str, str]) -> None:
    """Wait for every target CSV to reach phase Succeeded.

    Polls the namespace CSVs every 10 s. The 30-minute deadline restarts
    whenever another target CSV succeeds. Failed or timed-out queries are
    retried until the deadline.

    Raises OperatorTimeoutError if the CSVs do not all succeed within the
    deadline, and OperatorNotUpgradeableError if a managed CSV is held as not
    upgradeable for NOT_UPGRADEABLE_GRACE_SECONDS.
    """
    targets = target_csv_names(op_version_map)
    logger.info(
        "Waiting for CSVs %s in namespace %s to reach status.phase=Succeeded.",
        sorted(targets),
        namespace,
    )
    deadline = time.monotonic() + 30 * 60
    blocked_since: float | None = None
    succeeded: set[str] = set()
    while True:
        csvs = _get_csvs(namespace, deadline)
        phases = {
            (csv.get("metadata") or {}).get("name"): (csv.get("status") or {}).get(
                "phase"
            )
            for csv in csvs
        }
        now_succeeded = {name for name in targets if phases.get(name) == "Succeeded"}
        for name in sorted(now_succeeded - succeeded):
            logger.info(
                "CSV %s in namespace %s reached status.phase=Succeeded.",
                name,
                namespace,
            )
        if now_succeeded - succeeded:
            deadline = time.monotonic() + 30 * 60
        succeeded = now_succeeded
        if targets <= succeeded:
            return
        blocked_since = _check_upgradeable(
            namespace, csvs, op_version_map, blocked_since
        )
        pending = {name: phases.get(name) for name in sorted(targets - succeeded)}
        _retry_poll(
            deadline,
            f"Waiting for CSVs in namespace {namespace} to reach "
            f"status.phase=Succeeded (current phases: {pending})",
            f"CSVs in namespace {namespace} did not reach status.phase=Succeeded "
            f"within 30 minutes (current phases: {pending})",
        )
