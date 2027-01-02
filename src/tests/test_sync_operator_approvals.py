"""Exercise fleet approval changes through upgrade and sync with an inert hub.

A temporary Landing Zone uses executable stubs for host setup, preflight checks,
installation history, and mirroring. The fake oc executable and in-process
transport share JSON fixture state.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from click.testing import CliRunner, Result
from jinja2 import Environment, StrictUndefined
from pytest_mock import MockerFixture

from enclave.cli import cli

REPO = Path(__file__).resolve().parents[2]
# The release-path policy ships with the upgrade guard on the CI merge base.
HAS_UPGRADE_GUARD = (REPO / "defaults/upgrade_paths.yaml").is_file()
UPGRADE_GUARD = ("check-upgrade:upgrade",) if HAS_UPGRADE_GUARD else ()
SYNC_SETUP = ("auth", "setup-env", "setup-cli", "version-show")
SYNC_GUARD = ("check-upgrade:sync",) if HAS_UPGRADE_GUARD else ()
SYNC_VALIDATION = ("validate-schema", "validate-config")
SYNC_PREFLIGHT = (*SYNC_SETUP, *SYNC_GUARD, *SYNC_VALIDATION)
SYNC_AFTER_RESTORE = ("refresh-binaries", "configure-hub", "mirror", "history:sync")
POLICY_NAMESPACE = "openshift-acm-policies"
POLICY_RESOURCE = "policies.policy.open-cluster-management.io"
REPLICA_LABEL = "policy.open-cluster-management.io/root-policy"
ANNOTATION = "enclave.redhat.com/restore-spoke-install-plan-approval"
type Document = dict[str, Any]


def _executable(path: Path, body: str) -> None:
    """Write a fixture executable with a shell that stops on errors."""
    path.write_text(f"#!/bin/bash\nset -eu\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


def _read_json(path: Path) -> Document:
    """Read the fake hub's persisted observations and state."""
    return cast("Document", json.loads(path.read_text(encoding="utf-8")))


def _write_json(path: Path, value: Document) -> None:
    """Persist the fake hub's state between requests."""
    path.write_text(json.dumps(value), encoding="utf-8")


def _subscription(namespace: str, name: str, approval: str) -> Document:
    """Create one inert embedded OLM Subscription."""
    return {
        "apiVersion": "operators.coreos.com/v1alpha1",
        "kind": "Subscription",
        "metadata": {"namespace": namespace, "name": name},
        "spec": {"installPlanApproval": approval},
    }


def _policy(*objects: Document, record: list[str] | None = None) -> Document:
    """Create a root Policy in a namespace independent of plugin configuration."""
    annotations = {"fixture.example/keep": "unchanged"}
    if record is not None:
        annotations[ANNOTATION] = json.dumps(record)
    return {
        "metadata": {
            "name": "operators",
            "namespace": "site-policies",
            "resourceVersion": "10",
            "annotations": annotations,
        },
        "spec": {
            "policy-templates": [
                {
                    "objectDefinition": {
                        "apiVersion": "policy.open-cluster-management.io/v1",
                        "kind": "ConfigurationPolicy",
                        "spec": {
                            "object-templates": [
                                {"objectDefinition": obj} for obj in objects
                            ]
                        },
                    },
                }
            ],
        },
    }


def _objects(policy: Document) -> list[Document]:
    """Extract the fixture Policy's embedded objects for assertions."""
    template = policy["spec"]["policy-templates"][0]["objectDefinition"]
    return [item["objectDefinition"] for item in template["spec"]["object-templates"]]


@pytest.fixture
def landing_zone(tmp_path: Path) -> Path:
    """Install stubs for host setup, the cluster API, and every mirror command."""
    fixture_bin = tmp_path / "bin"
    fixture_bin.mkdir()
    auth = tmp_path / "ocp-cluster/auth"
    auth.mkdir(parents=True)
    (auth / "kubeconfig").touch()
    (tmp_path / "release").write_text(
        'CPE_NAME="cpe:/o:redhat:enterprise_linux:10"\n', encoding="utf-8"
    )
    sync = (REPO / "sync.sh").read_text(encoding="utf-8")
    sync = sync.replace("~/.lck-rh-lz", '"${FIXTURE_DIR}/lock"')
    for release in ("/etc/os-release", "/etc/redhat-release"):
        sync = sync.replace(release, '"${FIXTURE_DIR}/release"')
    (tmp_path / "sync.sh").write_text(sync, encoding="utf-8")
    for name in (
        "bash",
        "cat",
        "date",
        "dirname",
        "head",
        "jq",
        "mkdir",
        "rm",
        "tee",
        "touch",
    ):
        command = shutil.which(name)
        assert command is not None, name
        (fixture_bin / name).symlink_to(command)
    (tmp_path / ".version").write_text("fixture\n", encoding="utf-8")
    (tmp_path / "config").mkdir()
    (tmp_path / "config/global.yaml").touch()
    (tmp_path / "defaults").mkdir()
    (tmp_path / "defaults/platforms.yaml").touch()
    (tmp_path / "playbooks/common").mkdir(parents=True)
    (tmp_path / "playbooks/common/load-vars.yaml").touch()
    _executable(
        fixture_bin / "python", 'printf \'{"workingDir":"%s"}\\n\' "$FIXTURE_DIR"'
    )
    _executable(fixture_bin / "sudo", 'echo setup-env >> "$FIXTURE_DIR/events"')
    _executable(
        tmp_path / "setup_ansible.sh", 'echo setup-cli >> "$FIXTURE_DIR/events"'
    )
    _executable(
        tmp_path / "validations.sh",
        'exec "$FIXTURE_PYTHON" "$FIXTURE_CLIENT" validate-config "$@"',
    )
    _executable(fixture_bin / "oc", 'exec "$FIXTURE_PYTHON" "$FIXTURE_CLIENT" oc "$@"')
    _executable(
        fixture_bin / "enclave",
        'if [[ "$1 $2" == "reconcile plugin-operator-versions" ]]; then\n'
        '    printf "hub-addon-cli %s\\n" "${*:3}" >> "$FIXTURE_DIR/events"\n'
        '    exec "$FIXTURE_PYTHON" -m enclave.cli "$@"\n'
        "fi\n"
        'if [[ "$*" == "reconcile operator-versions --use-defaults" ]]; then\n'
        '    echo hub-operators >> "$FIXTURE_DIR/events"\n'
        "    exit 0\n"
        "fi\n"
        'if [[ "$1 $2 $3" == "reconcile toggle-install-plan-approval automatic" ]]; then\n'
        '    printf "automatic-cli %s\\n" "${*:4}" >> "$FIXTURE_DIR/events"\n'
        '    exec "$FIXTURE_PYTHON" -m enclave.cli "$@"\n'
        "fi\n"
        'if [[ "$*" == "reconcile toggle-install-plan-approval manual" ]]; then\n'
        '    echo restore-cli >> "$FIXTURE_DIR/events"\n'
        '    exec "$FIXTURE_PYTHON" -m enclave.cli "$@"\n'
        "fi\n"
        'exec "$FIXTURE_PYTHON" "$FIXTURE_CLIENT" enclave "$@"',
    )
    _executable(
        fixture_bin / "ansible-playbook",
        'exec "$FIXTURE_PYTHON" "$FIXTURE_CLIENT" ansible-playbook "$@"',
    )
    return tmp_path


def _fixture_env(root: Path) -> dict[str, str]:
    """Point subprocesses at fixture state and the current Enclave source."""
    return {
        "HOME": str(Path.home()),
        "PATH": str(root / "bin"),
        "PYTHONPATH": str(REPO / "src"),
        "FIXTURE_DIR": str(root),
        "FIXTURE_PYTHON": sys.executable,
        "FIXTURE_CLIENT": str(Path(__file__).resolve()),
    }


@pytest.fixture
def reconcile_fleet(
    landing_zone: Path, monkeypatch: pytest.MonkeyPatch, mocker: MockerFixture
) -> Callable[..., Result]:
    """Run Click in process with the same fake oc transport used by upgrade and sync."""
    monkeypatch.chdir(landing_zone)
    monkeypatch.setenv("FIXTURE_DIR", str(landing_zone))
    monkeypatch.setenv("KUBECONFIG", str(landing_zone / "ocp-cluster/auth/kubeconfig"))
    (landing_zone / "events").touch()

    def fake_oc_command(args: list[str]) -> subprocess.CompletedProcess[str]:
        """Capture the inert client's output as an oc subprocess result."""
        assert args[0] == "oc"
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            status = _fake_oc(args[1:])
        return subprocess.CompletedProcess(
            args, status, stdout.getvalue(), stderr.getvalue()
        )

    mocker.patch(
        "enclave.reconcile.fleet_operator_approval.run_oc_command", fake_oc_command
    )

    def invoke(*args: str) -> Result:
        """Dispatch a reconcile command through the public CLI entry point."""
        return CliRunner().invoke(cli, ["reconcile", *args])

    return invoke


def _run_sync(root: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the isolated sync entry point with its real restore subcommand."""
    events = root / "events"
    events.write_text("", encoding="utf-8")
    run = subprocess.run(
        [str(root / "bin/bash"), "./sync.sh"],
        cwd=root,
        env=_fixture_env(root),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return run, events.read_text(encoding="utf-8").splitlines()


def _descriptor(name: str) -> Document:
    """Load a shipped descriptor so fixtures use the real addon ownership data."""
    return cast(
        "Document",
        yaml.safe_load(
            (REPO / "plugins" / name / "plugin.yaml").read_text(encoding="utf-8")
        ),
    )


def _write_descriptor(root: Path, descriptor: Document) -> None:
    """Make a descriptor available to discovery and the real CLI in the fixture."""
    path = root / "plugins" / descriptor["name"] / "plugin.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(descriptor), encoding="utf-8")


def _render_policy(path: str, descriptor: Document, manual: set[str]) -> Document:
    """Render the deployment's real root Policy, with a site's Manual overrides."""
    template = Environment(undefined=StrictUndefined, autoescape=True).from_string(
        (REPO / path).read_text(encoding="utf-8")
    )
    policy: Document = yaml.safe_load(
        template.render(
            plugin=descriptor,
            catalog_mirror="fixture-catalog",
            fleet_rh_operator_catalog="fixture-redhat",
        )
    )
    policy["metadata"]["resourceVersion"] = "10"
    for obj in _objects(policy):
        if obj["kind"] == "Subscription" and _identity(obj) in manual:
            obj["spec"]["installPlanApproval"] = "Manual"
    assert manual <= _approvals(policy).keys()
    return policy


def _identity(subscription: Document) -> str:
    """Return the identity used by an embedded Subscription record."""
    metadata = subscription["metadata"]
    return f"{metadata['namespace']}/{metadata['name']}"


def _approvals(policy: Document) -> dict[str, str]:
    """Return the approval values in the fixture's literal Subscriptions."""
    return {
        _identity(obj): obj["spec"]["installPlanApproval"]
        for obj in _objects(policy)
        if obj["kind"] == "Subscription"
    }


def _run_upgrade(
    root: Path, enabled: list[str], upgrade_operators: bool
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the real upgrade and discovery plays with unrelated tasks stubbed out."""
    playbooks = root / "playbooks"
    for relative in (
        "upgrade.yaml",
        "tasks/upgrade/discover-plugin-operators.yaml",
        "tasks/enclave_operation/record.yaml",
    ):
        path = playbooks / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO / "playbooks" / relative, path)
    (playbooks / "tasks/upgrade/metal3-components.yaml").write_text(
        "[]\n", encoding="utf-8"
    )
    (playbooks / "tasks/migrations.yaml").write_text(
        '- ansible.builtin.shell: echo migrations >> "$FIXTURE_DIR/events"\n',
        encoding="utf-8",
    )
    (playbooks / "common/load-vars.yaml").write_text(
        "- ansible.builtin.set_fact:\n"
        "    resolved_platforms_vars_file: fixture-missing.yaml\n"
        "    r_platforms_override: {stat: {exists: false}}\n",
        encoding="utf-8",
    )
    caller = root.with_name(f"{root.name}-caller")
    caller.mkdir(exist_ok=True)
    config = caller / "ansible.cfg"
    config.write_text("[defaults]\n", encoding="utf-8")
    args = yaml.safe_dump({
        "workingDir": str(root),
        "enabled_plugins": enabled,
        "ansible_python_interpreter": sys.executable,
        "upgrade_operators": upgrade_operators,
        "upgrade_mgmt_cluster": False,
    })
    (caller / "vars.yaml").write_text(args, encoding="utf-8")
    events = root / "events"
    events.write_text("", encoding="utf-8")
    run = subprocess.run(
        [
            str(Path(sys.executable).with_name("ansible-playbook")),
            "-i",
            "localhost,",
            "-c",
            "local",
            str(playbooks / "upgrade.yaml"),
            "-e",
            "@vars.yaml",
        ],
        cwd=caller,
        env={
            **_fixture_env(root),
            "PATH": os.environ["PATH"],
            "ANSIBLE_CONFIG": str(config),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=90,
    )
    return run, events.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize(
    ("upgrade_operators", "failure"),
    [(True, ""), (False, ""), (True, "patch")]
    + [(True, stage) for stage in UPGRADE_GUARD],
)
def test_addon_upgrade_and_next_sync(
    landing_zone: Path, upgrade_operators: bool, failure: str
) -> None:
    """Activate only selected opt-ins after migrations and restore them before mirroring."""
    generated = "files/plugin-fleet-configuration/10-policy-operators.yaml.j2"
    cma = _descriptor("cma")
    ai = _descriptor("openshift-ai")
    gpu = _descriptor("nvidia-gpu")
    assert all(
        addon["fleetOperatorUpgrade"]["installPlanApproval"] == "manual"
        for addon in (cma, ai, gpu)
    )
    manual = {**cma, "name": "manual-mode"}
    cma["installOperators"] = True
    for addon in (cma, ai, gpu):
        addon["fleetOperatorUpgrade"] = {
            **addon["fleetOperatorUpgrade"],
            "installPlanApproval": "automatic",
        }
        _write_descriptor(landing_zone, addon)
    default_off = {
        key: val for key, val in cma.items() if key != "fleetOperatorUpgrade"
    }
    default_off.update(name="default-off", installOperators=False)
    catalog = {
        **cma,
        "name": "catalog-only",
        "installOperators": False,
        "installOperatorsFleet": False,
    }
    for addon in (manual, default_off, catalog):
        _write_descriptor(landing_zone, addon)

    cma_id = "openshift-keda/openshift-custom-metrics-autoscaler-operator"
    ai_id = "redhat-ods-operator/rhods-operator"
    vars_file = landing_zone / "state.json"
    original = [
        _render_policy(generated, cma, {cma_id}),
        _render_policy(
            "plugins/openshift-ai/files/10-policy-operators.yaml.j2",
            ai,
            {ai_id, "cert-manager-operator/openshift-cert-manager-operator"},
        ),
        _render_policy(
            "plugins/nvidia-gpu/files/10-policy.yaml.j2",
            gpu,
            {"nvidia-gpu-operator/gpu-operator-certified"},
        ),
        _render_policy(generated, default_off, {cma_id}),
        _render_policy(generated, catalog, {cma_id}),
        _render_policy(generated, manual, {cma_id}),
    ]
    # Same Subscription name in an unrelated namespace in the intended root Policy.
    templates = original[0]["spec"]["policy-templates"][0]["objectDefinition"]["spec"][
        "object-templates"
    ]
    templates.append({
        "objectDefinition": _subscription(
            "other", cma["operators"][0]["name"], "Manual"
        )
    })
    _write_json(vars_file, {"acm": True, "policies": original, "failure": failure})

    run, events = _run_upgrade(
        landing_zone,
        ["cma", "openshift-ai", "default-off", "catalog-only", "manual-mode"],
        upgrade_operators,
    )
    policies = _read_json(vars_file)["policies"]
    if failure in UPGRADE_GUARD:
        assert run.returncode != 0, run.stdout + run.stderr
        assert f"{failure} rejected by fixture" in run.stdout
        assert events == list(UPGRADE_GUARD)
        assert policies == original
        return
    if not upgrade_operators:
        assert run.returncode == 0, run.stdout + run.stderr
        assert events == [*UPGRADE_GUARD, "migrations", "history:"]
        assert policies == original
        return

    assert events == [
        *UPGRADE_GUARD,
        "migrations",
        "hub-operators",
        "hub-addon-cli --plugin=cma",
        "hub-subscription",
        "hub-csvs",
        "hub-installplans",
        "hub-csvs",
        "automatic-cli --plugin=cma --plugin=openshift-ai",
        "crd",
        "get:cma-operators",
        "get:model-prerequisites",
        "patch",
        *([] if failure else ["patch", "history:cma,openshift-ai"]),
    ]
    if failure:
        assert run.returncode != 0, run.stdout + run.stderr
        assert "forbidden in fixture" in run.stdout
        assert policies == original
        return

    assert run.returncode == 0, run.stdout + run.stderr
    for policy, before, identity in zip(
        policies[:2], original[:2], (cma_id, ai_id), strict=True
    ):
        assert json.loads(policy["metadata"]["annotations"][ANNOTATION]) == [identity]
        assert _approvals(policy) == {**_approvals(before), identity: "Automatic"}
    assert policies[2:] == original[2:]

    cma["fleetOperatorUpgrade"]["installPlanApproval"] = "manual"
    del ai["fleetOperatorUpgrade"]
    for addon in (cma, ai):
        _write_descriptor(landing_zone, addon)
    run, events = _run_sync(landing_zone)
    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [
        *SYNC_PREFLIGHT,
        "restore-cli",
        "crd",
        "list",
        "patch",
        "patch",
        *SYNC_AFTER_RESTORE,
    ]
    for policy, before in zip(_read_json(vars_file)["policies"], original, strict=True):
        assert policy["spec"] == before["spec"]
        assert policy["metadata"]["annotations"] == before["metadata"]["annotations"]


def _explicit_fixture_policy(problem: str) -> Document:
    """Build the named GPU Policy with the specified hub-side test condition."""
    policy = _policy(
        _subscription("nvidia-gpu-operator", "gpu-operator-certified", "Manual")
    )
    policy["metadata"].update(
        name="nvidia-gpu-configuration", namespace=POLICY_NAMESPACE
    )
    config = policy["spec"]["policy-templates"][0]["objectDefinition"]
    templates = config["spec"]["object-templates"]
    if problem == "missing-subscription":
        templates.clear()
    elif problem == "ambiguous-subscription":
        templates.extend(templates[:])
    elif problem == "replica":
        policy["metadata"]["labels"] = {REPLICA_LABEL: "existing-root"}
    elif problem == "disabled":
        policy["spec"]["disabled"] = True
    elif problem == "invalid-approval":
        templates[0]["objectDefinition"]["spec"]["installPlanApproval"] = "Invalid"
    return policy


def test_upgrade_discovers_explicit_spoke_addon_without_operators(
    landing_zone: Path,
) -> None:
    """Pass a Policy-only addon to the upgrade CLI without relaxing other routes."""
    spoke = _descriptor("nvidia-gpu")
    del spoke["operators"]
    spoke["fleetOperatorUpgrade"]["installPlanApproval"] = "automatic"
    cma = _descriptor("cma")
    cma["fleetOperatorUpgrade"]["installPlanApproval"] = "automatic"
    selected = [
        spoke,
        {**spoke, "name": "hub-without-operators", "installOperators": True},
        {**cma, "name": "generated-without-operators", "operators": []},
        {**cma, "name": "catalog-only", "installOperatorsFleet": False},
        {"name": "foundation-without-operators", "type": "foundation"},
        {
            **spoke,
            "name": "opted-out",
            "fleetOperatorUpgrade": {
                **spoke["fleetOperatorUpgrade"],
                "installPlanApproval": "manual",
            },
        },
    ]
    for descriptor in [*selected, {**spoke, "name": "unselected"}]:
        _write_descriptor(landing_zone, descriptor)
    path = landing_zone / "state.json"
    _write_json(path, {"acm": True, "policies": [_explicit_fixture_policy("")]})

    run, events = _run_upgrade(
        landing_zone,
        [descriptor["name"] for descriptor in selected],
        upgrade_operators=True,
    )

    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [
        *UPGRADE_GUARD,
        "migrations",
        "hub-operators",
        "automatic-cli --plugin=nvidia-gpu",
        "crd",
        "get:nvidia-gpu-configuration",
        "patch",
        "history:nvidia-gpu",
    ]
    (policy,) = _read_json(path)["policies"]
    identity = "nvidia-gpu-operator/gpu-operator-certified"
    assert _approvals(policy) == {identity: "Automatic"}
    assert json.loads(policy["metadata"]["annotations"][ANNOTATION]) == [identity]

    spoke["fleetOperatorUpgrade"]["installPlanApproval"] = "manual"
    _write_descriptor(landing_zone, spoke)
    run, events = _run_upgrade(landing_zone, ["nvidia-gpu"], upgrade_operators=True)
    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [*UPGRADE_GUARD, "migrations", "hub-operators", "history:"]
    assert _read_json(path)["policies"] == [policy]


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ((), "Missing argument"),
        (("Automatic", "--plugin=cma"), "Invalid value"),
        (("automatic",), "requires at least one --plugin"),
        (("manual", "--plugin=cma"), "does not accept --plugin"),
        (("manual", "--dry-run"), "does not accept"),
    ],
)
def test_toggle_rejects_incompatible_arguments_before_kubeconfig(
    landing_zone: Path,
    reconcile_fleet: Callable[..., Result],
    monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
    message: str,
) -> None:
    """Report usage errors even where a hub kubeconfig is unavailable."""
    monkeypatch.delenv("KUBECONFIG")
    monkeypatch.setenv("HOME", str(landing_zone))
    run = reconcile_fleet("toggle-install-plan-approval", *args)
    assert run.exit_code == 2, run.output
    assert message in run.output
    assert (landing_zone / "events").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ({}, "requires installPlanApproval"),
        (None, "requires installPlanApproval"),
        ({"installPlanApproval": "Automatic"}, "requires installPlanApproval"),
        ({"installPlanApproval": True}, "requires installPlanApproval"),
        ({"enabled": True}, "requires installPlanApproval"),
        ({"installPlanApproval": "automatic", "enabled": True}, "unsupported fields"),
    ],
)
def test_toggle_rejects_invalid_descriptor_mode_before_hub_access(
    landing_zone: Path,
    reconcile_fleet: Callable[..., Result],
    setting: object,
    message: str,
) -> None:
    """Reject invalid settings and the legacy field before probing the hub."""
    addon = _descriptor("nvidia-gpu")
    addon["fleetOperatorUpgrade"] = setting
    _write_descriptor(landing_zone, addon)
    run = reconcile_fleet(
        "toggle-install-plan-approval", "automatic", "--plugin=nvidia-gpu"
    )
    assert run.exit_code == 1, run.output
    assert message in run.output
    assert (landing_zone / "events").read_text(encoding="utf-8") == ""


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        ("missing-policy", "Missing explicitly selected Policy"),
        ("missing-subscription", "Subscriptions missing"),
        ("ambiguous-subscription", "Duplicate Subscription"),
        ("replica", "got a replica"),
        ("invalid-reference", "requires unique namespace/name"),
        ("invalid-approval", "Invalid installPlanApproval"),
        ("disabled", ""),
        ("manual-mode", ""),
        ("omitted-mode", ""),
    ],
)
def test_explicit_fleet_references_are_checked_before_patching(
    landing_zone: Path,
    reconcile_fleet: Callable[..., Result],
    problem: str,
    message: str,
) -> None:
    """Protect all selected Policies when an explicit route is invalid or ambiguous."""
    cma, gpu = (_descriptor(name) for name in ("cma", "nvidia-gpu"))
    for addon in (cma, gpu):
        addon["fleetOperatorUpgrade"]["installPlanApproval"] = "automatic"
    if problem == "invalid-reference":
        gpu["fleetOperatorUpgrade"]["subscriptions"] = ["gpu-operator-certified"]
    if problem == "manual-mode":
        gpu["fleetOperatorUpgrade"]["installPlanApproval"] = "manual"
    if problem == "omitted-mode":
        del gpu["fleetOperatorUpgrade"]
    for addon in (cma, gpu):
        _write_descriptor(landing_zone, addon)

    cma_policy = _render_policy(
        "files/plugin-fleet-configuration/10-policy-operators.yaml.j2",
        cma,
        {"openshift-keda/openshift-custom-metrics-autoscaler-operator"},
    )
    gpu_policy = _explicit_fixture_policy(problem)
    policies = [cma_policy] if problem == "missing-policy" else [cma_policy, gpu_policy]
    path = landing_zone / "state.json"
    _write_json(path, {"acm": True, "policies": policies})
    events = landing_zone / "events"
    run = reconcile_fleet(
        "toggle-install-plan-approval",
        "automatic",
        "--plugin=cma",
        "--plugin=nvidia-gpu",
    )
    after = _read_json(path)["policies"]
    if not message:
        assert run.exit_code == 0, run.output
        assert after[1] == gpu_policy
        assert events.read_text(encoding="utf-8").splitlines() == [
            "crd",
            "get:cma-operators",
            *(["get:nvidia-gpu-configuration"] if problem == "disabled" else []),
            "patch",
        ]
    else:
        assert run.exit_code == 1, run.output
        assert message in run.output
        assert after == policies
        assert "patch" not in events.read_text(encoding="utf-8").splitlines()


def test_activation_conflict_preserves_existing_recovery_record(
    landing_zone: Path, reconcile_fleet: Callable[..., Result]
) -> None:
    """Reject stale activation and preserve both old and new records on retry."""
    addon = _descriptor("nvidia-gpu")
    addon["fleetOperatorUpgrade"]["installPlanApproval"] = "automatic"
    _write_descriptor(landing_zone, addon)
    policy = _policy(
        _subscription("nvidia-gpu-operator", "gpu-operator-certified", "Manual"),
        _subscription("ops", "previous", "Automatic"),
        _subscription("ops", "unmarked", "Automatic"),
        record=["ops/previous"],
    )
    policy["metadata"].update(
        name="nvidia-gpu-configuration", namespace=POLICY_NAMESPACE
    )
    state_path = landing_zone / "state.json"
    state = {"acm": True, "policies": [policy], "failure": "conflict"}
    _write_json(state_path, state)
    upgrade = ("toggle-install-plan-approval", "automatic", "--plugin=nvidia-gpu")

    dry_run = reconcile_fleet(*upgrade, "--dry-run")
    assert dry_run.exit_code == 0, dry_run.output
    assert _read_json(state_path) == state

    stale = reconcile_fleet(*upgrade)
    assert stale.exit_code == 1, stale.output
    assert "resourceVersion test failed" in stale.output
    live = _read_json(state_path)
    (rejected,) = live["policies"]
    assert rejected["spec"] == policy["spec"]
    assert json.loads(rejected["metadata"]["annotations"][ANNOTATION]) == [
        "ops/previous"
    ]
    assert rejected["metadata"]["annotations"]["fixture.example/concurrent"] == "keep"

    del live["failure"]
    _write_json(state_path, live)
    retry = reconcile_fleet(*upgrade)
    assert retry.exit_code == 0, retry.output
    (activated,) = _read_json(state_path)["policies"]
    assert json.loads(activated["metadata"]["annotations"][ANNOTATION]) == [
        "nvidia-gpu-operator/gpu-operator-certified",
        "ops/previous",
    ]
    repeated = reconcile_fleet(*upgrade)
    assert repeated.exit_code == 0, repeated.output
    assert _read_json(state_path)["policies"] == [activated]

    restored = reconcile_fleet("toggle-install-plan-approval", "manual")
    assert restored.exit_code == 0, restored.output
    (current,) = _read_json(state_path)["policies"]
    assert _approvals(current) == {**_approvals(policy), "ops/previous": "Manual"}
    assert ANNOTATION not in current["metadata"]["annotations"]
    assert current["metadata"]["annotations"]["fixture.example/concurrent"] == "keep"


@pytest.mark.parametrize("has_acm", [False, True])
def test_sync_with_no_recovery_work(landing_zone: Path, has_acm: bool) -> None:
    """Mirror after a successful no-op with absent ACM or an unmarked Policy."""
    state = {
        "acm": has_acm,
        "policies": [_policy(_subscription("ops", "a", "Automatic"))],
    }
    path = landing_zone / "state.json"
    _write_json(path, state)
    run, events = _run_sync(landing_zone)

    assert run.returncode == 0, run.stdout + run.stderr
    probe = ["crd", "list"] if has_acm else ["crd"]
    assert events == [*SYNC_PREFLIGHT, "restore-cli", *probe, *SYNC_AFTER_RESTORE]
    assert _read_json(path) == state


@pytest.mark.parametrize("failure", [*SYNC_GUARD, *SYNC_VALIDATION])
def test_sync_preflight_rejection_preserves_recovery_record(
    landing_zone: Path, failure: str
) -> None:
    """Stop after a rejected guard or config check, with no restore or mirror."""
    policy = _policy(_subscription("ops", "a", "Automatic"), record=["ops/a"])
    path = landing_zone / "state.json"
    state = {"acm": True, "policies": [policy], "failure": failure}
    _write_json(path, state)

    run, events = _run_sync(landing_zone)

    assert run.returncode == 1, run.stdout + run.stderr
    assert f"{failure} rejected by fixture" in run.stdout + run.stderr
    assert events == list(SYNC_PREFLIGHT[: SYNC_PREFLIGHT.index(failure) + 1])
    assert _read_json(path) == state


def test_sync_restores_exact_root_policy_entries(landing_zone: Path) -> None:
    """Restore only the exact marked OLM objects and make the next sync a no-op."""
    policy = _policy(
        _subscription("ops", "already-manual", "Manual"),
        _subscription("other", "target", "Automatic"),
        {
            **_subscription("ops", "target", "Automatic"),
            "apiVersion": "example.test/v1",
        },
        _subscription("ops", "target", "Automatic"),
        _subscription("ops", "unmarked", "Automatic"),
        record=["ops/target", "ops/already-manual"],
    )
    replica = _policy(
        _subscription("ops", "target", "Automatic"), record=["ops/target"]
    )
    replica["metadata"].update({
        "namespace": "spoke",
        "labels": {REPLICA_LABEL: "root"},
    })
    path = landing_zone / "state.json"
    _write_json(path, {"acm": True, "policies": [policy, replica]})

    run, events = _run_sync(landing_zone)

    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [
        *SYNC_PREFLIGHT,
        "restore-cli",
        "crd",
        "list",
        "patch",
        *SYNC_AFTER_RESTORE,
    ]
    restored, untouched = _read_json(path)["policies"]
    assert restored["metadata"]["annotations"] == {"fixture.example/keep": "unchanged"}
    assert [obj["spec"]["installPlanApproval"] for obj in _objects(restored)] == [
        "Manual",
        "Automatic",
        "Automatic",
        "Manual",
        "Automatic",
    ]
    assert untouched == replica

    run, events = _run_sync(landing_zone)

    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [
        *SYNC_PREFLIGHT,
        "restore-cli",
        "crd",
        "list",
        *SYNC_AFTER_RESTORE,
    ]
    assert _read_json(path)["policies"] == [restored, replica]


def test_sync_removes_record_for_already_manual_subscription(
    landing_zone: Path,
) -> None:
    """Clear a complete record when nothing needs to change in the spec."""
    policy = _policy(_subscription("ops", "a", "Manual"), record=["ops/a"])
    path = landing_zone / "state.json"
    _write_json(path, {"acm": True, "policies": [policy]})
    run, events = _run_sync(landing_zone)

    assert run.returncode == 0, run.stdout + run.stderr
    assert events == [
        *SYNC_PREFLIGHT,
        "restore-cli",
        "crd",
        "list",
        "patch",
        *SYNC_AFTER_RESTORE,
    ]
    restored = _read_json(path)["policies"][0]
    assert restored["spec"] == policy["spec"]
    assert ANNOTATION not in restored["metadata"]["annotations"]


@pytest.mark.parametrize(
    ("failure", "detail"),
    [
        ("auth", "Cannot authenticate"),
        ("crd", "forbidden in fixture"),
        ("list", "forbidden in fixture"),
        ("patch", "forbidden in fixture"),
        ("conflict", "resourceVersion test failed"),
        ("missing", "Subscriptions missing"),
        ("duplicate", "Duplicate Subscription"),
        ("invalid", f"Invalid {ANNOTATION}"),
    ],
)
def test_sync_restore_fails_closed(
    landing_zone: Path, failure: str, detail: str
) -> None:
    """Keep the record and block mirroring on invalid data and failed hub requests."""
    subscription = _subscription("ops", "a", "Automatic")
    objects = [subscription, subscription] if failure == "duplicate" else [subscription]
    policy = _policy(
        *objects, record=["ops/missing" if failure == "missing" else "ops/a"]
    )
    if failure == "invalid":
        policy["metadata"]["annotations"][ANNOTATION] = "invalid fixture record"
    path = landing_zone / "state.json"
    _write_json(path, {"acm": True, "policies": [policy], "failure": failure})
    run, events = _run_sync(landing_zone)

    assert run.returncode == 1, run.stdout + run.stderr
    assert detail in run.stdout
    assert "mirror" not in events
    after = _read_json(path)["policies"][0]
    assert after["spec"] == policy["spec"]
    assert (
        after["metadata"]["annotations"][ANNOTATION]
        == policy["metadata"]["annotations"][ANNOTATION]
    )
    if failure == "conflict":
        assert after["metadata"]["annotations"]["fixture.example/concurrent"] == "keep"


def _apply_change(policy: Document, change: Document) -> None:
    """Apply the restore fixture's field edits using JSON Pointer paths."""
    parent: Any = policy
    *nodes, key = change["path"].split("/")[1:]
    for node in nodes:
        parent = parent[int(node)] if isinstance(parent, list) else parent[node]
    key = key.replace("~1", "/")
    if change["op"] == "remove":
        del parent[key]
    elif change["op"] == "add":
        assert key in {ANNOTATION, "annotations"}
        parent[key] = change["value"]
    else:
        assert change["op"] == "replace"
        assert key == "installPlanApproval"
        assert {parent[key], change["value"]} == {"Automatic", "Manual"}
        parent[key] = change["value"]


def _fake_patch(root: Path, state: Document, args: list[str]) -> int:
    """Simulate an atomic root Policy patch and a concurrent resource change."""
    name, flag, namespace, patch_type, patch_flag, patch, output, output_type = args
    assert (flag, patch_type, patch_flag, output, output_type) == (
        "-n",
        "--type=json",
        "-p",
        "-o",
        "name",
    )
    policy = next(
        p
        for p in state["policies"]
        if (p["metadata"]["namespace"], p["metadata"]["name"]) == (namespace, name)
    )
    metadata = policy["metadata"]
    assert REPLICA_LABEL not in metadata.get("labels", {})
    revision, *changes = json.loads(patch)
    assert revision == {
        "op": "test",
        "path": "/metadata/resourceVersion",
        "value": metadata["resourceVersion"],
    }
    metadata["resourceVersion"] = str(int(metadata["resourceVersion"]) + 1)
    if state.get("failure") == "conflict":
        metadata["annotations"]["fixture.example/concurrent"] = "keep"
        _write_json(root / "state.json", state)
        sys.stderr.write("resourceVersion test failed\n")
        return 1
    for change in changes:
        _apply_change(policy, change)
    _write_json(root / "state.json", state)
    sys.stdout.write(f"{name}\n")
    return 0


def _oc_event(args: list[str]) -> str:
    """Recognize only the hub requests supported by this fixture."""
    match args:
        case ["whoami", "--request-timeout=10s"]:
            return "auth"
        case ["get", resource, *names, "-n", "openshift-keda", "-o", "json"]:
            return {
                (
                    "subscription.operators.coreos.com",
                    "openshift-custom-metrics-autoscaler-operator",
                ): "hub-subscription",
                ("clusterserviceversion.operators.coreos.com",): "hub-csvs",
                ("installplan.operators.coreos.com",): "hub-installplans",
            }[resource, *names]
        case [
            "--request-timeout=10s",
            "get",
            "crd",
            resource,
            "--ignore-not-found",
            "-o",
            "name",
        ]:
            assert resource == POLICY_RESOURCE
            return "crd"
        case [
            "--request-timeout=10s",
            "get",
            resource,
            name,
            "-n",
            namespace,
            "--ignore-not-found",
            "-o",
            "json",
        ]:
            assert (resource, namespace) == (POLICY_RESOURCE, POLICY_NAMESPACE)
            return f"get:{name}"
        case [
            "--request-timeout=10s",
            "get",
            resource,
            "-A",
            "-l",
            selector,
            "-o",
            "json",
        ]:
            assert (resource, selector) == (POLICY_RESOURCE, f"!{REPLICA_LABEL}")
            return "list"
        case ["--request-timeout=10s", "patch", resource, *_]:
            assert resource == POLICY_RESOURCE
            return "patch"
        case _:
            raise AssertionError(f"Unexpected fake oc invocation: {args}")


def _fake_oc(args: list[str]) -> int:
    """Serve only auth, the named CRD, and filtered Policy reads and patches."""
    root = Path(os.environ["FIXTURE_DIR"])
    assert os.environ["KUBECONFIG"] == str(root / "ocp-cluster/auth/kubeconfig")
    state = _read_json(root / "state.json")
    event = _oc_event(args)
    with (root / "events").open("a", encoding="utf-8") as events:
        events.write(f"{event}\n")
    if state.get("failure") == event:
        sys.stderr.write("forbidden in fixture\n")
        return 1
    if event == "hub-subscription":
        json.dump(
            {"spec": {"channel": _descriptor("cma")["operators"][0]["channel"]}},
            sys.stdout,
        )
    if event == "hub-csvs":
        operator = _descriptor("cma")["operators"][0]
        json.dump(
            {
                "items": [
                    {
                        "metadata": {
                            "name": f"{operator['name']}.v{operator['version']}"
                        },
                        "status": {"phase": "Succeeded"},
                    }
                ]
            },
            sys.stdout,
        )
    if event == "hub-installplans":
        json.dump({"items": []}, sys.stdout)
    if event == "crd" and state["acm"]:
        sys.stdout.write(
            f"customresourcedefinition.apiextensions.k8s.io/{POLICY_RESOURCE}\n"
        )
    if event == "list":
        json.dump({"items": state["policies"]}, sys.stdout)
    if event.startswith("get:"):
        policy = next(
            (
                p
                for p in state["policies"]
                if (p["metadata"]["namespace"], p["metadata"]["name"])
                == (POLICY_NAMESPACE, event[4:])
            ),
            None,
        )
        if policy is not None:
            json.dump(policy, sys.stdout)
    if event == "patch":
        return _fake_patch(root, state, args[3:])
    return 0


def _fixture_stage(root: Path, stage: str) -> int:
    """Log an inert operation and return the configured rejection, if any."""
    with (root / "events").open("a", encoding="utf-8") as events:
        events.write(f"{stage}\n")
    if _read_json(root / "state.json").get("failure") == stage:
        sys.stderr.write(f"{stage} rejected by fixture\n")
        return 1
    return 0


def _fake_enclave(args: list[str]) -> int:
    """Check the version and history invocations without touching the cluster."""
    root = Path(os.environ["FIXTURE_DIR"])
    assert Path.cwd() == root
    match args:
        case ["version", "show", "--working-dir", working_dir]:
            assert working_dir == str(root)
            return _fixture_stage(root, "version-show")
        case [
            "version",
            "check-upgrade",
            "--working-dir",
            working_dir,
            "--operation",
            ("sync" | "upgrade") as operation,
        ]:
            assert working_dir == str(root)
            assert os.environ["KUBECONFIG"] == str(root / "ocp-cluster/auth/kubeconfig")
            return _fixture_stage(root, f"check-upgrade:{operation}")
        case [
            "history",
            "record",
            "--working-dir",
            working_dir,
            "--op",
            "upgrade",
            "--details",
            details,
            "--mirrored-plugins",
            "",
            "--declared-plugins",
            plugins,
        ]:
            assert working_dir == str(root)
            assert os.environ["KUBECONFIG"] == str(root / "ocp-cluster/auth/kubeconfig")
            operation_details = json.loads(details)
            assert operation_details["mgmt_cluster"] is False
            assert isinstance(operation_details["operators"], bool)
            return _fixture_stage(root, f"history:{plugins}")
        case _:
            raise AssertionError(f"Unexpected fixture enclave invocation: {args}")


def _fake_sync_playbook(args: list[str]) -> int:
    """Accept only the sync playbook calls and record their relevant boundaries."""
    root = Path(os.environ["FIXTURE_DIR"])
    match args:
        case [
            "playbooks/record-operation.yaml",
            "-e",
            "fresh=false",
            "-e",
            "enclave_operation=sync",
        ]:
            return _fixture_stage(root, "history:sync")
        case [playbook, "-e", "fresh=false", "--tags", tag]:
            stage = {
                (
                    "playbooks/validation/validate-schema.yaml",
                    "validate-config",
                ): "validate-schema",
                (
                    "playbooks/01-prepare.yaml",
                    "download-control-binaries",
                ): "refresh-binaries",
                ("playbooks/06-day2.yaml", "acm-mch"): "configure-hub",
                ("playbooks/02-mirror.yaml", "mirror-registry"): "mirror",
                ("playbooks/06-day2.yaml", "quay-disconnected"): None,
                ("playbooks/06-day2.yaml", "release-signatures"): None,
                ("playbooks/01-prepare.yaml", "download-content"): None,
                ("playbooks/06-day2.yaml", "mce-asc"): None,
                ("playbooks/06-day2.yaml", "acm-cis"): None,
            }[playbook, tag]
            return 0 if stage is None else _fixture_stage(root, stage)
        case _:
            raise AssertionError(
                f"Unexpected fixture ansible-playbook invocation: {args}"
            )


def _fake_validate_config(args: list[str]) -> int:
    """Verify sync ran shell config validation with the expected options."""
    assert args == ["--skip-check-leftovers"]
    return _fixture_stage(Path(os.environ["FIXTURE_DIR"]), "validate-config")


if __name__ == "__main__":
    sys.exit(
        {
            "ansible-playbook": _fake_sync_playbook,
            "enclave": _fake_enclave,
            "oc": _fake_oc,
            "validate-config": _fake_validate_config,
        }[sys.argv[1]](sys.argv[2:])
    )
