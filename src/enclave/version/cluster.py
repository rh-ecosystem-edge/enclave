"""Read the OpenShift version the management cluster has completed.

The version is the newest entry in the ClusterVersion ``status.history`` list
whose state is ``Completed``. The list is ordered newest first.
``status.desired`` is not used: during an in-flight upgrade it already names
the target release, which the cluster has not reached yet.

Reading is best effort. A missing kubeconfig, a missing ``oc`` binary, an
unreachable API or an unexpected response is logged as a warning and yields
None, so callers can record the rest of their data anyway.
"""

import json
import logging

from enclave.utils import (
    KubeconfigNotFoundError,
    run_oc_command,
    setup_kubeconfig,
)

logger = logging.getLogger(__name__)

OC_REQUEST_TIMEOUT = "15s"


def completed_cluster_version() -> str | None:
    """Return the newest completed OpenShift version of the cluster, or None."""
    try:
        setup_kubeconfig()
    except KubeconfigNotFoundError:
        logger.warning("Cannot read the cluster version: no kubeconfig available")
        return None

    try:
        result = run_oc_command([
            "oc",
            "get",
            "clusterversion.config.openshift.io",
            "version",
            "-o",
            "json",
            f"--request-timeout={OC_REQUEST_TIMEOUT}",
        ])
    except (OSError, TimeoutError) as exc:
        logger.warning("Cannot read the cluster version: %s", exc)
        return None

    if result.returncode != 0:
        logger.warning(
            "Cannot read the cluster version: oc exited %d: %s",
            result.returncode,
            (result.stderr or "").strip(),
        )
        return None

    try:
        cluster_version = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        logger.warning("Cannot read the cluster version: invalid JSON: %s", exc)
        return None

    version = newest_completed_version(cluster_version)
    if version is None:
        logger.warning("ClusterVersion reports no completed version")
    return version


def newest_completed_version(cluster_version: object) -> str | None:
    """Return the newest ``Completed`` version in a ClusterVersion resource."""
    if not isinstance(cluster_version, dict):
        return None
    status = cluster_version.get("status")
    history = status.get("history") if isinstance(status, dict) else None
    if not isinstance(history, list):
        return None
    for entry in history:
        if not isinstance(entry, dict) or entry.get("state") != "Completed":
            continue
        version = entry.get("version")
        if isinstance(version, str) and version:
            return version
    return None
