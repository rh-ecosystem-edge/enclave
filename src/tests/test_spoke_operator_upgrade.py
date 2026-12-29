"""Exercise the spoke upgrade CLI with a fake hub API and ACM view results."""

import copy
import json
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any

import pytest
from click.testing import CliRunner, Result
from pytest_mock import MockerFixture

from enclave.cli import cli

TARGET = "example-operator.v2.0.0"
ANNOTATION = "enclave.redhat.com/spoke-operator-approval-window"
OPTIONS = [
    "reconcile",
    "spoke-operator-upgrade",
    "--policy-namespace",
    "policies",
    "--policy-name",
    "owner",
    "--subscription-namespace",
    "operators",
    "--subscription-name",
    "example",
    "--target-csv",
    TARGET,
    "--timeout",
    "10",
]


def subscription(name: str, approval: str) -> dict[str, Any]:
    """Build a literal ConfigurationPolicy object template."""
    return {
        "complianceType": "musthave",
        "objectDefinition": {
            "apiVersion": "operators.coreos.com/v1alpha1",
            "kind": "Subscription",
            "metadata": {"name": name, "namespace": "operators"},
            "spec": {"installPlanApproval": approval, "channel": "stable"},
        },
    }


class Hub:
    """Simulate hub policy patches and ACM's observations from two clusters."""

    def __init__(self) -> None:
        """Initialize a policy with an unrelated Subscription and placement."""
        self.policy: dict[str, Any] = {
            "metadata": {
                "uid": "owner-uid",
                "resourceVersion": "1",
                "annotations": {"unrelated": "preserve"},
            },
            "spec": {
                "remediationAction": "enforce",
                "policy-templates": [
                    {
                        "objectDefinition": {
                            "apiVersion": "policy.open-cluster-management.io/v1",
                            "kind": "ConfigurationPolicy",
                            "spec": {
                                "object-templates": [
                                    subscription("unrelated", "Automatic"),
                                    subscription("example", "Manual"),
                                ]
                            },
                        },
                    }
                ],
            },
            "status": {
                "placement": [{"placementRule": "existing-rule"}],
                "status": [
                    {"clustername": "east", "clusternamespace": "east"},
                    {"clustername": "west", "clusternamespace": "west"},
                ],
            },
        }
        self.views: dict[tuple[str, str], dict[str, Any]] = {}
        self.patches: list[str] = []
        self.observed: set[tuple[str, str]] = set()
        self.stalled: set[str] = set()
        self.installing: set[str] = set()
        self.fail_view = False
        self.conflict = False
        self.lose_open_response = False
        self.change_placement = False
        self.clock = 100.0

    def sleep(self, seconds: float) -> None:
        """Advance both mocked clocks."""
        self.clock += seconds

    def run(self, argv: list[str], *, timeout: float) -> CompletedProcess[str]:
        """Serve only expected hub operations."""
        assert timeout > 0
        verb, *args = argv[2:]
        if verb == "create":
            if self.fail_view:
                return CompletedProcess(argv, 1, "", "Forbidden")
            view = json.loads(Path(args[1]).read_text(encoding="utf-8"))
            metadata = view["metadata"]
            self.views[metadata["namespace"], metadata["name"]] = view
            return CompletedProcess(argv, 0, "", "")

        resource, name = args[:2]
        namespace = args[args.index("-n") + 1]
        if resource == "policies.policy.open-cluster-management.io":
            assert (namespace, name) == ("policies", "owner")
            if verb == "patch":
                return self.patch(argv)
            assert verb == "get"
            return CompletedProcess(argv, 0, json.dumps(self.policy), "")

        assert resource == "managedclusterviews.view.open-cluster-management.io"
        if verb == "delete":
            for view_name in args[1 : args.index("-n")]:
                self.views.pop((namespace, view_name), None)
            return CompletedProcess(argv, 0, "", "")
        assert verb == "get"
        view = copy.deepcopy(self.views.get((namespace, name)))
        return CompletedProcess(
            argv, 0, json.dumps(self.view_result(namespace, view)) if view else "", ""
        )

    def view_result(self, namespace: str, view: dict[str, Any]) -> dict[str, Any]:
        """Populate the view from the selected spoke's current OLM state."""
        scope = view["spec"]["scope"]
        kind = scope["kind"]
        if self.change_placement:
            self.policy["status"]["status"].append({
                "clustername": "new-spoke",
                "clusternamespace": "new-spoke",
            })
            self.change_placement = False
        self.observed.add((namespace, kind))
        status: dict[str, Any] = {
            "phase": "Installing" if namespace in self.installing else "Succeeded"
        }
        if kind == "Subscription":
            status = {"installedCSV": TARGET}
            if namespace in self.stalled:
                status = {
                    "installedCSV": "example-operator.v1.0.0",
                    "installPlanRef": {"name": "install-example"},
                    "conditions": [
                        {
                            "type": "InstallPlanPending",
                            "status": "True",
                            "reason": "RequiresApproval",
                        }
                    ],
                }
        view["status"] = {
            "conditions": [{"type": "Processing", "status": "True"}],
            "result": {
                "apiVersion": "operators.coreos.com/v1alpha1",
                "kind": kind,
                "metadata": {"namespace": scope["namespace"], "name": scope["name"]},
                "status": status,
            },
        }
        return view

    def patch(self, argv: list[str]) -> CompletedProcess[str]:
        """Apply the conditional JSON patch and optionally simulate a concurrent edit."""
        operations = json.loads(argv[argv.index("-p") + 1])
        metadata = self.policy["metadata"]
        assert operations[0] == {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": metadata["resourceVersion"],
        }
        if self.conflict and self.patches == ["Automatic"]:
            self.conflict = False
            metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
            metadata["annotations"]["concurrent"] = "keep"
            return CompletedProcess(argv, 1, "", "test failed")
        for operation in operations:
            *parents, key = operation["path"].split("/")[1:]
            node: Any = self.policy
            for parent in parents:
                node = node[int(parent)] if isinstance(node, list) else node[parent]
            key = key.replace("~1", "/")
            match operation["op"]:
                case "test":
                    assert node[key] == operation["value"]
                case "add" | "replace":
                    node[key] = operation["value"]
                    if key == "installPlanApproval":
                        self.patches.append(node[key])
                case "remove":
                    del node[key]
                case _:
                    pytest.fail(f"Unexpected patch operation {operation}")
        metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
        if self.lose_open_response and self.patches == ["Automatic"]:
            return CompletedProcess(argv, 1, "", "lost patch response")
        return CompletedProcess(argv, 0, "", "")

    def invoke(self, mocker: MockerFixture) -> Result:
        """Run the public CLI with only the hub API and clocks replaced."""
        module = "enclave.reconcile.spoke_operator_upgrade"
        mocker.patch(f"{module}.run_oc_command", side_effect=self.run)
        mocker.patch(f"{module}.time", side_effect=lambda: self.clock)
        mocker.patch(f"{module}.monotonic", side_effect=lambda: self.clock)
        mocker.patch(f"{module}.sleep", side_effect=self.sleep)
        return CliRunner().invoke(cli, OPTIONS, env={"KUBECONFIG": "/fake/hub"})


def test_waits_for_both_clusters_and_preserves_other_policy_fields(
    mocker: MockerFixture,
) -> None:
    """Wait on both resource kinds on every selected cluster and restore Manual."""
    hub = Hub()
    before = copy.deepcopy(hub.policy)
    result = hub.invoke(mocker)
    assert result.exit_code == 0, result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.observed == {
        (cluster, kind)
        for cluster in ("east", "west")
        for kind in ("Subscription", "ClusterServiceVersion")
    }
    assert hub.views == {}
    hub.policy["metadata"]["resourceVersion"] = "1"
    assert hub.policy == before


def test_timeout_reports_existing_manual_plan_and_restores(
    mocker: MockerFixture,
) -> None:
    """An old installed CSV and a pending plan on one spoke prevent success."""
    hub = Hub()
    hub.stalled.add("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert all(
        item in result.output
        for item in ("west", "RequiresApproval", "install-example")
    )
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.views == {}


def test_view_failure_restores_manual(mocker: MockerFixture) -> None:
    """Restore the owning policy when the view API rejects a request."""
    hub = Hub()
    hub.fail_view = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "Forbidden" in result.output
    assert hub.patches == ["Automatic", "Manual"]


def test_lost_open_response_still_restores_manual(mocker: MockerFixture) -> None:
    """An update may reach the hub even when its response is lost."""
    hub = Hub()
    hub.lose_open_response = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "lost patch response" in result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert not hub.observed


def test_csv_must_succeed_even_if_subscription_reports_it(
    mocker: MockerFixture,
) -> None:
    """The Subscription's installed CSV alone does not establish readiness."""
    hub = Hub()
    hub.installing.add("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert (
        "west: installedCSV=example-operator.v2.0.0, target CSV phase=Installing"
        in result.output
    )
    assert hub.patches == ["Automatic", "Manual"]


def test_placement_change_restores_without_editing_placement(
    mocker: MockerFixture,
) -> None:
    """A late target must not be silently skipped or have its placement changed."""
    hub = Hub()
    hub.change_placement = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "placement changed" in result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.policy["status"]["status"][-1]["clustername"] == "new-spoke"
    assert hub.views == {}


def test_restore_retries_without_losing_a_concurrent_edit(
    mocker: MockerFixture,
) -> None:
    """A failed resourceVersion test forces restoration to re-read the policy."""
    hub = Hub()
    hub.conflict = True
    assert hub.invoke(mocker).exit_code == 0
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.policy["metadata"]["annotations"]["concurrent"] == "keep"


@pytest.mark.parametrize("expires", [99, 105])
def test_interrupted_window_restores_without_reopening(
    mocker: MockerFixture,
    expires: int,
) -> None:
    """An expired window is recovered without granting another approval window."""
    hub = Hub()
    inner = hub.policy["spec"]["policy-templates"][0]["objectDefinition"]["spec"]
    inner["object-templates"][1] = subscription("example", "Automatic")
    hub.policy["metadata"]["annotations"][ANNOTATION] = json.dumps({
        "token": "a" * 32,
        "namespace": "operators",
        "name": "example",
        "csv": TARGET,
        "expires": expires,
        "clusters": ["east", "west"],
    })
    result = hub.invoke(mocker)
    if expires < hub.clock:
        assert result.exit_code == 1
        assert "expired" in result.output
    else:
        assert result.exit_code == 0, result.output
    assert hub.patches == ["Manual"]
    assert ANNOTATION not in hub.policy["metadata"]["annotations"]


@pytest.mark.parametrize(
    "reason", ["automatic", "replica", "duplicate", "unplaced", "inform", "hub"]
)
def test_ineligible_policies_are_unchanged(mocker: MockerFixture, reason: str) -> None:
    """Refuse an unrelated approval setting, replica, ambiguous or unplaced policy."""
    hub = Hub()
    inner = hub.policy["spec"]["policy-templates"][0]["objectDefinition"]["spec"]
    if reason == "automatic":
        inner["object-templates"][1] = subscription("example", "Automatic")
    elif reason == "replica":
        hub.policy["metadata"]["labels"] = {
            "policy.open-cluster-management.io/root-policy": "root"
        }
    elif reason == "duplicate":
        inner["object-templates"].append(subscription("example", "Manual"))
    elif reason == "unplaced":
        hub.policy["status"]["status"] = []
    elif reason == "inform":
        hub.policy["spec"]["remediationAction"] = "inform"
    elif reason == "hub":
        hub.policy["status"]["status"].append({
            "clustername": "local-cluster",
            "clusternamespace": "local-cluster",
        })
    before = copy.deepcopy(hub.policy)
    assert hub.invoke(mocker).exit_code == 1
    assert hub.patches == []
    assert hub.observed == set()
    assert hub.policy == before
