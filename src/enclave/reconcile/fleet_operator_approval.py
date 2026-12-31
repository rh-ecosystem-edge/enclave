"""Temporarily change addon Subscription approvals in the hub's ACM root Policies.

Upgrade records the exact Subscriptions it switches to Automatic in the root
Policy annotation. Sync restores those entries to Manual. A resourceVersion
test guards each patch that updates the approval fields and their record.
"""

import json
import logging
import re
from collections.abc import Iterator
from typing import Any, NamedTuple, TypeGuard

from enclave.reconcile.operator_config import validate_operator_entries
from enclave.utils import run_oc_command

logger = logging.getLogger(__name__)

POLICY_API = "policy.open-cluster-management.io/v1"
POLICY_RESOURCE = "policies.policy.open-cluster-management.io"
POLICY_NAMESPACE = "openshift-acm-policies"
REPLICA_LABEL = "policy.open-cluster-management.io/root-policy"
ANNOTATION = "enclave.redhat.com/restore-spoke-install-plan-approval"
ANNOTATION_PATH = "/metadata/annotations/" + ANNOTATION.replace("/", "~1")
OLM_API = "operators.coreos.com/v1alpha1"
SUBSCRIPTION_ID = re.compile(r"[a-z0-9][-a-z0-9]*/[a-z0-9][-a-z0-9.]*")

type Document = dict[str, Any]


class FleetOperatorApprovalError(RuntimeError):
    """A fleet approval change could not be applied or restored safely."""


class FleetOperatorTarget(NamedTuple):
    """One addon's intended Subscriptions in an ACM root Policy."""

    plugin: str
    policy: str
    subscriptions: set[str]
    explicit: bool = False


def _valid_identities(value: object) -> TypeGuard[list[str]]:
    """Check for a nonempty list of literal namespace/name Subscription identities."""
    return (
        isinstance(value, list)
        and bool(value)
        and all(
            isinstance(entry, str) and SUBSCRIPTION_ID.fullmatch(entry)
            for entry in value
        )
    )


def fleet_operator_target(
    plugin: str, descriptor: dict[str, object]
) -> FleetOperatorTarget | None:
    """Resolve the generated Policy or exact references for an opted-in addon."""
    if descriptor.get("type") != "addon" or "fleetOperatorUpgrade" not in descriptor:
        return None

    setting = descriptor["fleetOperatorUpgrade"]
    source = f"Plugin {plugin!r} fleetOperatorUpgrade"
    if (
        not isinstance(setting, dict)
        or not isinstance(mode := setting.get("installPlanApproval"), str)
        or mode not in {"manual", "automatic"}
    ):
        raise FleetOperatorApprovalError(
            f"{source} requires installPlanApproval set to 'manual' or 'automatic'"
        )
    if setting.keys() - {"installPlanApproval", "policy", "subscriptions"}:
        raise FleetOperatorApprovalError(f"{source} contains unsupported fields")
    if mode == "manual":
        return None

    if "policy" in setting or "subscriptions" in setting:
        name = setting.get("policy")
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][-a-z0-9.]*", name):
            raise FleetOperatorApprovalError(f"{source} requires a valid Policy name")
        targets = setting.get("subscriptions")
        if not _valid_identities(targets) or len(targets) != len(set(targets)):
            raise FleetOperatorApprovalError(
                f"{source} requires unique namespace/name Subscription identities"
            )
        return FleetOperatorTarget(plugin, name, set(targets), explicit=True)

    if not descriptor.get("clusterSelector"):
        raise FleetOperatorApprovalError(
            f"{source} requires clusterSelector or explicit Policy references"
        )
    if descriptor.get("installOperatorsFleet") is False:
        return None
    entries = validate_operator_entries(descriptor.get("operators"), source)
    return FleetOperatorTarget(
        plugin,
        f"{plugin}-operators",
        {f"{entry.namespace}/{entry.name}" for entry in entries},
    )


def _oc(*args: str) -> str:
    """Run a bounded request using the hub's kubeconfig."""
    request = " ".join(args[:3])
    try:
        result = run_oc_command(["oc", "--request-timeout=10s", *args])
    except (OSError, TimeoutError) as exc:
        raise FleetOperatorApprovalError(f"oc {request} failed: {exc}") from exc
    if result.returncode:
        raise FleetOperatorApprovalError(
            f"oc {request} failed: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _has_acm_policies() -> bool:
    """Detect an absent Policy API without ignoring other hub errors."""
    return bool(_oc("get", "crd", POLICY_RESOURCE, "--ignore-not-found", "-o", "name"))


def _recorded_identities(annotation: str, location: str) -> set[str]:
    """Decode the exact Subscription identities from a recovery annotation."""
    try:
        entries = json.loads(annotation)
    except (ValueError, TypeError) as exc:
        raise FleetOperatorApprovalError(f"Invalid {ANNOTATION} on {location}") from exc
    if not _valid_identities(entries):
        raise FleetOperatorApprovalError(f"Invalid {ANNOTATION} on {location}")
    return set(entries)


def _subscriptions(policy: Document) -> Iterator[tuple[str, str, object]]:
    """Yield literal embedded OLM Subscription identities, paths, and approvals."""
    for i, template in enumerate(policy["spec"].get("policy-templates") or []):
        config = template.get("objectDefinition") or {}
        if (config.get("apiVersion"), config.get("kind")) != (
            POLICY_API,
            "ConfigurationPolicy",
        ):
            continue
        templates = (config.get("spec") or {}).get("object-templates") or []
        for j, item in enumerate(templates):
            sub = item.get("objectDefinition") or {}
            if (sub.get("apiVersion"), sub.get("kind")) != (OLM_API, "Subscription"):
                continue
            metadata = sub.get("metadata") or {}
            identity = f"{metadata.get('namespace', '')}/{metadata.get('name', '')}"
            path = (
                f"/spec/policy-templates/{i}/objectDefinition/spec/object-templates/{j}"
                "/objectDefinition/spec/installPlanApproval"
            )
            yield identity, path, (sub.get("spec") or {}).get("installPlanApproval")


def _matching_subscriptions(
    policy: Document, wanted: set[str], *, require_all: bool
) -> dict[str, tuple[str, object]]:
    """Find unambiguous Subscription references before modifying the Policy."""
    metadata = policy["metadata"]
    location = f"Policy {metadata['namespace']}/{metadata['name']}"
    found: dict[str, tuple[str, object]] = {}
    for identity, path, approval in _subscriptions(policy):
        if identity not in wanted:
            continue
        if identity in found:
            raise FleetOperatorApprovalError(
                f"Duplicate Subscription {identity} in {location}"
            )
        found[identity] = path, approval
    if require_all and (missing := wanted - found.keys()):
        raise FleetOperatorApprovalError(
            f"Subscriptions missing from {location}: {', '.join(sorted(missing))}"
        )
    return found


def _patch_policy(policy: Document, changes: list[Document]) -> None:
    """Protect the Policy revision that supplied the annotation and field paths."""
    metadata = policy["metadata"]
    revision = {
        "op": "test",
        "path": "/metadata/resourceVersion",
        "value": metadata["resourceVersion"],
    }
    _oc(
        "patch",
        POLICY_RESOURCE,
        metadata["name"],
        "-n",
        metadata["namespace"],
        "--type=json",
        "-p",
        json.dumps([revision, *changes]),
        "-o",
        "name",
    )


def _restore_policy(policy: Document, annotation: str) -> None:
    """Restore all recorded entries and remove the record in one conditional edit."""
    metadata = policy["metadata"]
    location = f"Policy {metadata['namespace']}/{metadata['name']}"
    recorded = _recorded_identities(annotation, location)
    entries = _matching_subscriptions(policy, recorded, require_all=True)
    changes: list[Document] = []
    for identity, (path, approval) in entries.items():
        if approval == "Automatic":
            changes.append({"op": "replace", "path": path, "value": "Manual"})
        elif approval != "Manual":
            raise FleetOperatorApprovalError(
                f"Recorded Subscription {identity} has no valid explicit approval in {location}"
            )
    changes.append({"op": "remove", "path": ANNOTATION_PATH})
    _patch_policy(policy, changes)
    logger.info("Restored Manual fleet operator approval in %s", location)


def _load_root_policy(target: FleetOperatorTarget) -> Document | None:
    """Read the named root Policy and distinguish missing explicit references."""
    location = f"Policy {POLICY_NAMESPACE}/{target.policy} for plugin {target.plugin!r}"
    output = _oc(
        "get",
        POLICY_RESOURCE,
        target.policy,
        "-n",
        POLICY_NAMESPACE,
        "--ignore-not-found",
        "-o",
        "json",
    )
    if not output:
        if target.explicit:
            raise FleetOperatorApprovalError(f"Missing explicitly selected {location}")
        return None
    try:
        policy = json.loads(output)
    except ValueError as exc:
        raise FleetOperatorApprovalError(f"Invalid JSON for {location}") from exc
    if not isinstance(policy, dict) or not isinstance(policy.get("metadata"), dict):
        raise FleetOperatorApprovalError(f"Expected a root ACM {location}")
    metadata = policy["metadata"]
    if (metadata.get("namespace"), metadata.get("name")) != (
        POLICY_NAMESPACE,
        target.policy,
    ):
        raise FleetOperatorApprovalError(
            f"Returned Policy identity does not match {location}"
        )
    if REPLICA_LABEL in (metadata.get("labels") or {}):
        raise FleetOperatorApprovalError(
            f"Expected a root ACM {location}, got a replica"
        )
    return policy


def _automatic_changes(policy: Document, target: FleetOperatorTarget) -> list[Document]:
    """Record only the opted-in entries whose explicit Manual approval changes."""
    if policy["spec"].get("disabled") is True:
        return []
    entries = _matching_subscriptions(
        policy, target.subscriptions, require_all=target.explicit
    )
    if target.explicit:
        for identity, (_, approval) in entries.items():
            if approval is not None and (
                not isinstance(approval, str) or approval not in {"Manual", "Automatic"}
            ):
                raise FleetOperatorApprovalError(
                    f"Invalid installPlanApproval for Subscription {identity} in Policy "
                    f"{POLICY_NAMESPACE}/{target.policy}"
                )
    manual = {
        identity: path
        for identity, (path, approval) in entries.items()
        if approval == "Manual"
    }
    if not manual:
        return []
    annotations = policy["metadata"].get("annotations")
    recorded = (
        _recorded_identities(
            annotations[ANNOTATION], f"Policy {POLICY_NAMESPACE}/{target.policy}"
        )
        if annotations and ANNOTATION in annotations
        else set()
    )
    marker = json.dumps(sorted(recorded | manual.keys()))
    changes: list[Document] = [
        {"op": "replace", "path": path, "value": "Automatic"}
        for path in manual.values()
    ]
    changes.append({
        "op": "add",
        "path": "/metadata/annotations" if annotations is None else ANNOTATION_PATH,
        "value": {ANNOTATION: marker} if annotations is None else marker,
    })
    return changes


def enable_automatic_approvals(
    targets: list[FleetOperatorTarget], *, dry_run: bool
) -> None:
    """Validate the selected root Policies, then enable their Manual entries."""
    if not targets or not _has_acm_policies():
        return
    owners: dict[str, FleetOperatorTarget] = {}
    for target in targets:
        owner = owners.setdefault(target.policy, target)
        if owner != target:
            raise FleetOperatorApprovalError(
                f"Policy {POLICY_NAMESPACE}/{target.policy} is selected by both {owner.plugin!r} and {target.plugin!r}"
            )
    pending = []
    for target in owners.values():
        policy = _load_root_policy(target)
        if policy is not None and (changes := _automatic_changes(policy, target)):
            pending.append((policy, changes))

    for policy, changes in pending:
        name = policy["metadata"]["name"]
        if dry_run:
            logger.info(
                "[DRY-RUN] Would enable Automatic fleet operator approval in %s/%s",
                POLICY_NAMESPACE,
                name,
            )
        else:
            _patch_policy(policy, changes)
            logger.info(
                "[UPDATE] Enabled Automatic fleet operator approval in %s/%s",
                POLICY_NAMESPACE,
                name,
            )


def restore_manual_approval() -> None:
    """Restore recorded approvals across the hub before sync can mirror."""
    if not _has_acm_policies():
        return
    output = _oc("get", POLICY_RESOURCE, "-A", "-l", f"!{REPLICA_LABEL}", "-o", "json")
    try:
        policies = json.loads(output)
    except ValueError as exc:
        raise FleetOperatorApprovalError("Invalid JSON in ACM Policy list") from exc
    if not isinstance(policies, dict) or not isinstance(policies.get("items"), list):
        raise FleetOperatorApprovalError("Expected an ACM Policy list")
    for policy in policies["items"]:
        metadata = policy["metadata"]
        if REPLICA_LABEL in (metadata.get("labels") or {}):
            continue
        annotations = metadata.get("annotations") or {}
        if ANNOTATION in annotations:
            _restore_policy(policy, annotations[ANNOTATION])
