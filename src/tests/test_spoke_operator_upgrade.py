"""Exercise the spoke upgrade CLI with a fake hub API and ACM view results."""

import copy
import json
import signal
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
        self.manual: set[str] = set()
        self.superseded: set[str] = set()
        self.failed_views: set[str] = set()
        self.changed_view_scope = False
        self.fail_view = False
        self.fail_delete = False
        self.conflict = False
        self.lose_open_response = False
        self.lose_reservation = False
        self.terminate = False
        self.change_placement = False
        self.decisions = ["east", "west"]
        self.local_clusters: list[str] = []
        self.placement_rule = False
        self.policy_set = False
        self.clock = 100.0

    def sleep(self, seconds: float) -> None:
        """Advance both mocked clocks."""
        self.clock += seconds

    def run(self, argv: list[str], *, timeout: float) -> CompletedProcess[str]:
        """Serve only expected hub operations."""
        assert timeout > 0
        verb, *args = argv[2:]
        if verb == "create":
            return self.create_view(argv, args[1])

        if verb == "get" and args[0] in {
            "placementbindings.policy.open-cluster-management.io",
            "policysets.policy.open-cluster-management.io",
            "placements.cluster.open-cluster-management.io",
            "placementdecisions.cluster.open-cluster-management.io",
            "placementrules.apps.open-cluster-management.io",
            "managedclusters.cluster.open-cluster-management.io",
        }:
            return CompletedProcess(argv, 0, json.dumps(self.placement(args)), "")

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
            return self.delete_views(argv, namespace, args[1 : args.index("-n")])
        assert verb == "get"
        view = copy.deepcopy(self.views.get((namespace, name)))
        return CompletedProcess(
            argv, 0, json.dumps(self.view_result(namespace, view)) if view else "", ""
        )

    def create_view(self, argv: list[str], filename: str) -> CompletedProcess[str]:
        """Store a view from the CLI's manifest."""
        if self.fail_view:
            return CompletedProcess(argv, 1, "", "Forbidden")
        view = json.loads(Path(filename).read_text(encoding="utf-8"))
        assert view["apiVersion"] == "view.open-cluster-management.io/v1beta1"
        metadata = view["metadata"]
        self.views[metadata["namespace"], metadata["name"]] = view
        return CompletedProcess(argv, 0, "", "")

    def delete_views(
        self, argv: list[str], namespace: str, names: list[str]
    ) -> CompletedProcess[str]:
        """Delete only the named views in one spoke namespace."""
        if self.fail_delete:
            return CompletedProcess(argv, 1, "", "Forbidden to delete views")
        for name in names:
            self.views.pop((namespace, name), None)
        return CompletedProcess(argv, 0, "", "")

    def placement(self, args: list[str]) -> dict[str, Any]:
        """Return binding decisions independently of the root Policy cache."""
        match args[0].split(".")[0]:
            case "placementbindings":
                return {
                    "items": [
                        {
                            "subjects": [
                                {
                                    "apiGroup": "policy.open-cluster-management.io",
                                    "kind": "PolicySet"
                                    if self.policy_set
                                    else "Policy",
                                    "name": "example-set"
                                    if self.policy_set
                                    else "owner",
                                }
                            ],
                            "placementRef": {
                                "apiGroup": (
                                    "apps.open-cluster-management.io"
                                    if self.placement_rule
                                    else "cluster.open-cluster-management.io"
                                ),
                                "kind": "PlacementRule"
                                if self.placement_rule
                                else "Placement",
                                "name": "placement",
                            },
                        }
                    ]
                }
            case "policysets":
                return {"spec": {"policies": ["owner"]}}
            case "placements":
                return {"metadata": {"name": "placement"}}
            case "placementdecisions":
                assert args[args.index("-l") + 1] == (
                    "cluster.open-cluster-management.io/placement=placement"
                )
                return {
                    "items": [
                        {"status": {"decisions": [{"clusterName": cluster}]}}
                        for cluster in self.decisions
                    ]
                }
            case "placementrules":
                return {
                    "status": {
                        "decisions": [
                            {"clusterName": cluster} for cluster in self.decisions
                        ]
                    }
                }
            case "managedclusters":
                assert args[args.index("-l") + 1] == "local-cluster=true"
                return {
                    "items": [
                        {"metadata": {"name": cluster}}
                        for cluster in self.local_clusters
                    ]
                }
        pytest.fail(f"Unexpected placement request {args}")

    def view_result(self, namespace: str, view: dict[str, Any]) -> dict[str, Any]:
        """Populate the view from the selected spoke's current OLM state."""
        scope = view["spec"]["scope"]
        kind = scope["kind"]
        if self.change_placement and self.patches == ["Automatic"]:
            self.decisions.append("new-spoke")
            self.change_placement = False
        self.observed.add((namespace, kind))
        assert scope["apiGroup"] == "operators.coreos.com"
        assert scope["version"] == "v1alpha1"
        assert scope["updateIntervalSeconds"] == 10
        if self.terminate and self.patches == ["Automatic"]:
            signal.raise_signal(signal.SIGTERM)
        spec = {}
        status: dict[str, Any] = {
            "phase": "Installing" if namespace in self.installing else "Succeeded"
        }
        if kind == "Subscription":
            entries = self.policy["spec"]["policy-templates"][0]["objectDefinition"][
                "spec"
            ]["object-templates"]
            desired = next(
                item["objectDefinition"]["spec"]["installPlanApproval"]
                for item in entries
                if item["objectDefinition"]["metadata"]["name"] == "example"
            )
            spec["installPlanApproval"] = (
                "Manual" if namespace in self.manual else desired
            )
            status = {"installedCSV": TARGET, "currentCSV": TARGET}
            if namespace in self.superseded:
                status["currentCSV"] = "example-operator.v3.0.0"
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
        failed_view = namespace in self.failed_views and self.patches == ["Automatic"]
        view["status"] = {
            "conditions": [
                {
                    "type": "Processing",
                    "status": "False" if failed_view else "True",
                    "message": "view controller cannot read the resource",
                }
            ],
            "result": {
                "apiVersion": "operators.coreos.com/v1alpha1",
                "kind": kind,
                "metadata": {"namespace": scope["namespace"], "name": scope["name"]},
                "spec": spec,
                "status": status,
            },
        }
        if self.changed_view_scope and kind == "ClusterServiceVersion":
            scope["name"] = "different-operator.v1.0.0"
        return view

    def patch(self, argv: list[str]) -> CompletedProcess[str]:
        """Apply the conditional JSON patch and optionally simulate a concurrent edit."""
        operations = json.loads(argv[argv.index("-p") + 1])
        metadata = self.policy["metadata"]
        expected = {
            "op": "test",
            "path": "/metadata/resourceVersion",
            "value": metadata["resourceVersion"],
        }
        if operations[0] != expected:
            return CompletedProcess(argv, 1, "", "test failed")
        if self.lose_reservation:
            self.lose_reservation = False
            metadata["resourceVersion"] = "2"
            metadata["annotations"][ANNOTATION] = json.dumps({
                **json.loads(operations[1]["value"]),
                "token": "a" * 32,
            })
            return CompletedProcess(argv, 1, "", "test failed")
        if self.conflict and self.patches == ["Automatic"]:
            self.conflict = False
            metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
            metadata["annotations"]["concurrent"] = "keep"
            return CompletedProcess(argv, 1, "", "test failed")
        self.apply_operations(operations)
        metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
        if self.lose_open_response and self.patches == ["Automatic"]:
            return CompletedProcess(argv, 1, "", "lost patch response")
        return CompletedProcess(argv, 0, "", "")

    def apply_operations(self, operations: list[dict[str, Any]]) -> None:
        """Apply every JSON patch operation after the revision check."""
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
    assert hub.patches == []


def test_lost_open_response_still_restores_manual(mocker: MockerFixture) -> None:
    """An update may reach the hub even when its response is lost."""
    hub = Hub()
    hub.lose_open_response = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "lost patch response" in result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.observed == {("east", "Subscription"), ("west", "Subscription")}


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
    assert hub.decisions == ["east", "west", "new-spoke"]
    assert len(hub.policy["status"]["status"]) == 2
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
def test_expired_window_recovers_and_active_window_is_untouched(
    mocker: MockerFixture,
    expires: int,
) -> None:
    """Recover an expired window and refuse to join one that may still be active."""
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
    assert result.exit_code == 1
    if expires < hub.clock:
        assert "Cleaned up the interrupted approval window" in result.output
        assert hub.patches == ["Manual"]
        assert ANNOTATION not in hub.policy["metadata"]["annotations"]
    else:
        assert "already active" in result.output
        assert hub.patches == []
        assert ANNOTATION in hub.policy["metadata"]["annotations"]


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


@pytest.mark.parametrize("placement_rule", [False, True])
def test_policy_set_placement_covers_all_spokes(
    mocker: MockerFixture, placement_rule: bool
) -> None:
    """Resolve decisions for the owning PolicySet through either placement API."""
    hub = Hub()
    hub.placement_rule = placement_rule
    hub.policy_set = True
    assert hub.invoke(mocker).exit_code == 0
    assert hub.patches == ["Automatic", "Manual"]
    assert len(hub.observed) == 4


def test_stale_root_status_cannot_open_window(mocker: MockerFixture) -> None:
    """Detect decisions that have changed before ACM has updated the root status."""
    hub = Hub()
    hub.decisions.append("new-spoke")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "has not caught up" in result.output
    assert hub.patches == []
    assert hub.views == {}


def test_renamed_hub_cannot_open_window(mocker: MockerFixture) -> None:
    """Detect the hub by its ACM label regardless of its ManagedCluster name."""
    hub = Hub()
    hub.local_clusters.append("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "local cluster" in result.output
    assert hub.patches == []


def test_ready_csv_without_propagated_approval_is_pending(
    mocker: MockerFixture,
) -> None:
    """Do not report success when a spoke still has Manual approval."""
    hub = Hub()
    hub.manual.add("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "approval=Manual" in result.output
    assert hub.patches == ["Automatic", "Manual"]


def test_failed_view_does_not_reuse_its_cached_olm_result(
    mocker: MockerFixture,
) -> None:
    """A failed read can retain an old result with the requested CSV."""
    hub = Hub()
    hub.failed_views.add("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "view controller cannot read the resource" in result.output
    assert hub.patches == ["Automatic", "Manual"]


def test_racing_reservation_leaves_the_other_window_alone(
    mocker: MockerFixture,
) -> None:
    """When another invocation wins the compare-and-set, leave its ownership intact."""
    hub = Hub()
    hub.lose_reservation = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "test failed" in result.output
    assert hub.patches == []
    assert hub.views == {}
    assert json.loads(hub.policy["metadata"]["annotations"][ANNOTATION])["token"] == (
        "a" * 32
    )


def test_changed_view_scope_cannot_confirm_readiness(mocker: MockerFixture) -> None:
    """Reject a view serving an old result after its scope has changed."""
    hub = Hub()
    hub.changed_view_scope = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "Unexpected view scope" in result.output
    assert hub.patches == ["Automatic", "Manual"]


def test_superseded_csv_is_pending(mocker: MockerFixture) -> None:
    """Reject success when the installed target already has a newer selected successor."""
    hub = Hub()
    hub.superseded.add("west")
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "currentCSV=example-operator.v3.0.0" in result.output
    assert hub.patches == ["Automatic", "Manual"]


def test_sigterm_restores_manual(mocker: MockerFixture) -> None:
    """SIGTERM during an open window restores Manual and removes the views."""
    hub = Hub()
    hub.terminate = True
    assert hub.invoke(mocker).exit_code == 1
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.views == {}
    assert ANNOTATION not in hub.policy["metadata"]["annotations"]


def test_failed_view_cleanup_remains_recoverable(mocker: MockerFixture) -> None:
    """Retry cleanup without opening another window after Manual was restored."""
    hub = Hub()
    hub.fail_delete = True
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "Forbidden to delete views" in result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert ANNOTATION in hub.policy["metadata"]["annotations"]
    assert len(hub.views) == 4
    hub.fail_delete = False
    result = hub.invoke(mocker)
    assert result.exit_code == 1
    assert "Cleaned up the interrupted approval window" in result.output
    assert hub.patches == ["Automatic", "Manual"]
    assert hub.views == {}
    assert ANNOTATION not in hub.policy["metadata"]["annotations"]
