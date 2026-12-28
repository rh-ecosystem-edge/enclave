"""Read the OpenShift version the management cluster has completed.

The version is the newest entry in the ClusterVersion ``status.history`` list
whose state is ``Completed``. The list is ordered newest first.
``status.desired`` is not used: during an in-flight upgrade it already names
the target release, which the cluster has not reached yet.

:func:`read_completed_version` returns the version and raises
:class:`~enclave.version.errors.ClusterVersionError` when it cannot read it:
a missing kubeconfig, a missing ``oc`` binary, an unreachable API or an
unexpected response. :func:`completed_cluster_version` is the best-effort variant: it
logs those failures as warnings and returns None, so callers can record the
rest of their data anyway.
"""

import json
import logging

from enclave.utils import (
    KubeconfigNotFoundError,
    run_oc_command,
    setup_kubeconfig,
)
from enclave.version.errors import ClusterVersionError

logger = logging.getLogger(__name__)

OC_REQUEST_TIMEOUT = "15s"


def _read_cluster_version() -> object:
    """Return the ClusterVersion resource of the cluster as parsed JSON.

    Raises ClusterVersionError when it cannot be read.
    """
    try:
        setup_kubeconfig()
    except KubeconfigNotFoundError as exc:
        raise ClusterVersionError("no kubeconfig available") from exc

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
        raise ClusterVersionError(str(exc)) from exc

    if result.returncode != 0:
        raise ClusterVersionError(
            f"oc exited {result.returncode}: {(result.stderr or '').strip()}"
        )

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ClusterVersionError(f"invalid JSON: {exc}") from exc


def read_completed_version() -> str:
    """Return the newest completed OpenShift version of the cluster.

    Raises ClusterVersionError when the ClusterVersion cannot be read or
    reports no completed version.
    """
    version = newest_completed_version(_read_cluster_version())
    if version is None:
        raise ClusterVersionError("ClusterVersion reports no completed version")
    return version


def completed_cluster_version() -> str | None:
    """Return the newest completed OpenShift version of the cluster, or None."""
    try:
        return read_completed_version()
    except ClusterVersionError as exc:
        logger.warning("Cannot read the cluster version: %s", exc)
        return None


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
