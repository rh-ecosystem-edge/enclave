"""Exercise sync startup through the real Enclave CLI and an inert hub client."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest

REPO = Path(__file__).resolve().parents[2]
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
    _executable(
        fixture_bin / "python", 'printf \'{"workingDir":"%s"}\\n\' "$FIXTURE_DIR"'
    )
    _executable(fixture_bin / "sudo", 'echo setup-env >> "$FIXTURE_DIR/events"')
    _executable(
        tmp_path / "setup_ansible.sh", 'echo setup-cli >> "$FIXTURE_DIR/events"'
    )
    _executable(tmp_path / "validations.sh", ":")
    _executable(fixture_bin / "oc", 'exec "$FIXTURE_PYTHON" "$FIXTURE_CLIENT" "$@"')
    _executable(
        fixture_bin / "enclave",
        'if [[ "$*" == "reconcile sync-operator-approvals" ]]; then\n'
        '    echo restore-cli >> "$FIXTURE_DIR/events"\n'
        '    exec "$FIXTURE_PYTHON" -m enclave.cli "$@"\n'
        "fi\n"
        '[[ "$*" == "version show --working-dir $FIXTURE_DIR" ]]',
    )
    _executable(
        fixture_bin / "ansible-playbook",
        'if [[ "$*" == "playbooks/02-mirror.yaml -e fresh=false --tags mirror-registry" ]]; then\n'
        '    echo mirror >> "$FIXTURE_DIR/events"\n'
        "fi",
    )
    return tmp_path


def _run_sync(root: Path) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """Run the isolated sync entry point with its real restore subcommand."""
    events = root / "events"
    events.write_text("", encoding="utf-8")
    run = subprocess.run(
        [str(root / "bin/bash"), "./sync.sh"],
        cwd=root,
        env={
            "HOME": str(Path.home()),
            "PATH": str(root / "bin"),
            "PYTHONPATH": str(REPO / "src"),
            "FIXTURE_DIR": str(root),
            "FIXTURE_PYTHON": sys.executable,
            "FIXTURE_CLIENT": str(Path(__file__).resolve()),
        },
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return run, events.read_text(encoding="utf-8").splitlines()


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
    assert events == ["auth", "setup-env", "setup-cli", "restore-cli", *probe, "mirror"]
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
        "auth",
        "setup-env",
        "setup-cli",
        "restore-cli",
        "crd",
        "list",
        "patch",
        "mirror",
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
    assert events[-1] == "mirror"
    assert "patch" not in events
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
    assert events[-2:] == ["patch", "mirror"]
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
    else:
        assert change["op"] == "replace"
        assert key == "installPlanApproval"
        assert parent[key] == "Automatic"
        assert change["value"] == "Manual"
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


def _fake_oc(args: list[str]) -> int:
    """Serve only auth, the named CRD, and filtered Policy reads and patches."""
    root = Path(os.environ["FIXTURE_DIR"])
    assert os.environ["KUBECONFIG"] == str(root / "ocp-cluster/auth/kubeconfig")
    state = _read_json(root / "state.json")
    match args:
        case ["whoami", "--request-timeout=10s"]:
            event = "auth"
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
            event = "crd"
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
            event = "list"
        case ["--request-timeout=10s", "patch", resource, *_]:
            assert resource == POLICY_RESOURCE
            event = "patch"
        case _:
            raise AssertionError(f"Unexpected fake oc invocation: {args}")
    with (root / "events").open("a", encoding="utf-8") as events:
        events.write(f"{event}\n")
    if state.get("failure") == event:
        sys.stderr.write("forbidden in fixture\n")
        return 1
    if event == "crd" and state["acm"]:
        sys.stdout.write(
            f"customresourcedefinition.apiextensions.k8s.io/{POLICY_RESOURCE}\n"
        )
    if event == "list":
        json.dump({"items": state["policies"]}, sys.stdout)
    if event == "patch":
        return _fake_patch(root, state, args[3:])
    return 0


if __name__ == "__main__":
    sys.exit(_fake_oc(sys.argv[1:]))
