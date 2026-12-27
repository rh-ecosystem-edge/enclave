"""Exercise the Clair addon's Ansible export with a fake oc and inert CLI bytes.

Run with pytest and ansible-playbook on PATH. The test stops before the web
root copy and in-pod import, so it needs no cluster or elevated permissions.
"""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

DEPLOY_TASKS = (
    Path(__file__).resolve().parents[2] / "plugins/clair-import/tasks/deploy.yaml"
)

STUB_OC = """#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
test "$KUBECONFIG" = "$PWD/ocp-cluster/auth/kubeconfig"
mode=$(cat mode)
case "$*" in
    '-n quay-enterprise rollout status deployment/registry-clair-app --timeout=60s')
        printf 'rollout\\n' >> rollout-attempts
        if [ "$mode" = unready ] || { [ "$mode" = retry ] && [ "$(wc -l < rollout-attempts)" -eq 1 ]; }; then
            exit 1
        fi
        ;;
    '-n quay-enterprise exec deployment/registry-clair-app -c clair-app -- cat /usr/bin/clairctl')
        printf 'copy\\n' >> copy-attempts
        if [ "$(wc -l < copy-attempts)" -eq 1 ] || [ "$mode" = failure ]; then
            printf 'partial\\000'
            exit 1
        fi
        if [ "$mode" = retry ] || [ "$mode" = export-failure ]; then
            cat fixture-cli
        fi
        ;;
    *) exit 99 ;;
esac
"""

STUB_CLAIRCTL = (
    b"#!/bin/sh\n"
    b"set -eu\n"
    b'test "$1" = --config\n'
    b'test -s "$2"\n'
    b'test "$3" = export-updaters\n'
    b'test "$(stat -c %a "$(dirname "$0")")" = 700\n'
    b'test "$(stat -c %a "$0")" = 700\n'
    b'cp "$0" "$4"\n'
    b"exit 0\n"
    b"# fixture-only payload:\x00\xff\r\n"
)


@pytest.mark.parametrize(
    ("mode", "rollout_attempts", "copy_attempts"),
    [
        ("retry", 2, 2),
        ("failure", 1, 4),
        ("empty", 1, 4),
        ("unready", 4, 0),
        ("export-failure", 1, 2),
    ],
)
def test_clair_export_stages_fresh_binary(
    tmp_path: Path, mode: str, rollout_attempts: int, copy_attempts: int
) -> None:
    """Retry transient errors and clean up after copy or export failures."""
    working_dir = tmp_path / "landing zone"
    bin_dir = working_dir / "bin"
    bin_dir.mkdir(parents=True)
    oc = bin_dir / "oc"
    oc.write_text(STUB_OC, encoding="utf-8")
    oc.chmod(0o700)
    (working_dir / "mode").write_text(mode, encoding="utf-8")
    fixture = (
        STUB_CLAIRCTL.replace(b'cp "$0" "$4"', b"exit 42")
        if mode == "export-failure"
        else STUB_CLAIRCTL
    )
    (working_dir / "fixture-cli").write_bytes(fixture)
    legacy_cli = bin_dir / "clairctl"
    legacy_cli.write_bytes(b"#!/bin/sh\nexit 77\n")
    legacy_cli.chmod(0o700)

    tasks = yaml.safe_load(DEPLOY_TASKS.read_text(encoding="utf-8"))
    export_block = next(task for task in tasks if "block" in task)
    for task in export_block["block"]:
        if "delay" in task:
            task["delay"] = 0
    playbook = tmp_path / "export.yaml"
    playbook.write_text(
        yaml.safe_dump([
            {
                "hosts": "localhost",
                "connection": "local",
                "gather_facts": False,
                "vars": {"workingDir": str(working_dir)},
                "environment": {
                    "KUBECONFIG": "{{ workingDir }}/ocp-cluster/auth/kubeconfig",
                },
                "tasks": tasks[: tasks.index(export_block) + 1],
            },
        ]),
        encoding="utf-8",
    )

    ansible_config = tmp_path / "ansible.cfg"
    ansible_config.write_text("[defaults]\n", encoding="utf-8")
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "-v", str(playbook)],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "ANSIBLE_CONFIG": str(ansible_config),
            "ANSIBLE_NOCOLOR": "1",
        },
        capture_output=True,
        check=False,
        timeout=90,
    )
    output = result.stdout.decode(errors="replace") + result.stderr.decode(
        errors="replace"
    )
    assert "fixture-only payload" not in output
    for operation, count in [("rollout", rollout_attempts), ("copy", copy_attempts)]:
        attempts = working_dir / f"{operation}-attempts"
        if count:
            assert attempts.is_file(), output
            assert (
                attempts.read_text(encoding="utf-8").splitlines() == [operation] * count
            )
        else:
            assert not attempts.exists(), output
    archive = working_dir / "data/clair/updates.json.gz"
    if mode == "retry":
        assert result.returncode == 0, output
        assert archive.read_bytes() == STUB_CLAIRCTL
    else:
        assert result.returncode == 2, output
        if mode == "export-failure":
            assert "Export vulnerability data on Landing Zone" in output
            assert '"rc": 42' in output
        else:
            assert "Export vulnerability data on Landing Zone" not in output
        assert not archive.exists()
    if mode == "empty":
        assert "The Clair app returned an empty clairctl binary." in output
    assert legacy_cli.read_bytes() == b"#!/bin/sh\nexit 77\n"
    assert not list(working_dir.glob("clairctl-*"))
