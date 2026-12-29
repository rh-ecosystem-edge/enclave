"""Temporarily enable OLM automatic approval through a root ACM Policy.

ACM supplies the effective placement and reads two named resources per spoke
through ManagedClusterViews. Only the root Policy carries the approval change
and the recovery record. The command never writes through a spoke kubeconfig.
"""

import json
import logging
import re
from dataclasses import asdict, dataclass, replace
from math import isfinite
from tempfile import NamedTemporaryFile
from time import monotonic, sleep, time
from typing import Any, Never
from uuid import uuid4

from enclave.utils import run_oc_command

logger = logging.getLogger(__name__)

POLICY_GROUP = "policy.open-cluster-management.io"
CLUSTER_GROUP = "cluster.open-cluster-management.io"
POLICY = "policies." + POLICY_GROUP
ROOT_LABEL = "policy.open-cluster-management.io/root-policy"
VIEW = "managedclusterviews.view.open-cluster-management.io"
ANNOTATION = "enclave.redhat.com/spoke-operator-approval-window"
MARKER_PATH = "/metadata/annotations/" + ANNOTATION.replace("/", "~1")
OLM_API = "operators.coreos.com/v1alpha1"
POLL_SECONDS = 10
CLEANUP_SECONDS = 60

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
    scope = ("-n", namespace) if namespace else ()
    return _get_json(resource, name, *scope, *flags, deadline=deadline)


def _get_json(resource: str, *args: str, deadline: float | None) -> Document:
    """Decode one named object or a list from the hub."""
    result = _oc("get", resource, *args, "-o", "json", deadline=deadline)
    try:
        document = json.loads(result) if result else {}
    except ValueError as exc:
        raise SpokeUpgradeError(f"Invalid JSON for {resource}") from exc
    if not isinstance(document, dict):
        raise SpokeUpgradeError(f"Invalid object for {resource}")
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
    closing: bool = False

    def marker(self) -> str:
        """Encode the recovery record for the Policy annotation."""
        return json.dumps(asdict(self))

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
        closing: object = data.get("closing", False)
        valid_token = isinstance(token, str) and re.fullmatch(r"[a-f0-9]{32}", token)
        valid_clusters = isinstance(clusters, list) and bool(clusters)
        if (
            not valid_token
            or not valid_deadline
            or not isinstance(closing, bool)
            or not valid_clusters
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


def _status_clusters(policy: Document) -> set[str]:
    """Read the placements last reported by ACM, including pending replicas."""
    decisions = (policy.get("status") or {}).get("status") or []
    clusters = {item.get("clusternamespace") for item in decisions}
    if not clusters or not all(map(_valid_name, clusters)):
        raise SpokeUpgradeError("Root Policy has no usable ACM placement status")
    return clusters


def _places_policy(binding: Document, root: "RootPolicy", deadline: float) -> bool:
    """Identify bindings that select the Policy directly or through a PolicySet."""
    subjects = [
        subject
        for subject in binding.get("subjects") or []
        if subject.get("apiGroup") == POLICY_GROUP
    ]
    if any((s.get("kind"), s.get("name")) == ("Policy", root.name) for s in subjects):
        return True
    for subject in subjects:
        if subject.get("kind") != "PolicySet":
            continue
        policy_set = _get(
            "policysets." + POLICY_GROUP,
            root.namespace,
            subject["name"],
            "--ignore-not-found",
            deadline=deadline,
        )
        spec = policy_set.get("spec") or {}
        if root.name in (spec.get("policies") or []):
            if any(
                exclusion.get("policyName") == root.name
                for exclusion in spec.get("exclusions") or []
            ):
                raise SpokeUpgradeError("PolicySet exclusions are unsupported")
            return True
    return False


def _binding_clusters(binding: Document, namespace: str, deadline: float) -> set[str]:
    """Read all decision shards for a binding's Placement or PlacementRule."""
    ref = binding["placementRef"]
    name = ref["name"]
    match ref.get("kind"), ref.get("apiGroup"):
        case "Placement", group if group == CLUSTER_GROUP:
            _get("placements." + group, namespace, name, deadline=deadline)
            decisions = _get_json(
                "placementdecisions." + group,
                "-n",
                namespace,
                "-l",
                f"{group}/placement={name}",
                deadline=deadline,
            )["items"]
        case "PlacementRule", "apps.open-cluster-management.io":
            decisions = [
                _get(
                    "placementrules." + ref["apiGroup"],
                    namespace,
                    name,
                    deadline=deadline,
                )
            ]
        case _:
            raise SpokeUpgradeError(
                "Root Policy has an unsupported placement reference"
            )
    return {
        decision["clusterName"]
        for item in decisions
        for decision in (item.get("status") or {}).get("decisions") or []
    }


def _clusters(root: "RootPolicy", policy: Document, deadline: float) -> list[str]:
    """Verify the root's published placement against current binding decisions."""
    reported = _status_clusters(policy)
    bindings = _get_json(
        "placementbindings." + POLICY_GROUP,
        "-n",
        root.namespace,
        deadline=deadline,
    )
    selected: set[str] = set()
    for binding in bindings["items"]:
        if not _places_policy(binding, root, deadline):
            continue
        if binding.get("subFilter"):
            raise SpokeUpgradeError("Restricted placement bindings are unsupported")
        selected.update(_binding_clusters(binding, root.namespace, deadline))
    if reported != selected:
        raise SpokeUpgradeError(
            "Root Policy placement changed or has not caught up to its decisions"
        )
    if "local-cluster" in selected:
        raise SpokeUpgradeError("Root Policy also targets the hub local-cluster")
    local = _get_json(
        "managedclusters." + CLUSTER_GROUP,
        "-l",
        "local-cluster=true",
        deadline=deadline,
    )
    if selected.intersection(item["metadata"]["name"] for item in local["items"]):
        raise SpokeUpgradeError("Root Policy also targets a hub-managed local cluster")
    return sorted(selected)


def _find_subscription(
    policy: Document, namespace: str, name: str, *, restoring: bool = False
) -> tuple[str, str | None, bool]:
    """Locate one literal present Subscription and its exact JSON patch path."""
    matches = []
    spec = policy["spec"]
    for template_index, template in enumerate(spec.get("policy-templates") or []):
        config = template.get("objectDefinition") or {}
        if (config.get("apiVersion"), config.get("kind")) != (
            "policy.open-cluster-management.io/v1",
            "ConfigurationPolicy",
        ):
            continue
        config_spec = config.get("spec") or {}
        if not restoring and config_spec.get("object-templates-raw") is not None:
            raise SpokeUpgradeError("Root Policy uses object-templates-raw")
        for object_index, entry in enumerate(config_spec.get("object-templates") or []):
            obj = entry.get("objectDefinition") or {}
            meta = obj.get("metadata") or {}
            if (
                obj.get("apiVersion"),
                obj.get("kind"),
                meta.get("namespace"),
                meta.get("name"),
            ) != (OLM_API, "Subscription", namespace, name):
                if (
                    not restoring
                    and obj.get("kind") == "Subscription"
                    and any(
                        "{{" in str(meta.get(field)) for field in ("name", "namespace")
                    )
                ):
                    raise SpokeUpgradeError(
                        "A templated Subscription identity can overlap the target"
                    )
                if (
                    not restoring
                    and obj.get("kind") == "Subscription"
                    and meta.get("name") == name
                    and not meta.get("namespace")
                ):
                    raise SpokeUpgradeError("A Subscription namespace must be explicit")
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


def _cleanup_changes(
    policy: Document, current: Window, *, release: bool
) -> list[Document]:
    """Build a patch that fences opening requests before releasing the record."""
    path, approval, _ = _find_subscription(
        policy, current.namespace, current.name, restoring=True
    )
    if release:
        if not current.closing or approval != "Manual":
            raise SpokeUpgradeError("Approval changed before view cleanup ended")
        return [{"op": "remove", "path": MARKER_PATH}]
    if approval not in {"Manual", "Automatic"}:
        raise SpokeUpgradeError("Approval changed unexpectedly during the window")
    changes = []
    if approval == "Automatic":
        changes.append({"op": "replace", "path": path, "value": "Manual"})
    if changes or not current.closing:
        changes.append({
            "op": "replace",
            "path": MARKER_PATH,
            "value": replace(current, closing=True).marker(),
        })
    return changes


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

    def update_cleanup(
        self, uid: str, window: Window, deadline: float, *, release: bool = False
    ) -> bool:
        """Restore Manual before deleting views, then release the recovery record."""
        last_error = None
        for _ in range(3):
            policy = self.get(deadline)
            marker = _annotations(policy).get(ANNOTATION)
            if policy["metadata"]["uid"] != uid or marker is None:
                return False
            current = Window.read(marker)
            if replace(current, closing=window.closing) != window:
                return False
            changes = _cleanup_changes(policy, current, release=release)
            if not changes:
                return True
            try:
                self.patch(policy, *changes, deadline=deadline)
            except SpokeUpgradeError as exc:
                if (
                    self.get(deadline)["metadata"]["resourceVersion"]
                    == policy["metadata"]["resourceVersion"]
                ):
                    raise
                last_error = exc
            else:
                if changes[0].get("value") == "Manual":
                    logger.info(
                        "[UPDATE] Restored Manual approval in Policy %s/%s",
                        self.namespace,
                        self.name,
                    )
                return True
        raise SpokeUpgradeError(
            "Could not update cleanup state after concurrent Policy updates"
        ) from last_error


def _start_view(cluster: str, window: Window, suffix: str, deadline: float) -> None:
    """Create a read-only ACM view scoped to one named OLM object."""
    view = {
        "apiVersion": "view.open-cluster-management.io/v1beta1",
        "kind": "ManagedClusterView",
        "metadata": {"namespace": cluster, "name": window.view_name(suffix)},
        "spec": {"scope": _view_scope(window, suffix)},
    }
    with NamedTemporaryFile(mode="w", encoding="utf-8") as handle:
        json.dump(view, handle)
        handle.flush()
        _oc("create", "-f", handle.name, deadline=deadline)


def _view_scope(window: Window, suffix: str) -> Document:
    """Return the scope that a temporary view must retain."""
    kind, name = (
        ("Subscription", window.name)
        if suffix == "sub"
        else ("ClusterServiceVersion", window.csv)
    )
    return {
        "apiGroup": "operators.coreos.com",
        "version": "v1alpha1",
        "kind": kind,
        "namespace": window.namespace,
        "name": name,
        "updateIntervalSeconds": POLL_SECONDS,
    }


def _observe(
    cluster: str, window: Window, suffix: str, deadline: float
) -> tuple[Document, str]:
    """Return the viewed object or the controller's pending reason."""
    name = window.view_name(suffix)
    view = _get(VIEW, cluster, name, deadline=deadline)
    scope = _view_scope(window, suffix)
    if (view.get("spec") or {}).get("scope") != scope:
        raise SpokeUpgradeError(f"Unexpected view scope on {cluster}/{name}")
    status = view.get("status") or {}
    processing: Document = next(
        (
            cond
            for cond in status.get("conditions", [])
            if cond.get("type") == "Processing"
        ),
        {},
    )
    if processing.get("status") != "True" or (
        processing.get("observedGeneration", 0)
        and processing["observedGeneration"] != view["metadata"].get("generation")
    ):
        return {}, processing.get("message") or "waiting for ManagedClusterView"
    result = status.get("result") or {}
    meta = result.get("metadata") or {}
    if (
        result.get("apiVersion"),
        result.get("kind"),
        meta.get("namespace"),
        meta.get("name"),
    ) != (OLM_API, scope["kind"], window.namespace, scope["name"]):
        raise SpokeUpgradeError(f"Unexpected {scope['kind']} result on {cluster}")
    if meta.get("deletionTimestamp"):
        return {}, f"{scope['kind']} is being deleted"
    return result, ""


def _check_placement(
    root: RootPolicy, uid: str, window: Window, approval: str, deadline: float
) -> tuple[Document, str]:
    """Stop and restore if propagation scope or ownership changed."""
    policy = root.get(deadline)
    marker = _annotations(policy).get(ANNOTATION)
    if policy["metadata"]["uid"] != uid or not marker or Window.read(marker) != window:
        raise SpokeUpgradeError("The Policy approval window changed while waiting")
    path, actual, enforce = _find_subscription(policy, window.namespace, window.name)
    if actual != approval or not enforce:
        raise SpokeUpgradeError(
            f"The root Policy no longer enforces {approval} approval"
        )
    if _clusters(root, policy, deadline) != window.clusters:
        raise SpokeUpgradeError(
            "Root Policy placement changed during the approval window"
        )
    return policy, path


def _wait_for_manual(
    root: RootPolicy, uid: str, window: Window, deadline: float
) -> tuple[Document, str]:
    """Establish a Manual baseline on every spoke before opening the window."""
    pending = dict.fromkeys(window.clusters, "waiting for ManagedClusterView")
    while monotonic() < deadline:
        pending = {}
        for cluster in window.clusters:
            subscription, reason = _observe(cluster, window, "sub", deadline)
            approval = (subscription.get("spec") or {}).get("installPlanApproval")
            if approval != "Manual":
                pending[cluster] = reason or f"approval={approval or 'unset'}"
        policy, path = _check_placement(root, uid, window, "Manual", deadline)
        if not pending:
            return policy, path
        sleep(max(0, min(POLL_SECONDS, deadline - monotonic())))
    raise SpokeUpgradeError(
        "Timed out waiting for explicit Manual approval on: "
        + "; ".join(f"{cluster}: {reason}" for cluster, reason in pending.items())
    )


def _wait(root: RootPolicy, uid: str, window: Window, deadline: float) -> None:
    """Wait within the original deadline for the exact CSV on every placed spoke."""
    pending: dict[str, str] = dict.fromkeys(window.clusters, "waiting for OLM views")
    while monotonic() < deadline:
        for cluster in window.clusters:
            if monotonic() >= deadline:
                break
            subscription, sub_wait = _observe(cluster, window, "sub", deadline)
            target_csv, csv_wait = _observe(cluster, window, "csv", deadline)
            approval = (subscription.get("spec") or {}).get("installPlanApproval")
            sub = subscription.get("status") or {}
            csv = target_csv.get("status") or {}
            if (
                approval == "Automatic"
                and sub.get("installedCSV") == window.csv
                and sub.get("currentCSV") in {None, "", window.csv}
                and csv.get("phase") == "Succeeded"
            ):
                pending.pop(cluster, None)
                continue
            plan = (sub.get("installPlanRef") or sub.get("installplan") or {}).get(
                "name", "unknown"
            )
            conditions = ", ".join(
                str(cond.get("reason") or cond.get("type"))
                for cond in sub.get("conditions", [])
                if cond.get("status") == "True"
            )
            pending[cluster] = (
                f"installedCSV={sub.get('installedCSV') or sub_wait or 'unset'}, "
                f"target CSV phase={csv.get('phase') or csv_wait or 'unset'}, "
                f"approval={approval or 'unset'}, currentCSV={sub.get('currentCSV') or 'unset'}, "
                f"InstallPlan={plan}, conditions={conditions or 'none'}"
            )
        if monotonic() < deadline:
            _check_placement(root, uid, window, "Automatic", deadline)
            if not pending:
                return
        sleep(max(0, min(POLL_SECONDS, deadline - monotonic())))
    detail = "; ".join(f"{cluster}: {state}" for cluster, state in pending.items())
    raise SpokeUpgradeError(f"Timed out waiting for {window.csv}: {detail}")


def _finish(root: RootPolicy, uid: str, window: Window) -> bool:
    """Restore the root first, then remove this operation's temporary views."""
    deadline = monotonic() + CLEANUP_SECONDS
    if not root.update_cleanup(uid, window, deadline):
        return False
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
                deadline=deadline,
            )
        except SpokeUpgradeError as exc:
            errors.append(f"{cluster}: {exc}")
    if errors:
        raise SpokeUpgradeError(
            "Could not remove temporary views: " + "; ".join(errors)
        )
    return root.update_cleanup(uid, window, deadline, release=True)


def _recover(
    root: RootPolicy, uid: str, window: Window, target: tuple[str, str, str]
) -> Never:
    """Recover an abandoned window without joining an invocation still running."""
    if (window.namespace, window.name, window.csv) != target:
        raise SpokeUpgradeError(
            "Rerun the existing approval window with its original inputs"
        )
    if not window.closing and time() < window.expires:
        raise SpokeUpgradeError("An approval window is already active on this Policy")
    if not _finish(root, uid, window):
        raise SpokeUpgradeError("The Policy approval window changed during recovery")
    raise SpokeUpgradeError(
        "Cleaned up the interrupted approval window. Rerun to start a new upgrade."
    )


def _open(root: RootPolicy, uid: str, window: Window, deadline: float) -> None:
    """Set up observations on all spokes and open Automatic approval once."""
    for cluster in window.clusters:
        _start_view(cluster, window, "sub", deadline)
    policy, path = _wait_for_manual(root, uid, window, deadline)
    root.patch(
        policy,
        {"op": "replace", "path": path, "value": "Automatic"},
        deadline=deadline,
    )
    logger.info(
        "[UPDATE] Opened Automatic approval window for %s across %s",
        window.name,
        ", ".join(window.clusters),
    )
    _check_placement(root, uid, window, "Automatic", deadline)
    for cluster in window.clusters:
        _start_view(cluster, window, "csv", deadline)


def reconcile(
    policy_namespace: str,
    policy_name: str,
    subscription_namespace: str,
    subscription_name: str,
    target_csv: str,
    timeout: int,
) -> None:
    """Open a bounded root Policy window or clean up an interrupted one."""
    target = (subscription_namespace, subscription_name, target_csv)
    if not all(map(_valid_name, (policy_namespace, policy_name, *target))):
        raise SpokeUpgradeError(
            "Policy, Subscription and CSV inputs must be Kubernetes names"
        )
    root = RootPolicy(policy_namespace, policy_name)
    policy = root.get()
    uid = policy["metadata"]["uid"]
    marker = _annotations(policy).get(ANNOTATION)
    if marker is not None:
        _recover(root, uid, Window.read(marker), target)

    _, approval, enforce = _find_subscription(policy, *target[:2])
    if not enforce or approval != "Manual":
        raise SpokeUpgradeError(
            "Expected an enforced Subscription with explicit Manual approval"
        )
    deadline = monotonic() + timeout
    expires = time() + timeout
    window = Window(uuid4().hex, *target, expires, _clusters(root, policy, deadline))
    annotation: Document = {"op": "add", "path": MARKER_PATH, "value": window.marker()}
    if policy["metadata"].get("annotations") is None:
        annotation = {
            "op": "add",
            "path": "/metadata/annotations",
            "value": {ANNOTATION: window.marker()},
        }
    try:
        root.patch(policy, annotation, deadline=deadline)
        _open(root, uid, window, deadline)
        _wait(root, uid, window, deadline)
    except BaseException:
        try:
            _finish(root, uid, window)
        except SpokeUpgradeError:
            logger.exception("Spoke approval window cleanup failed")
        raise
    else:
        if not _finish(root, uid, window):
            raise SpokeUpgradeError("The Policy approval window changed during cleanup")
