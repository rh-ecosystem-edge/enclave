"""Unit tests for enclave.reconcile.operator_versions."""

import json
from subprocess import CompletedProcess
from typing import Any
from unittest.mock import MagicMock

import pytest
from pytest_mock import MockerFixture

from enclave.reconcile.operator_versions import (
    RESTORE_APPROVAL_ANNOTATION,
    OperatorCommandError,
    OperatorInputError,
    OperatorNotUpgradeableError,
    OperatorOutputError,
    OperatorTimeoutError,
    _approve_upgrade_path,
    _check_upgradeable,
    _get_csvs,
    _update_subscription_channel,
    _wait_for_csvs,
    approve_install_plans,
    csv_version_map,
    reconcile,
    target_csv_names,
)
from tests.fixtures import Fixtures, OcResultFactory

fxt = Fixtures("operator_versions")


def _plan(
    name: str, phase: str, csv_names: list[str], *, approved: bool = False
) -> dict[str, Any]:
    """Build a minimal InstallPlan dict with the fields the approval code reads."""
    return {
        "metadata": {"name": name},
        "status": {"phase": phase},
        "spec": {"clusterServiceVersionNames": csv_names, "approved": approved},
    }


def _plan_without_status(name: str, csv_names: list[str]) -> dict[str, Any]:
    """Build an InstallPlan that OLM has created but not processed yet."""
    return {
        "metadata": {"name": name},
        "spec": {"clusterServiceVersionNames": csv_names, "approved": True},
    }


def _plans(*plans: dict[str, Any]) -> str:
    """Serialize InstallPlans as `oc get installplan -o json` output."""
    return json.dumps({"items": list(plans)})


def _csvs(*names: str) -> str:
    """Serialize ClusterServiceVersions as `oc get csv -o json` output."""
    return json.dumps({"items": [{"metadata": {"name": name}} for name in names]})


# ---------------------------------------------------------------------------
# approve_install_plans
# ---------------------------------------------------------------------------


def test_approve_get_targets_correct_namespace(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """The oc get installplan command is scoped to the requested namespace."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout='{"items": []}'),
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {})
    assert mock_run.call_count == 1
    get_args = mock_run.call_args.args[0]
    assert "get" in get_args
    assert "-n" in get_args
    assert "quay-enterprise" in get_args


def test_approve_skips_non_requiring_approval(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Plans in phases other than RequiresApproval are logged and skipped."""
    plan = _plan("ip-abc", "Complete", ["quay-operator.v3.15.3"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=json.dumps({"items": [plan]})),
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 1


@pytest.mark.parametrize("status", [None, {}])
def test_approve_skips_plan_without_status_phase(
    mocker: MockerFixture, oc_result: OcResultFactory, status: dict[str, Any] | None
) -> None:
    """Plans without a status phase are skipped; other plans are still approved."""
    unprocessed = _plan_without_status("ip-new", ["quay-operator.v3.15.3"])
    if status is not None:
        unprocessed["status"] = status
    pending = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.3"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=_plans(unprocessed, pending)),
            oc_result(stdout="patched"),
        ],
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 2
    assert mock_run.call_args_list[1].args[0][1:4] == [
        "patch",
        "installplan.operators.coreos.com",
        "ip-abc",
    ]


def test_approve_skips_unmanaged_csv(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Plans whose CSV operator name is not in the approved map are skipped."""
    plan = _plan("ip-abc", "RequiresApproval", ["some-other-operator.v1.0.0"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=json.dumps({"items": [plan]})),
    )
    dry_run = False
    approve_install_plans(dry_run, "ns", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 1


def test_approve_skips_newer_version(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Plans whose CSV version exceeds the desired version are not approved."""
    plan = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.4"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=json.dumps({"items": [plan]})),
    )
    dry_run = False
    approve_install_plans(dry_run, "ns", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 1


def test_approve_approves_matching_version(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A plan at exactly the desired version triggers an oc patch to approve it."""
    plan = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.3"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps({"items": [plan]})),
            oc_result(stdout="patched"),
        ],
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 2
    patch_call = mock_run.call_args_list[1]
    assert "patch" in patch_call.args[0]
    assert "ip-abc" in patch_call.args[0]


def test_approve_dry_run_skips_patch(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """In dry-run mode the oc patch is never issued, only the oc get."""
    plan = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.3"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=json.dumps({"items": [plan]})),
    )
    dry_run = True
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 1
    assert "get" in mock_run.call_args.args[0]
    assert "patch" not in mock_run.call_args.args[0]


def test_approve_older_version_is_approved(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A plan below the desired version is still approved (catch-up install)."""
    plan = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.2"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps({"items": [plan]})),
            oc_result(stdout="patched"),
        ],
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 2


def test_approve_get_failure_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A non-zero exit code from oc get installplan raises OperatorCommandError."""
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout="", returncode=1, stderr="connection refused"),
    )
    dry_run = False
    with pytest.raises(OperatorCommandError, match="oc get installplan") as exc_info:
        approve_install_plans(dry_run, "ns", {"quay-operator": "3.15.3"})
    assert isinstance(exc_info.value, RuntimeError)


def test_approve_get_timeout_raises(mocker: MockerFixture) -> None:
    """Preserve the command timeout and fail immediately on a one-shot query."""
    timeout = TimeoutError("oc timed out")
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command", side_effect=timeout
    )

    with pytest.raises(OperatorTimeoutError, match="oc timed out") as exc_info:
        approve_install_plans(
            dry_run=False,
            namespace="ns",
            approved_op_version_map={"quay-operator": "3.15.3"},
        )

    assert isinstance(exc_info.value, TimeoutError)
    assert exc_info.value.__cause__ is timeout
    mock_run.assert_called_once()


def test_approve_patch_failure_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A non-zero exit code from oc patch installplan raises OperatorCommandError."""
    plan = _plan("ip-abc", "RequiresApproval", ["quay-operator.v3.15.3"])
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps({"items": [plan]})),
            oc_result(stdout="", returncode=1, stderr="forbidden"),
        ],
    )
    dry_run = False
    with pytest.raises(OperatorCommandError, match="oc patch installplan"):
        approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})


# ---------------------------------------------------------------------------
# _approve_upgrade_path
# ---------------------------------------------------------------------------

_GITOPS_NS = "openshift-gitops-operator"
_GITOPS_MAP = {"openshift-gitops-operator": "1.22.3"}
_GITOPS_TARGET = {"openshift-gitops-operator.v1.22.3"}


@pytest.fixture
def no_held_csvs(mocker: MockerFixture) -> MagicMock:
    """Report no CSVs in the namespace, so none is held as not upgradeable."""
    return mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs", return_value=[]
    )


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_retries_retrieval_failures_and_timeouts(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Retry failed and timed-out InstallPlan queries until the target is approved."""
    target_plan = _plan(
        "ip-abc", "RequiresApproval", ["openshift-gitops-operator.v1.22.3"]
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            TimeoutError("oc timed out"),
            oc_result(stdout="", returncode=1, stderr="connection refused"),
            oc_result(stdout=_plans()),
            oc_result(stdout=_plans(target_plan)),
            oc_result(stdout="patched"),
        ],
    )
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mocker.patch("enclave.reconcile.operator_versions.time.monotonic", return_value=0.0)

    _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    assert mock_run.call_count == 5
    assert mock_run.call_args.args[0][:4] == [
        "oc",
        "patch",
        "installplan.operators.coreos.com",
        "ip-abc",
    ]
    assert mock_sleep.call_count == 3


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_approves_intermediate_hop_then_target(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Approve the intermediate plan OLM offers first, then the target plan."""
    installed = _plan(
        "ip-old", "Complete", ["openshift-gitops-operator.v1.19.7"], approved=True
    )
    hop = _plan("ip-hop", "RequiresApproval", ["openshift-gitops-operator.v1.22.0"])
    hop_installing = _plan(
        "ip-hop", "Installing", ["openshift-gitops-operator.v1.22.0"], approved=True
    )
    target = _plan(
        "ip-target", "RequiresApproval", ["openshift-gitops-operator.v1.22.3"]
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=_plans(installed, hop)),
            oc_result(stdout="patched"),
            oc_result(stdout=_plans(installed, hop_installing)),
            oc_result(stdout=_plans(installed, hop_installing, target)),
            oc_result(stdout="patched"),
        ],
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mocker.patch("enclave.reconcile.operator_versions.time.monotonic", return_value=0.0)

    _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    patched = [
        call.args[0][3]
        for call in mock_run.call_args_list
        if call.args[0][1] == "patch"
    ]
    assert patched == ["ip-hop", "ip-target"]


@pytest.mark.usefixtures("no_held_csvs")
@pytest.mark.parametrize("operator_approves", [True, False])
def test_upgrade_path_approves_operator_plan_then_its_dependencies(
    mocker: MockerFixture, oc_result: OcResultFactory, operator_approves: bool
) -> None:
    """Approve a plan for the primary CSV alone, then one for its dependencies."""
    csv_map = csv_version_map("4.22.9-rhodf", ["odf-operator", "odf-dependencies"])
    primary = _plan("ip-odf", "RequiresApproval", ["odf-operator.v4.22.9-rhodf"])
    primary_installing = _plan(
        "ip-odf", "Installing", ["odf-operator.v4.22.9-rhodf"], approved=True
    )
    dependencies = _plan(
        "ip-deps",
        "Installing" if operator_approves else "RequiresApproval",
        ["odf-dependencies.v4.22.9-rhodf"],
        approved=operator_approves,
    )
    responses = [
        oc_result(stdout=_plans(primary)),
        oc_result(stdout="patched"),
        oc_result(stdout=_plans(primary_installing, dependencies)),
    ]
    if not operator_approves:
        responses.append(oc_result(stdout="patched"))
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command", side_effect=responses
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mocker.patch("enclave.reconcile.operator_versions.time.monotonic", return_value=0.0)

    _approve_upgrade_path("openshift-storage", csv_map, target_csv_names(csv_map))

    patched = [
        call.args[0][3]
        for call in mock_run.call_args_list
        if call.args[0][1] == "patch"
    ]
    assert patched == (["ip-odf"] if operator_approves else ["ip-odf", "ip-deps"])


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_waits_for_a_plan_without_status(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A target plan without a status is not counted until OLM processes it."""
    target_csv = ["openshift-gitops-operator.v1.22.3"]
    unprocessed = _plan_without_status("ip-target", target_csv)
    unprocessed["spec"]["approved"] = False
    target = _plan("ip-target", "RequiresApproval", target_csv)
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=_plans(unprocessed)),
            oc_result(stdout=_plans(target)),
            oc_result(stdout="patched"),
        ],
    )
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mocker.patch("enclave.reconcile.operator_versions.time.monotonic", return_value=0.0)

    _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    assert mock_sleep.call_count == 1
    assert mock_run.call_args_list[2].args[0][1:4] == [
        "patch",
        "installplan.operators.coreos.com",
        "ip-target",
    ]


def test_upgrade_path_returns_when_target_plan_already_approved(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Stop without approving anything when the target plan is already approved."""
    target = _plan(
        "ip-target", "Installing", ["openshift-gitops-operator.v1.22.3"], approved=True
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=_plans(target)),
    )
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    mock_run.assert_called_once()
    mock_sleep.assert_not_called()


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_ignores_approved_plan_still_requiring_approval(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Do not re-approve or restart the deadline for an already-approved plan."""
    stuck = _plan(
        "ip-hop",
        "RequiresApproval",
        ["openshift-gitops-operator.v1.22.0"],
        approved=True,
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=_plans(stuck)),
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1.0, 1800.0],
    )

    with pytest.raises(
        OperatorTimeoutError, match="No InstallPlan containing target CSVs"
    ):
        _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    assert mock_run.call_count == 2
    assert all(call.args[0][1] != "patch" for call in mock_run.call_args_list)


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_does_not_approve_newer_than_target(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Never approve a plan beyond the target version and time out instead."""
    newer = _plan("ip-newer", "RequiresApproval", ["openshift-gitops-operator.v1.23.0"])
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=_plans(newer)),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1800.0],
    )

    with pytest.raises(
        OperatorTimeoutError, match="No InstallPlan containing target CSVs"
    ):
        _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    assert all(call.args[0][1] != "patch" for call in mock_run.call_args_list)


@pytest.mark.usefixtures("no_held_csvs")
def test_upgrade_path_times_out_without_target_plan(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Raise after the deadline if no plan on the upgrade path appears."""
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=_plans()),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1800.0],
    )

    with pytest.raises(
        OperatorTimeoutError, match="No InstallPlan containing target CSVs"
    ):
        _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)


def test_upgrade_path_times_out_after_retrieval_timeout(
    mocker: MockerFixture,
) -> None:
    """Stop retrying InstallPlan retrieval after the deadline."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=TimeoutError("oc timed out"),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1800.0],
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    with pytest.raises(OperatorTimeoutError, match=r"oc get installplan.*timed out"):
        _approve_upgrade_path(_GITOPS_NS, _GITOPS_MAP, _GITOPS_TARGET)

    mock_run.assert_called_once()


def test_update_subscription_channel_skips_matching_channel(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Do not patch a Subscription that already uses the requested channel."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(
            stdout=json.dumps({
                "spec": {"channel": "stable-3.15"},
                "status": {"currentCSV": "quay-operator.v3.15.3"},
            })
        ),
    )

    assert _update_subscription_channel(
        dry_run=False,
        namespace="quay-enterprise",
        subscription_name="quay-operator",
        channel="stable-3.15",
    ) == (False, "quay-operator.v3.15.3")
    assert mock_run.call_count == 1


def test_update_subscription_channel_patches_changed_channel(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Patch a Subscription channel and preserve its currently installed CSV."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(
                stdout=json.dumps({
                    "spec": {"channel": "stable-3.14"},
                    "status": {"currentCSV": "quay-operator.v3.14.2"},
                })
            ),
            oc_result(stdout="patched"),
        ],
    )

    assert _update_subscription_channel(
        dry_run=False,
        namespace="quay-enterprise",
        subscription_name="quay-operator",
        channel="stable-3.15",
    ) == (True, "quay-operator.v3.14.2")
    patch_args = mock_run.call_args_list[1].args[0]
    assert patch_args[:4] == [
        "oc",
        "patch",
        "subscription.operators.coreos.com",
        "quay-operator",
    ]
    assert json.loads(patch_args[patch_args.index("-p") + 1]) == {
        "spec": {"channel": "stable-3.15"}
    }


def test_update_subscription_channel_dry_run_skips_patch(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Report a needed channel update without issuing the patch in dry-run mode."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout='{"spec": {"channel": "stable-3.14"}}'),
    )

    assert _update_subscription_channel(
        dry_run=True,
        namespace="quay-enterprise",
        subscription_name="quay-operator",
        channel="stable-3.15",
    ) == (True, None)
    assert mock_run.call_count == 1


def test_update_subscription_channel_rejects_invalid_channel(
    mocker: MockerFixture,
) -> None:
    """Reject shell metacharacters before running any oc command."""
    mock_run = mocker.patch("enclave.reconcile.operator_versions.run_oc_command")

    with pytest.raises(
        OperatorInputError, match="Invalid operator channel"
    ) as exc_info:
        _update_subscription_channel(
            dry_run=False,
            namespace="quay-enterprise",
            subscription_name="quay-operator",
            channel="stable-3.15;id",
        )
    assert isinstance(exc_info.value, ValueError)
    mock_run.assert_not_called()


def test_update_subscription_channel_get_failure_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Raise when the Subscription cannot be fetched."""
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout="", returncode=1, stderr="not found"),
    )

    with pytest.raises(OperatorCommandError, match="oc get subscription"):
        _update_subscription_channel(
            dry_run=False,
            namespace="quay-enterprise",
            subscription_name="quay-operator",
            channel="stable-3.15",
        )


def test_update_subscription_channel_patch_failure_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Raise when patching the Subscription channel fails."""
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout='{"spec": {"channel": "stable-3.14"}}'),
            oc_result(stdout="", returncode=1, stderr="forbidden"),
        ],
    )

    with pytest.raises(OperatorCommandError, match="oc patch subscription"):
        _update_subscription_channel(
            dry_run=False,
            namespace="quay-enterprise",
            subscription_name="quay-operator",
            channel="stable-3.15",
        )


# ---------------------------------------------------------------------------
# approve_install_plans — fixture-backed (real cluster data)
# ---------------------------------------------------------------------------


def test_approve_fixture_skips_newer_than_desired(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Real cluster data: install-72xtr (Complete) and install-9h5cl (v3.15.4) are both skipped when desired is 3.15.3."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=fxt.get_json("install_plans.yaml")),
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.3"})
    assert mock_run.call_count == 1


def test_approve_fixture_approves_when_at_desired(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Real cluster data: install-9h5cl (v3.15.4, RequiresApproval) is approved when desired is 3.15.4."""
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=fxt.get_json("install_plans.yaml")),
            oc_result(stdout="patched"),
        ],
    )
    dry_run = False
    approve_install_plans(dry_run, "quay-enterprise", {"quay-operator": "3.15.4"})
    assert mock_run.call_count == 2
    patch_call = mock_run.call_args_list[1]
    assert "install-9h5cl" in patch_call.args[0]


# ---------------------------------------------------------------------------
# reconcile
# ---------------------------------------------------------------------------


def test_reconcile_calls_approve_and_wait(mocker: MockerFixture) -> None:
    """reconcile calls approve_install_plans then waits for the CSVs to succeed."""
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mock_wait = mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = False
    reconcile("3.15.3", "quay-enterprise", ["quay-operator"], dry_run=dry_run)
    mock_approve.assert_called_once_with(
        dry_run,
        "quay-enterprise",
        {"quay-operator": "3.15.3"},
    )
    mock_wait.assert_called_once_with("quay-enterprise", {"quay-operator": "3.15.3"})


def test_reconcile_follows_upgrade_path_after_channel_change(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Approve along the upgrade path when a channel change needs an upgrade."""
    subscription = {
        "spec": {"channel": "stable-3.14"},
        "status": {"currentCSV": "quay-operator.v3.14.2"},
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout="patched"),
            oc_result(stdout=_csvs("quay-operator.v3.14.2")),
        ],
    )
    mock_path = mocker.patch(
        "enclave.reconcile.operator_versions._approve_upgrade_path"
    )
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = False

    reconcile(
        "3.15.3",
        "quay-enterprise",
        ["quay-operator"],
        dry_run,
        channel="stable-3.15",
        subscription_name="quay-operator",
    )

    mock_path.assert_called_once_with(
        "quay-enterprise",
        {"quay-operator": "3.15.3"},
        {"quay-operator.v3.15.3"},
    )
    mock_approve.assert_not_called()


def test_reconcile_follows_upgrade_path_when_channel_already_set(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Resume the upgrade path when an earlier run already changed the channel."""
    subscription = {
        "spec": {"channel": "gitops-1.22"},
        "status": {"currentCSV": "openshift-gitops-operator.v1.22.0"},
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout=_csvs("openshift-gitops-operator.v1.22.0")),
        ],
    )
    mock_path = mocker.patch(
        "enclave.reconcile.operator_versions._approve_upgrade_path"
    )
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")

    reconcile(
        "1.22.3",
        "openshift-gitops-operator",
        ["openshift-gitops-operator"],
        dry_run=False,
        channel="gitops-1.22",
        subscription_name="openshift-gitops-operator",
    )

    mock_path.assert_called_once_with(
        "openshift-gitops-operator",
        {"openshift-gitops-operator": "1.22.3"},
        {"openshift-gitops-operator.v1.22.3"},
    )


def test_reconcile_skips_plan_wait_when_target_csv_is_installed(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Skip the plan wait when every target CSV already exists in the namespace."""
    subscription = {
        "spec": {"channel": "stable-3.14"},
        "status": {"currentCSV": "quay-operator.v3.15.3"},
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout="patched"),
            oc_result(stdout=_csvs("quay-operator.v3.15.3")),
        ],
    )
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = False

    reconcile(
        "3.15.3",
        "quay-enterprise",
        ["quay-operator"],
        dry_run,
        channel="stable-3.15",
        subscription_name="quay-operator",
    )

    mock_approve.assert_called_once_with(
        dry_run, "quay-enterprise", {"quay-operator": "3.15.3"}
    )


ODF_CSV_NAMES = ["odf-operator", "odf-dependencies", "ocs-tls-profiles"]
ODF_MAP = dict.fromkeys(ODF_CSV_NAMES, "4.22.9-rhodf")
ODF_TARGETS = {f"{name}.v4.22.9-rhodf" for name in ODF_CSV_NAMES}


@pytest.mark.parametrize(
    ("present", "missing"),
    [
        pytest.param(
            ["odf-operator.v4.21.18-rhodf", "odf-dependencies.v4.21.18-rhodf"],
            ODF_TARGETS,
            id="first-plan-pending",
        ),
        pytest.param(
            ["odf-operator.v4.22.9-rhodf", "odf-dependencies.v4.21.18-rhodf"],
            ODF_TARGETS - {"odf-operator.v4.22.9-rhodf"},
            id="dependency-plan-pending",
        ),
    ],
)
def test_reconcile_resume_follows_upgrade_path_until_all_target_csvs_exist(
    mocker: MockerFixture,
    oc_result: OcResultFactory,
    present: list[str],
    missing: set[str],
) -> None:
    """Resume the upgrade path when OLM already reports the target as currentCSV."""
    subscription = {
        "spec": {"channel": "stable-4.22"},
        "status": {
            "currentCSV": "odf-operator.v4.22.9-rhodf",
            "installedCSV": "odf-operator.v4.21.18-rhodf",
        },
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout=_csvs(*present)),
        ],
    )
    mock_path = mocker.patch(
        "enclave.reconcile.operator_versions._approve_upgrade_path"
    )
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")

    reconcile(
        "4.22.9-rhodf",
        "openshift-storage",
        ODF_CSV_NAMES,
        dry_run=False,
        channel="stable-4.22",
        subscription_name="odf-operator",
    )

    mock_path.assert_called_once_with("openshift-storage", ODF_MAP, missing)
    mock_approve.assert_not_called()


def test_reconcile_resume_does_not_need_installplans_of_existing_csvs(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Finish when the parent's InstallPlan is gone and the rest are approved."""
    subscription = {
        "spec": {"channel": "stable-4.22"},
        "status": {"currentCSV": "odf-operator.v4.22.9-rhodf"},
    }
    dependencies = _plan(
        "ip-deps",
        "Installing",
        ["odf-dependencies.v4.22.9-rhodf", "ocs-tls-profiles.v4.22.9-rhodf"],
        approved=True,
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout=_csvs("odf-operator.v4.22.9-rhodf")),
            oc_result(stdout=_plans(dependencies)),
        ],
    )
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")
    mock_wait = mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")

    reconcile(
        "4.22.9-rhodf",
        "openshift-storage",
        ODF_CSV_NAMES,
        dry_run=False,
        channel="stable-4.22",
        subscription_name="odf-operator",
    )

    mock_sleep.assert_not_called()
    mock_wait.assert_called_once_with("openshift-storage", ODF_MAP)


def test_reconcile_present_csv_query_failure_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Fail instead of guessing when the namespace CSVs cannot be listed."""
    subscription = {
        "spec": {"channel": "stable-4.22"},
        "status": {"currentCSV": "odf-operator.v4.22.9-rhodf"},
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(returncode=1, stderr="forbidden"),
        ],
    )

    with pytest.raises(OperatorCommandError, match="clusterserviceversion"):
        reconcile(
            "4.22.9-rhodf",
            "openshift-storage",
            ODF_CSV_NAMES,
            dry_run=False,
            channel="stable-4.22",
            subscription_name="odf-operator",
        )


def test_reconcile_present_csv_unexpected_output_raises(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Reject CSV list output without items."""
    subscription = {
        "spec": {"channel": "stable-4.22"},
        "status": {"currentCSV": "odf-operator.v4.22.9-rhodf"},
    }
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=json.dumps(subscription)),
            oc_result(stdout="{}"),
        ],
    )

    with pytest.raises(
        OperatorOutputError, match=r"clusterserviceversion .* unexpected output"
    ):
        reconcile(
            "4.22.9-rhodf",
            "openshift-storage",
            ODF_CSV_NAMES,
            dry_run=False,
            channel="stable-4.22",
            subscription_name="odf-operator",
        )


def test_reconcile_dry_run_does_not_wait_for_plan_after_channel_change(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Do not patch or poll for a plan after a channel change in dry-run mode."""
    subscription = {
        "spec": {"channel": "stable-3.14"},
        "status": {"currentCSV": "quay-operator.v3.14.2"},
    }
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=json.dumps(subscription)),
    )
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mock_wait = mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = True

    reconcile(
        "3.15.3",
        "quay-enterprise",
        ["quay-operator"],
        dry_run,
        channel="stable-3.15",
        subscription_name="quay-operator",
    )

    assert mock_run.call_count == 1
    mock_approve.assert_called_once_with(
        dry_run, "quay-enterprise", {"quay-operator": "3.15.3"}
    )
    mock_wait.assert_not_called()


def test_reconcile_dry_run_skips_wait(mocker: MockerFixture) -> None:
    """In dry-run mode reconcile calls approve but never waits for CSV status."""
    mocker.patch("enclave.reconcile.operator_versions.approve_install_plans")
    mock_wait = mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    reconcile("3.15.3", "quay-enterprise", ["quay-operator"], dry_run=True)
    mock_wait.assert_not_called()


def test_reconcile_replaces_plus_in_version(mocker: MockerFixture) -> None:
    """'+' in the version string is normalised to '-' before building CSV names."""
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = False
    reconcile(
        "4.21.0+202610241344", "metallb-system", ["metallb-operator"], dry_run=dry_run
    )
    mock_approve.assert_called_once_with(
        dry_run,
        "metallb-system",
        {"metallb-operator": "4.21.0-202610241344"},
    )


def test_reconcile_multiple_csv_names(mocker: MockerFixture) -> None:
    """With multiple CSV names, approve and the CSV wait each run once for all."""
    mock_approve = mocker.patch(
        "enclave.reconcile.operator_versions.approve_install_plans"
    )
    mock_wait = mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    dry_run = False
    reconcile(
        "5.0.3",
        "openshift-update-service",
        ["update-service-operator", "another-csv"],
        dry_run=dry_run,
    )
    mock_approve.assert_called_once_with(
        dry_run,
        "openshift-update-service",
        {"update-service-operator": "5.0.3", "another-csv": "5.0.3"},
    )
    mock_wait.assert_called_once_with(
        "openshift-update-service",
        {"update-service-operator": "5.0.3", "another-csv": "5.0.3"},
    )


# ---------------------------------------------------------------------------
# Automatic approval window for csvMirror operators
# ---------------------------------------------------------------------------

ODF_NS = "openshift-storage"
ODF_TARGET_CSV = "odf-operator.v4.21.18-rhodf"
ODF_INSTALLED_CSV = "odf-operator.v4.20.7-rhodf"


def odf_subscription(approval: str, restore_to: str | None = None) -> str:
    """Serialize the odf-operator Subscription as `oc get -o json` output."""
    annotations = (
        {} if restore_to is None else {RESTORE_APPROVAL_ANNOTATION: restore_to}
    )
    return json.dumps({
        "metadata": {"name": "odf-operator", "annotations": annotations},
        "spec": {"channel": "stable-4.21", "installPlanApproval": approval},
    })


ODF_GET_ARGV = [
    "oc",
    "get",
    "subscription.operators.coreos.com",
    "odf-operator",
    "-n",
    ODF_NS,
    "-o",
    "json",
]
ODF_PATCH_ARGV = [
    "oc",
    "patch",
    "subscription.operators.coreos.com",
    "odf-operator",
    "-n",
    ODF_NS,
    "--type",
    "merge",
    "-p",
]


def approval_patches(mock_run: MagicMock) -> list[dict[str, Any]]:
    """Return the JSON bodies of the oc patch calls made by the window."""
    patches = []
    for call in mock_run.call_args_list:
        argv = call.args[0]
        if argv[1] == "patch":
            assert argv[:-1] == ODF_PATCH_ARGV
            patches.append(json.loads(argv[-1]))
        else:
            assert argv == ODF_GET_ARGV
    return patches


def mock_odf_reconcile(
    mocker: MockerFixture,
    oc_result: OcResultFactory,
    subscription: str,
    present_csv: str,
    *,
    approve_error: Exception | None = None,
) -> tuple[MagicMock, MagicMock]:
    """Mock the calls reconcile makes for odf-operator; return (run_oc, events)."""
    events = mocker.MagicMock()
    mocker.patch(
        "enclave.reconcile.operator_versions._update_subscription_channel",
        return_value=(False, None),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._present_csvs",
        return_value={present_csv},
    )

    def run_oc(argv: list[str]) -> CompletedProcess[str]:
        """Record approval patches and return the Subscription for gets."""
        if argv[:-1] == ODF_PATCH_ARGV:
            events.patch(json.loads(argv[-1]))
            return oc_result(stdout="patched")
        assert argv == ODF_GET_ARGV
        return oc_result(stdout=subscription)

    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command", side_effect=run_oc
    )
    events.attach_mock(
        mocker.patch(
            "enclave.reconcile.operator_versions._approve_upgrade_path",
            side_effect=approve_error,
        ),
        "upgrade_path",
    )
    events.attach_mock(
        mocker.patch("enclave.reconcile.operator_versions.approve_install_plans"),
        "approve",
    )
    events.attach_mock(
        mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs"),
        "wait",
    )
    return mock_run, events


def reconcile_odf(*, csv_mirror: bool = True, dry_run: bool = False) -> None:
    """Reconcile odf-operator to 4.21.18 on stable-4.21."""
    reconcile(
        "4.21.18-rhodf",
        ODF_NS,
        ["odf-operator"],
        dry_run,
        channel="stable-4.21",
        subscription_name="odf-operator",
        csv_mirror=csv_mirror,
    )


AUTOMATIC_PATCH = {
    "metadata": {"annotations": {RESTORE_APPROVAL_ANNOTATION: "Manual"}},
    "spec": {"installPlanApproval": "Automatic"},
}
RESTORE_PATCH = {
    "metadata": {"annotations": {RESTORE_APPROVAL_ANNOTATION: None}},
    "spec": {"installPlanApproval": "Manual"},
}


def test_csv_mirror_upgrade_uses_automatic_approval_then_restores_manual(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A Manual csvMirror Subscription is Automatic only while the upgrade runs."""
    mock_run, events = mock_odf_reconcile(
        mocker, oc_result, odf_subscription("Manual"), ODF_INSTALLED_CSV
    )
    reconcile_odf()
    assert [call[0] for call in events.mock_calls] == [
        "patch",
        "upgrade_path",
        "wait",
        "patch",
    ]
    assert approval_patches(mock_run) == [AUTOMATIC_PATCH, RESTORE_PATCH]


def test_csv_mirror_subscription_already_automatic_is_left_alone(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """An Automatic Subscription without the restore annotation is not patched."""
    mock_run, events = mock_odf_reconcile(
        mocker, oc_result, odf_subscription("Automatic"), ODF_INSTALLED_CSV
    )
    reconcile_odf()
    assert approval_patches(mock_run) == []
    assert [call[0] for call in events.mock_calls] == ["upgrade_path", "wait"]


def test_csv_mirror_restores_manual_left_by_an_interrupted_run(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A leftover restore annotation sets the Subscription back to Manual."""
    mock_run, events = mock_odf_reconcile(
        mocker, oc_result, odf_subscription("Automatic", "Manual"), ODF_TARGET_CSV
    )
    reconcile_odf()
    assert [call[0] for call in events.mock_calls] == ["approve", "wait", "patch"]
    assert approval_patches(mock_run) == [RESTORE_PATCH]


def test_csv_mirror_restores_manual_when_the_upgrade_fails(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """Manual approval is restored even when the upgrade path raises."""
    mock_run, _ = mock_odf_reconcile(
        mocker,
        oc_result,
        odf_subscription("Manual"),
        ODF_INSTALLED_CSV,
        approve_error=TimeoutError("no plan"),
    )
    with pytest.raises(TimeoutError):
        reconcile_odf()
    assert approval_patches(mock_run) == [AUTOMATIC_PATCH, RESTORE_PATCH]


@pytest.mark.parametrize(("csv_mirror", "dry_run"), [(False, False), (True, True)])
def test_approval_window_needs_csv_mirror_and_a_real_run(
    mocker: MockerFixture, oc_result: OcResultFactory, csv_mirror: bool, dry_run: bool
) -> None:
    """Without csvMirror, or in dry-run mode, the Subscription is not read or patched."""
    mock_run, _ = mock_odf_reconcile(
        mocker, oc_result, odf_subscription("Manual"), ODF_INSTALLED_CSV
    )
    reconcile_odf(csv_mirror=csv_mirror, dry_run=dry_run)
    mock_run.assert_not_called()


def test_approval_window_reports_subscription_read_failures(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A failed or unreadable Subscription query raises a typed error."""
    mocker.patch(
        "enclave.reconcile.operator_versions._update_subscription_channel",
        return_value=(False, None),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._present_csvs",
        return_value={ODF_INSTALLED_CSV},
    )
    run = mocker.patch("enclave.reconcile.operator_versions.run_oc_command")
    errors: list[tuple[CompletedProcess[str], type[Exception], str]] = [
        (oc_result(returncode=1, stderr="boom"), OperatorCommandError, "failed"),
        (oc_result(stdout="[]"), OperatorOutputError, "unexpected output"),
    ]
    for result, error, message in errors:
        run.reset_mock()
        run.return_value = result
        with pytest.raises(error, match=message):
            reconcile_odf()
        run.assert_called_once_with(ODF_GET_ARGV)


def test_approval_window_restores_manual_when_the_automatic_patch_fails(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A failed switch to Automatic raises and still restores Manual."""
    mocker.patch(
        "enclave.reconcile.operator_versions._update_subscription_channel",
        return_value=(False, None),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._present_csvs",
        return_value={ODF_INSTALLED_CSV},
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=odf_subscription("Manual")),
            oc_result(returncode=1, stderr="timed out"),
            oc_result(stdout="patched"),
        ],
    )
    approve = mocker.patch("enclave.reconcile.operator_versions._approve_upgrade_path")
    with pytest.raises(OperatorCommandError, match="oc patch subscription"):
        reconcile_odf()
    approve.assert_not_called()
    assert approval_patches(mock_run) == [AUTOMATIC_PATCH, RESTORE_PATCH]


def test_approval_window_reports_restore_failures(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A failed restore to Manual raises OperatorCommandError."""
    mocker.patch(
        "enclave.reconcile.operator_versions._update_subscription_channel",
        return_value=(False, None),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._present_csvs",
        return_value={ODF_TARGET_CSV},
    )
    mocker.patch("enclave.reconcile.operator_versions.approve_install_plans")
    mocker.patch("enclave.reconcile.operator_versions._wait_for_csvs")
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=odf_subscription("Automatic", "Manual")),
            oc_result(returncode=1, stderr="denied"),
        ],
    )
    with pytest.raises(OperatorCommandError, match="oc patch subscription"):
        reconcile_odf()
    assert approval_patches(mock_run) == [RESTORE_PATCH]


def test_approval_window_failed_restore_keeps_the_upgrade_error(
    mocker: MockerFixture, oc_result: OcResultFactory
) -> None:
    """A failed restore during a failed upgrade is logged; the upgrade error raises."""
    mocker.patch(
        "enclave.reconcile.operator_versions._update_subscription_channel",
        return_value=(False, None),
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._present_csvs",
        return_value={ODF_INSTALLED_CSV},
    )
    mocker.patch(
        "enclave.reconcile.operator_versions._approve_upgrade_path",
        side_effect=TimeoutError("no plan"),
    )
    mock_run = mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        side_effect=[
            oc_result(stdout=odf_subscription("Manual")),
            oc_result(stdout="patched"),
            oc_result(returncode=1, stderr="denied"),
        ],
    )
    warning = mocker.patch("enclave.reconcile.operator_versions.logger.warning")
    with pytest.raises(TimeoutError, match="no plan"):
        reconcile_odf()
    assert approval_patches(mock_run) == [AUTOMATIC_PATCH, RESTORE_PATCH]
    warning.assert_called_once()
    assert "was not restored" in warning.call_args.args[0]


# ---------------------------------------------------------------------------
# CSVs held as not upgradeable
# ---------------------------------------------------------------------------

CEPH_WARN = (
    "operator is not upgradeable: ocs-operator.v4.21.18-rhodf:CephCluster "
    "health is HEALTH_WARN"
)


def csv_item(
    name: str, phase: str, reason: str = "", message: str = ""
) -> dict[str, Any]:
    """Build a ClusterServiceVersion item with a status phase and reason."""
    return {
        "metadata": {"name": name},
        "status": {"phase": phase, "reason": reason, "message": message},
    }


def held_csv() -> dict[str, Any]:
    """Return odf-operator 4.22.9 held by an Upgradeable=False condition."""
    return csv_item(
        "odf-operator.v4.22.9-rhodf",
        "Pending",
        "OperatorConditionNotUpgradeable",
        CEPH_WARN,
    )


def test_check_upgradeable_ignores_unheld_and_unmanaged_csvs() -> None:
    """Only managed CSVs in Pending with the not-upgradeable reason count."""
    csvs = [
        csv_item("odf-operator.v4.22.9-rhodf", "Pending", "RequirementsNotMet"),
        csv_item("other-operator.v1.0.0", "Pending", "OperatorConditionNotUpgradeable"),
        csv_item("odf-operator.v4.21.18-rhodf", "Replacing", "BeingReplaced"),
    ]
    assert _check_upgradeable(ODF_NS, csvs, ODF_MAP, 12.0) is None


def test_check_upgradeable_warns_then_raises_after_grace(
    mocker: MockerFixture,
) -> None:
    """A hold is logged until it lasts the grace period, then raises."""
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[100.0, 399.0, 400.0],
    )
    warning = mocker.patch("enclave.reconcile.operator_versions.logger.warning")

    since = _check_upgradeable(ODF_NS, [held_csv()], ODF_MAP, None)
    assert since == pytest.approx(100.0)
    assert _check_upgradeable(ODF_NS, [held_csv()], ODF_MAP, since) == since
    assert warning.call_count == 2
    assert CEPH_WARN in warning.call_args.args[-1]
    with pytest.raises(OperatorNotUpgradeableError, match="HEALTH_WARN"):
        _check_upgradeable(ODF_NS, [held_csv()], ODF_MAP, since)


def test_upgrade_path_fails_when_a_csv_stays_held(mocker: MockerFixture) -> None:
    """The upgrade path stops with the hold message instead of timing out."""
    mocker.patch(
        "enclave.reconcile.operator_versions._get_install_plans", return_value=[]
    )
    get_csvs = mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs", return_value=[held_csv()]
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 0.0, 0.0, 300.0],
    )
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    with pytest.raises(OperatorNotUpgradeableError, match="CephCluster health"):
        _approve_upgrade_path(ODF_NS, ODF_MAP, ODF_TARGETS)

    assert get_csvs.call_count == 2
    mock_sleep.assert_called_once_with(10)


def test_wait_for_csvs_returns_once_all_targets_succeed(
    mocker: MockerFixture,
) -> None:
    """Poll until every target CSV is Succeeded; a short hold is tolerated."""
    targets = sorted(ODF_TARGETS)
    mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs",
        side_effect=[
            [held_csv()],
            [csv_item(name, "Installing") for name in targets],
            [csv_item(name, "Succeeded") for name in targets],
        ],
    )
    mocker.patch("enclave.reconcile.operator_versions.time.monotonic", return_value=0.0)
    mock_sleep = mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    _wait_for_csvs(ODF_NS, ODF_MAP)

    assert mock_sleep.call_count == 2


def test_wait_for_csvs_fails_when_a_csv_stays_held(mocker: MockerFixture) -> None:
    """The CSV wait stops with the hold message after the grace period."""
    mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs", return_value=[held_csv()]
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 0.0, 0.0, 300.0],
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    with pytest.raises(OperatorNotUpgradeableError, match="CephCluster health"):
        _wait_for_csvs(ODF_NS, ODF_MAP)


def test_wait_for_csvs_times_out_with_current_phases(mocker: MockerFixture) -> None:
    """Report the phases of the CSVs that did not succeed at the deadline."""
    mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs",
        return_value=[csv_item("quay-operator.v3.15.3", "Installing")],
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1800.0],
    )

    with pytest.raises(
        OperatorTimeoutError,
        match=r"did not reach status.phase=Succeeded.*'quay-operator.v3.15.3': "
        "'Installing'",
    ):
        _wait_for_csvs("quay-enterprise", {"quay-operator": "3.15.3"})


def test_wait_for_csvs_restarts_the_deadline_on_progress(
    mocker: MockerFixture,
) -> None:
    """A newly succeeded CSV restarts the 30-minute deadline."""
    first, second = "update-service-operator.v5.0.3", "another-csv.v5.0.3"
    mocker.patch(
        "enclave.reconcile.operator_versions._get_csvs",
        side_effect=[
            [csv_item(first, "Succeeded"), csv_item(second, "Installing")],
            [csv_item(first, "Succeeded"), csv_item(second, "Succeeded")],
        ],
    )
    mocker.patch(
        "enclave.reconcile.operator_versions.time.monotonic",
        side_effect=[0.0, 1700.0, 1800.0, 1800.0],
    )
    mocker.patch("enclave.reconcile.operator_versions.time.sleep")

    _wait_for_csvs(
        "openshift-update-service",
        {"update-service-operator": "5.0.3", "another-csv": "5.0.3"},
    )


@pytest.mark.parametrize("stdout", ['{"items": {}}', '{"items": null}', "[]"])
def test_get_csvs_rejects_unexpected_output(
    mocker: MockerFixture, oc_result: OcResultFactory, stdout: str
) -> None:
    """CSV list output without an items list raises OperatorOutputError."""
    mocker.patch(
        "enclave.reconcile.operator_versions.run_oc_command",
        return_value=oc_result(stdout=stdout),
    )
    with pytest.raises(OperatorOutputError, match="clusterserviceversion"):
        _get_csvs(ODF_NS, None)
