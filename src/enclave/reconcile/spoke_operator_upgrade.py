"""Temporarily enable OLM automatic approval through a root ACM Policy.

ACM supplies the effective placement and reads two named resources per spoke
through ManagedClusterViews. Only the root Policy carries the approval change
and the recovery record. The command never writes through a spoke kubeconfig.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass
from math import isfinite
from tempfile import NamedTemporaryFile
from time import monotonic, sleep, time
from typing import Any
from uuid import uuid4

from enclave.utils import run_oc_command

logger = logging.getLogger(__name__)

POLICY = "policies.policy.open-cluster-management.io"
ROOT_LABEL = "policy.open-cluster-management.io/root-policy"
VIEW = "managedclusterviews.view.open-cluster-management.io"
ANNOTATION = "enclave.redhat.com/spoke-operator-approval-window"
MARKER_PATH = "/metadata/annotations/" + ANNOTATION.replace("/", "~1")
OLM_API = "operators.coreos.com/v1alpha1"
POLL_SECONDS = 10

type Document = dict[str, Any]


class SpokeUpgradeError(RuntimeError):
    """The spoke approval window could not be opened, observed, or restored."""


def _valid_name(value: object) -> bool:
    """Accept Kubernetes resource names that are safe as oc arguments."""
    return (
        isinstance(value, str)
        and re.fullmatch(
            r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?(?:\.[a-z0-9](?:[-a-z0-9]*[a-z0-9])?)*",
            value,
        )
        is not None
    )


def _oc(*args: str, deadline: float | None = None) -> str:
    """Run a hub request and report failures without dumping resource payloads."""
    timeout = 15 if deadline is None else min(15, deadline - monotonic())
    if timeout <= 0:
        raise SpokeUpgradeError("The Automatic approval window expired")
    try:
        result = run_oc_command(["oc", "--request-timeout=10s", *args], timeout=timeout)
    except (TimeoutError, OSError) as exc:
        raise SpokeUpgradeError(f"oc {args[0]} failed: {exc}") from exc
    if result.returncode:
        raise SpokeUpgradeError(f"oc {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def _get(
    resource: str, namespace: str, name: str, *flags: str, deadline: float | None = None
) -> Document:
    """Read a single hub object, allowing empty output for optional reads."""
    result = _oc(
        "get", resource, name, "-n", namespace, "-o", "json", *flags, deadline=deadline
    )
    try:
        document = json.loads(result) if result else {}
    except ValueError as exc:
        raise SpokeUpgradeError(
            f"Invalid JSON for {resource} {namespace}/{name}"
        ) from exc
    if not isinstance(document, dict):
        raise SpokeUpgradeError(f"Invalid object for {resource} {namespace}/{name}")
    return document


@dataclass(frozen=True)
class Window:
    """Persist the exact operation, its original deadline, and view namespaces."""

    token: str
    namespace: str
    name: str
    csv: str
    expires: float
    clusters: list[str]

    @classmethod
    def read(cls, marker: str) -> "Window":
        """Validate the recovery record before using it to address resources."""
        try:
            data = json.loads(marker)
            window = cls(**data)
            token = data["token"]
            clusters = data["clusters"]
            valid_deadline = isfinite(data["expires"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise SpokeUpgradeError(f"Invalid {ANNOTATION} on the root Policy") from exc
        valid_token = isinstance(token, str) and re.fullmatch(r"[a-f0-9]{32}", token)
        if (
            not valid_token
            or not valid_deadline
            or not isinstance(clusters, list)
            or not clusters
            or not all(
                map(
                    _valid_name,
                    [window.namespace, window.name, window.csv, *window.clusters],
                )
            )
        ):
            raise SpokeUpgradeError(f"Invalid {ANNOTATION} on the root Policy")
        return window

    def view_name(self, suffix: str) -> str:
        """Name a temporary view for this operation and resource kind."""
        return f"enclave-operator-{self.token}-{suffix}"


def _clusters(policy: Document) -> list[str]:
    """Read ACM's effective per-cluster decisions, including pending replicas."""
    decisions = (policy.get("status") or {}).get("status") or []
    clusters = {item.get("clusternamespace") for item in decisions}
    if not clusters or not all(map(_valid_name, clusters)):
        raise SpokeUpgradeError("Root Policy has no usable ACM placement status")
    if "local-cluster" in clusters:
        raise SpokeUpgradeError("Root Policy also targets the hub local-cluster")
    return sorted(clusters)


def _find_subscription(
    policy: Document, namespace: str, name: str
) -> tuple[str, str | None, bool]:
    """Locate one literal present Subscription and its exact JSON patch path."""
    matches = []
    spec = policy["spec"]
    for template_index, template in enumerate(spec.get("policy-templates") or []):
        config = template["objectDefinition"]
        if (config.get("apiVersion"), config.get("kind")) != (
            "policy.open-cluster-management.io/v1",
            "ConfigurationPolicy",
        ):
            continue
        config_spec = config.get("spec") or {}
        if config_spec.get("object-templates-raw"):
            raise SpokeUpgradeError("Root Policy uses object-templates-raw")
        for object_index, entry in enumerate(config_spec.get("object-templates") or []):
            obj = entry["objectDefinition"]
            meta = obj.get("metadata") or {}
            if (
                obj.get("apiVersion"),
                obj.get("kind"),
                meta.get("namespace"),
                meta.get("name"),
            ) != (OLM_API, "Subscription", namespace, name):
                continue
            action = spec.get("remediationAction") or config_spec.get(
                "remediationAction"
            )
            enforce = (
                str(action).lower() == "enforce"
                and str(entry.get("complianceType")).lower()
                in {"musthave", "mustonlyhave"}
                and not spec.get("disabled")
            )
            path = (
                f"/spec/policy-templates/{template_index}/objectDefinition/spec"
                f"/object-templates/{object_index}/objectDefinition/spec/installPlanApproval"
            )
            approval = (obj.get("spec") or {}).get("installPlanApproval")
            matches.append((
                path,
                approval if isinstance(approval, str) else None,
                enforce,
            ))
    if len(matches) != 1:
        raise SpokeUpgradeError(
            f"Expected one embedded Subscription {namespace}/{name}; found {len(matches)}"
        )
    return matches[0]


def _annotations(policy: Document) -> Document:
    """Read the root Policy's metadata annotations."""
    return policy["metadata"].get("annotations") or {}


@dataclass(frozen=True)
class RootPolicy:
    """Address a single policy on the hub and guard field-level mutations."""

    namespace: str
    name: str

    def get(self, deadline: float | None = None) -> Document:
        """Read the root Policy and reject ACM-labeled replicas."""
        policy = _get(POLICY, self.namespace, self.name, deadline=deadline)
        if ROOT_LABEL in (policy["metadata"].get("labels") or {}):
            raise SpokeUpgradeError(
                "Expected the owning root Policy, got an ACM replica"
            )
        return policy

    def patch(
        self, policy: Document, *changes: Document, deadline: float | None = None
    ) -> None:
        """Apply a compare-and-set patch to the exact Policy revision read."""
        revision = policy["metadata"]["resourceVersion"]
        operations = [
            {"op": "test", "path": "/metadata/resourceVersion", "value": revision},
            *changes,
        ]
        _oc(
            "patch",
            POLICY,
            self.name,
            "-n",
            self.namespace,
            "--type=json",
            "-p",
            json.dumps(operations),
            deadline=deadline,
        )

    def restore(self, uid: str, window: Window) -> None:
        """Restore only this window on fresh reads, retrying version conflicts."""
        for _ in range(3):
            policy = self.get()
            marker = _annotations(policy).get(ANNOTATION)
            if policy["metadata"]["uid"] != uid or marker is None:
                return
            if Window.read(marker) != window:
                return
            path, approval, _ = _find_subscription(
                policy, window.namespace, window.name
            )
            if approval not in {"Manual", "Automatic"}:
                raise SpokeUpgradeError(
                    "Approval changed unexpectedly during the window"
                )
            changes = [{"op": "remove", "path": MARKER_PATH}]
            if approval == "Automatic":
                changes.insert(0, {"op": "replace", "path": path, "value": "Manual"})
            try:
                self.patch(policy, *changes)
            except SpokeUpgradeError:
                if (
                    self.get()["metadata"]["resourceVersion"]
                    == policy["metadata"]["resourceVersion"]
                ):
                    raise
            else:
                logger.info(
                    "[UPDATE] Restored Manual approval in Policy %s/%s",
                    self.namespace,
                    self.name,
                )
                return
        raise SpokeUpgradeError(
            "Could not restore Manual after concurrent Policy updates"
        )


def _start_view(cluster: str, window: Window, suffix: str, deadline: float) -> None:
    """Create a read-only ACM view scoped to one named OLM object."""
    kind, resource = _view_resource(window, suffix)
    name = window.view_name(suffix)
    expected = {
        "apiGroup": "operators.coreos.com",
        "version": "v1alpha1",
        "kind": kind,
        "namespace": window.namespace,
        "name": resource,
        "updateIntervalSeconds": POLL_SECONDS,
    }
    existing = _get(VIEW, cluster, name, "--ignore-not-found", deadline=deadline)
    if existing:
        if existing.get("spec", {}).get("scope") != expected:
            raise SpokeUpgradeError(f"Unexpected view scope on {cluster}/{name}")
        return
    view = {
        "apiVersion": "view.open-cluster-management.io/v1beta1",
        "kind": "ManagedClusterView",
        "metadata": {"namespace": cluster, "name": name},
        "spec": {"scope": expected},
    }
    with NamedTemporaryFile(mode="w", encoding="utf-8") as handle:
        json.dump(view, handle)
        handle.flush()
        _oc("create", "-f", handle.name, deadline=deadline)


def _view_resource(window: Window, suffix: str) -> tuple[str, str]:
    """Return the kind and name corresponding to a temporary view."""
    return (
        ("Subscription", window.name)
        if suffix == "sub"
        else ("ClusterServiceVersion", window.csv)
    )


def _observe(
    cluster: str, window: Window, suffix: str, deadline: float
) -> tuple[Document, str]:
    """Return status from a successful view or the controller's pending reason."""
    kind, expected_name = _view_resource(window, suffix)
    view = _get(VIEW, cluster, window.view_name(suffix), deadline=deadline)
    status = view.get("status") or {}
    processing: Document = next(
        (
            cond
            for cond in status.get("conditions", [])
            if cond.get("type") == "Processing"
        ),
        {},
    )
    if processing.get("status") != "True":
        return {}, processing.get("message") or "waiting for ManagedClusterView"
    result = status.get("result") or {}
    meta = result.get("metadata") or {}
    if (
        result.get("apiVersion"),
        result.get("kind"),
        meta.get("namespace"),
        meta.get("name"),
    ) != (OLM_API, kind, window.namespace, expected_name):
        raise SpokeUpgradeError(f"Unexpected {kind} result on {cluster}")
    return result.get("status") or {}, ""


def _check_placement(root: RootPolicy, window: Window, deadline: float) -> None:
    """Stop and restore if propagation scope or ownership changed."""
    policy = root.get(deadline)
    marker = _annotations(policy).get(ANNOTATION)
    if not marker or Window.read(marker) != window:
        raise SpokeUpgradeError("The Policy approval window changed while waiting")
    _, approval, enforce = _find_subscription(policy, window.namespace, window.name)
    if approval != "Automatic" or not enforce:
        raise SpokeUpgradeError("The root Policy no longer enforces Automatic approval")
    if _clusters(policy) != window.clusters:
        raise SpokeUpgradeError(
            "Root Policy placement changed during the approval window"
        )


def _wait(root: RootPolicy, window: Window, deadline: float) -> None:
    """Wait within the original deadline for the exact CSV on every placed spoke."""
    if monotonic() >= deadline:
        raise SpokeUpgradeError("The interrupted approval window expired")
    _check_placement(root, window, deadline)
    for cluster in window.clusters:
        _start_view(cluster, window, "sub", deadline)
        _start_view(cluster, window, "csv", deadline)

    pending: dict[str, str] = dict.fromkeys(window.clusters, "waiting for OLM views")
    while monotonic() < deadline:
        for cluster in window.clusters:
            if monotonic() >= deadline:
                break
            sub, sub_wait = _observe(cluster, window, "sub", deadline)
            csv, csv_wait = _observe(cluster, window, "csv", deadline)
            if (
                sub.get("installedCSV") == window.csv
                and csv.get("phase") == "Succeeded"
            ):
                pending.pop(cluster, None)
                continue
            plan = (sub.get("installPlanRef") or {}).get("name", "unknown")
            conditions = ", ".join(
                str(cond.get("reason") or cond.get("type"))
                for cond in sub.get("conditions", [])
                if cond.get("status") == "True"
            )
            pending[cluster] = (
                f"installedCSV={sub.get('installedCSV') or sub_wait or 'unset'}, "
                f"target CSV phase={csv.get('phase') or csv_wait or 'unset'}, "
                f"InstallPlan={plan}, conditions={conditions or 'none'}"
            )
        if monotonic() < deadline:
            _check_placement(root, window, deadline)
            if not pending:
                return
        sleep(max(0, min(POLL_SECONDS, deadline - monotonic())))
    detail = "; ".join(f"{cluster}: {state}" for cluster, state in pending.items())
    raise SpokeUpgradeError(f"Timed out waiting for {window.csv}: {detail}")


def _finish(root: RootPolicy, uid: str, window: Window) -> None:
    """Restore the root first, then remove this operation's temporary views."""
    root.restore(uid, window)
    errors = []
    for cluster in window.clusters:
        try:
            _oc(
                "delete",
                VIEW,
                window.view_name("sub"),
                window.view_name("csv"),
                "-n",
                cluster,
                "--ignore-not-found",
                "--wait=false",
            )
        except SpokeUpgradeError as exc:
            errors.append(f"{cluster}: {exc}")
    if errors:
        raise SpokeUpgradeError(
            "Could not remove temporary views: " + "; ".join(errors)
        )


def reconcile(
    policy_namespace: str,
    policy_name: str,
    subscription_namespace: str,
    subscription_name: str,
    target_csv: str,
    timeout: int,
) -> None:
    """Open or resume a bounded root Policy window and always attempt restoration."""
    target = (subscription_namespace, subscription_name, target_csv)
    if not all(map(_valid_name, (policy_namespace, policy_name, *target))):
        raise SpokeUpgradeError(
            "Policy, Subscription and CSV inputs must be Kubernetes names"
        )
    root = RootPolicy(policy_namespace, policy_name)
    policy = root.get()
    uid = policy["metadata"]["uid"]
    path, approval, enforce = _find_subscription(policy, *target[:2])
    marker = _annotations(policy).get(ANNOTATION)
    changes: list[Document] = []
    if marker is not None:
        window = Window.read(marker)
        if (window.namespace, window.name, window.csv) != target:
            raise SpokeUpgradeError(
                "Rerun the existing approval window with its original inputs"
            )
        logger.info("Recovering the existing spoke operator approval window")
    else:
        if not enforce or approval != "Manual":
            raise SpokeUpgradeError(
                "Expected an enforced Subscription with explicit Manual approval"
            )
        window = Window(uuid4().hex, *target, time() + timeout, _clusters(policy))
        marker = json.dumps(asdict(window))
        annotation: Document = {"op": "add", "path": MARKER_PATH, "value": marker}
        if policy["metadata"].get("annotations") is None:
            annotation = {
                "op": "add",
                "path": "/metadata/annotations",
                "value": {ANNOTATION: marker},
            }
        changes = [{"op": "replace", "path": path, "value": "Automatic"}, annotation]

    deadline = monotonic() + max(0, window.expires - time())
    try:
        if changes:
            root.patch(policy, *changes, deadline=deadline)
            logger.info(
                "[UPDATE] Opened Automatic approval window for %s across %s",
                subscription_name,
                ", ".join(window.clusters),
            )
        _wait(root, window, deadline)
    except BaseException:
        try:
            _finish(root, uid, window)
        except SpokeUpgradeError:
            logger.exception("Spoke approval window cleanup failed")
        raise
    else:
        _finish(root, uid, window)
