"""Restore recorded fleet Subscription approvals in the hub's ACM root Policies."""

import json
import logging
import re
from collections.abc import Iterator
from typing import Any

from enclave.utils import run_oc_command

logger = logging.getLogger(__name__)

POLICY_API = "policy.open-cluster-management.io/v1"
POLICY_RESOURCE = "policies.policy.open-cluster-management.io"
REPLICA_LABEL = "policy.open-cluster-management.io/root-policy"
ANNOTATION = "enclave.redhat.com/restore-spoke-install-plan-approval"
ANNOTATION_PATH = "/metadata/annotations/" + ANNOTATION.replace("/", "~1")
OLM_API = "operators.coreos.com/v1alpha1"
SUBSCRIPTION_ID = re.compile(r"[a-z0-9][-a-z0-9]*/[a-z0-9][-a-z0-9.]*")

type Document = dict[str, Any]


class FleetOperatorApprovalError(RuntimeError):
    """A recorded fleet approval could not be restored safely."""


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


def _recorded_identities(annotation: str, location: str) -> set[str]:
    """Decode the exact Subscription identities from a recovery annotation."""
    try:
        entries = json.loads(annotation)
    except (ValueError, TypeError) as exc:
        raise FleetOperatorApprovalError(f"Invalid {ANNOTATION} on {location}") from exc
    if (
        not isinstance(entries, list)
        or not entries
        or not all(
            isinstance(entry, str) and SUBSCRIPTION_ID.fullmatch(entry)
            for entry in entries
        )
    ):
        raise FleetOperatorApprovalError(f"Invalid {ANNOTATION} on {location}")
    return set(entries)


def _subscriptions(policy: Document) -> Iterator[tuple[str, str, str | None]]:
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


def _restore_policy(policy: Document, annotation: str) -> None:
    """Restore all recorded entries and remove the record in one conditional edit."""
    metadata = policy["metadata"]
    namespace, name = metadata["namespace"], metadata["name"]
    location = f"Policy {namespace}/{name}"
    recorded = _recorded_identities(annotation, location)
    changes: list[Document] = [
        {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": metadata["resourceVersion"],
        }
    ]
    seen: set[str] = set()
    for identity, path, approval in _subscriptions(policy):
        if identity not in recorded:
            continue
        if identity in seen:
            raise FleetOperatorApprovalError(
                f"Duplicate Subscription {identity} in {location}"
            )
        seen.add(identity)
        if approval == "Automatic":
            changes.append({"op": "replace", "path": path, "value": "Manual"})
        elif approval != "Manual":
            raise FleetOperatorApprovalError(
                f"Recorded Subscription {identity} has no valid explicit approval in {location}"
            )
    if missing := recorded - seen:
        raise FleetOperatorApprovalError(
            f"Recorded Subscriptions missing from {location}: {', '.join(sorted(missing))}"
        )
    changes.append({"op": "remove", "path": ANNOTATION_PATH})
    _oc(
        "patch",
        POLICY_RESOURCE,
        name,
        "-n",
        namespace,
        "--type=json",
        "-p",
        json.dumps(changes),
        "-o",
        "name",
    )
    logger.info("Restored Manual fleet operator approval in %s", location)


def restore_manual_approval() -> None:
    """Restore recorded approvals across the hub before sync can mirror."""
    if not _oc("get", "crd", POLICY_RESOURCE, "--ignore-not-found", "-o", "name"):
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
