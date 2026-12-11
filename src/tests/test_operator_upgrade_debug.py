"""Exercise operator diagnostics through the Click CLI and read-only oc calls."""

import json
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner, Result

from enclave.cli import cli


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Provide defaults and plugin descriptors from a temporary checkout."""
    (tmp_path / "defaults").mkdir()
    (tmp_path / "playbooks/common").mkdir(parents=True)
    (tmp_path / "playbooks/common/load-vars.yaml").touch()
    (tmp_path / "defaults/platforms.yaml").touch()
    (tmp_path / "defaults/operators.yaml").write_text(
        """
operators:
  - name: multicluster-engine
    version: 2.17.5
    namespace: multicluster-engine
    channel: stable-2.17
  - name: cincinnati-operator
    version: 5.0.3+build
    namespace: openshift-update-service
    csvNames: [update-service-operator, update-service-dependency]
""",
        encoding="utf-8",
    )
    manifests = {
        "lvms": """
operators:
  - name: lvms-operator
    version: 4.21.2
    namespace: openshift-storage
    channel: stable-4.21
""",
        "nvidia-gpu": """
installOperators: false
operators:
  - name: gpu-operator-certified
    version: 25.10.1
    channel: v25.10
""",
    }
    for name, manifest in manifests.items():
        directory = tmp_path / "plugins" / name
        directory.mkdir(parents=True)
        (directory / "plugin.yaml").write_text(manifest, encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def api(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Supply API snapshots from an oc stub that accepts only GET requests."""
    bin_dir = checkout / "bin"
    bin_dir.mkdir()
    oc = bin_dir / "oc"
    oc.write_text(
        f"""#!{sys.executable}
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit

assert sys.argv[1:3] == ["get", "--raw"]
path = urlsplit(sys.argv[3]).path
data = json.loads(Path("snapshot.json").read_text())
response = data.get(path.rsplit("/", 1)[-1], [])
if isinstance(response, str):
    sys.exit(response)
print(json.dumps({{"items": response}}))
""",
        encoding="utf-8",
    )
    oc.chmod(0o700)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("KUBECONFIG", str(checkout / "kubeconfig"))
    path = checkout / "snapshot.json"
    path.write_text("{}", encoding="utf-8")
    return path


def _run(name: str, *args: str) -> Result:
    return CliRunner().invoke(cli, ["debug", "operator-upgrade", name, *args])


@pytest.mark.parametrize("output", ["json", "yaml", "text"])
def test_channel_drift_and_old_plan(api: Path, output: str) -> None:
    """Channel drift with a resolver error is distinct from a pending target plan."""
    api.write_text(
        json.dumps({
            "subscriptions": [
                {
                    "metadata": {
                        "name": "multicluster-engine",
                        "managedFields": [
                            {
                                "manager": "multiclusterhub-operator",
                                "time": "2026-12-11T07:26:52Z",
                                "fieldsV1": {"f:spec": {"f:channel": {}}},
                            }
                        ],
                    },
                    "spec": {
                        "name": "multicluster-engine",
                        "channel": "stable-2.10",
                        "source": "redhat-index",
                        "sourceNamespace": "openshift-marketplace",
                    },
                    "status": {
                        "installedCSV": "multicluster-engine.v2.10.6",
                        "conditions": [
                            {
                                "type": "ResolutionFailed",
                                "status": "True",
                                "message": "no operators found in stable-2.10",
                            }
                        ],
                    },
                }
            ],
            "catalogsources": [
                {
                    "metadata": {"name": "redhat-index"},
                    "status": {"connectionState": {"lastObservedState": "READY"}},
                }
            ],
            "packagemanifests": [
                {
                    "status": {
                        "catalogSource": source,
                        "catalogSourceNamespace": "openshift-marketplace",
                        "channels": [{"name": channel, "currentCSV": csv}],
                    },
                }
                for source, channel, csv in (
                    ("redhat-index", "stable-2.17", "multicluster-engine.v2.17.5"),
                    ("redhat-index-old", "stable-2.10", "multicluster-engine.v2.10.6"),
                )
            ],
            "installplans": [
                {
                    "metadata": {"name": "install-old"},
                    "spec": {
                        "approved": True,
                        "clusterServiceVersionNames": ["multicluster-engine.v2.10.6"],
                    },
                    "status": {"phase": "Complete"},
                }
            ],
        }),
        encoding="utf-8",
    )
    # Exercise the implicit text default as well as the structured choices.
    args = () if output == "text" else ("--output", output)
    result = _run("multicluster-engine", *args)
    assert result.exit_code == 0, result.output
    assert not result.stderr
    if output == "text":
        assert "Finding: The Subscription channel is stable-2.10" in result.stdout
        assert "install-old  Complete  approved" in result.stdout
        assert "Target CSV multicluster-engine.v2.17.5: absent" in result.stdout
        return
    report = (
        json.loads(result.stdout) if output == "json" else yaml.safe_load(result.stdout)
    )
    assert report["desired_state"]["config"] == "defaults/operators.yaml"
    assert (
        report["subscription"]["channel_manager"]["manager"]
        == "multiclusterhub-operator"
    )
    assert {finding["code"] for finding in report["findings"]} == {
        "channel_mismatch",
        "live_channel_not_advertised",
        "resolution_failed",
        "target_plan_missing",
    }
    assert report["install_plans"][0]["target_csvs"] == []
    assert report["errors"] == {}


def test_plan_without_status(api: Path) -> None:
    """A brand-new plan is reported even if OLM has not written status."""
    target = "lvms-operator.v4.21.2"
    api.write_text(
        json.dumps({
            "installplans": [
                {
                    "metadata": {"name": "install-lvms"},
                    "spec": {"approved": False, "clusterServiceVersionNames": [target]},
                }
            ],
        }),
        encoding="utf-8",
    )
    result = _run("lvms-operator", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["desired_state"]["config"] == "plugins/lvms/plugin.yaml"
    assert report["install_plans"][0]["phase"] is None
    assert report["install_plans"][0]["assessment"] == "pending_status"
    assert report["install_plans"][0]["target_csvs"] == [target]
    codes = {finding["code"] for finding in report["findings"]}
    assert "install_plan_status_pending" in codes
    assert "target_plan_missing" not in codes


def test_multi_csv_aliases_and_plan_rejection(api: Path) -> None:
    """Every target and every CSV in a relevant plan affects the diagnosis."""
    api.write_text(
        json.dumps({
            "installplans": [
                {
                    "metadata": {"name": f"install-{name}"},
                    "spec": {"clusterServiceVersionNames": csvs},
                    "status": {"phase": "RequiresApproval"},
                }
                for name, csvs in (
                    ("eligible", ["update-service-operator.v5.0.3-build"]),
                    (
                        "dependency",
                        ["update-service-dependency.v5.0.3-build", "unknown.v1.0.0"],
                    ),
                    ("newer", ["update-service-dependency.v5.0.4"]),
                    (
                        "malformed",
                        ["update-service-operator.v5.0.3-build", "csv-without-version"],
                    ),
                    ("unrelated", ["unrelated.v1.0.0"]),
                )
            ],
            "clusterserviceversions": [
                {
                    "metadata": {"name": "update-service-operator.v5.0.3-build"},
                    "status": {"phase": "Succeeded", "reason": "InstallSucceeded"},
                }
            ],
        }),
        encoding="utf-8",
    )
    result = _run("cincinnati-operator", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["desired_state"]["target_csvs"] == [
        "update-service-dependency.v5.0.3-build",
        "update-service-operator.v5.0.3-build",
    ]
    assert [(csv["present"], csv["phase"]) for csv in report["csvs"]] == [
        (False, None),
        (True, "Succeeded"),
    ]
    assert {plan["name"]: plan["reason"] for plan in report["install_plans"]} == {
        "install-eligible": None,
        "install-dependency": "Unmanaged CSV: unknown.v1.0.0",
        "install-newer": "update-service-dependency.v5.0.4 is newer than target 5.0.3-build",
        "install-malformed": "Malformed CSV name: csv-without-version",
    }
    assert "install_plan_requires_approval" in {
        finding["code"] for finding in report["findings"]
    }


def test_query_failure_is_distinct_from_empty(api: Path) -> None:
    """A failed InstallPlan query preserves other evidence and records the error."""
    api.write_text(json.dumps({"installplans": "Forbidden"}), encoding="utf-8")
    result = _run("lvms-operator", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["install_plans"] is None
    assert report["errors"]["install_plans"] == {
        "code": "query_failed",
        "message": "Forbidden",
    }
    assert "target_plan_missing" not in {
        finding["code"] for finding in report["findings"]
    }
    api.write_text("{}", encoding="utf-8")
    result = _run("lvms-operator", "--output", "json")
    assert json.loads(result.stdout)["install_plans"] == []


@pytest.mark.usefixtures("api")
def test_no_cluster_evidence_returns_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even when oc is unavailable, stdout contains a parseable report."""
    monkeypatch.setenv("PATH", "")
    result = _run("lvms-operator", "--output", "json")
    assert result.exit_code == 1
    assert not result.stderr
    report = json.loads(result.stdout)
    assert set(report["errors"]) == {"subscription", "install_plans", "csvs"}
    assert report["desired_state"]["target_csvs"] == ["lvms-operator.v4.21.2"]


@pytest.mark.usefixtures("checkout")
def test_mirror_only_plugin_does_not_require_kubeconfig(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror-only entry can omit its namespace and still show its desired CSV."""
    monkeypatch.delenv("KUBECONFIG", raising=False)
    result = _run("gpu-operator-certified", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["desired_state"]["namespace"] is None
    assert report["desired_state"]["target_csvs"] == ["gpu-operator-certified.v25.10.1"]
    assert [finding["code"] for finding in report["findings"]] == [
        "plugin_install_disabled"
    ]


def test_ambiguous_operator_reports_config_sources(checkout: Path) -> None:
    """Duplicate configuration names fail before accessing the cluster."""
    builtin = checkout / "defaults/operators.yaml"
    plugin = checkout / "plugins/lvms/plugin.yaml"
    builtin.write_text(plugin.read_text(encoding="utf-8"), encoding="utf-8")
    result = _run("lvms-operator")
    assert result.exit_code == 1
    assert "ambiguous" in result.stderr
    assert "defaults/operators.yaml" in result.stderr
    assert "plugins/lvms/plugin.yaml" in result.stderr


def test_catalog_graph_uses_digest_and_preserves_other_evidence(api: Path) -> None:
    """The optional render targets the running digest and reads streamed JSON."""
    target = "lvms-operator.v4.21.2"
    image = f"mirror.example.test/redhat/lvms@sha256:{'1' * 64}"
    api.write_text(
        json.dumps({
            "subscriptions": [
                {
                    "metadata": {"name": "lvms-operator"},
                    "spec": {
                        "channel": "stable-4.20",
                        "source": "lvms",
                        "sourceNamespace": "openshift-marketplace",
                    },
                }
            ],
            "pods": [
                {
                    "metadata": {"name": "lvms-catalog"},
                    "status": {
                        "containerStatuses": [
                            {
                                "name": "registry-server",
                                "ready": True,
                                "imageID": f"docker-pullable://{image}",
                            }
                        ]
                    },
                }
            ],
            "clusterserviceversions": [
                {
                    "metadata": {"name": target},
                    "status": {"phase": "Succeeded"},
                }
            ],
        }),
        encoding="utf-8",
    )
    result = _run("lvms-operator", "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["csvs"][0]["phase"] == "Succeeded"
    assert "opm" in report["errors"]["catalog_graph"]["message"]

    opm = api.parent / "bin/opm"
    opm.write_text(
        f"""#!{sys.executable}
import json
import sys

assert sys.argv[1:] == ["render", "-o", "json", "--", {image!r}]
print(json.dumps({{"schema": "olm.package", "name": "lvms-operator"}}))
print(json.dumps({{
    "schema": "olm.channel",
    "package": "lvms-operator",
    "name": "stable-4.21",
    "entries": [{{
        "name": {target!r},
        "replaces": "lvms-operator.v4.21.1",
        "skips": ["lvms-operator.v4.20.0"],
        "skipRange": ">=4.20.0 <4.21.2",
    }}],
}}, indent=2))
""",
        encoding="utf-8",
    )
    opm.chmod(0o700)
    result = _run("lvms-operator", "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    graph = report["catalog_graph"]
    assert graph["channel"] == "stable-4.21"
    assert graph["target_csvs_in_channel"] == [target]
    assert graph["entries"][0]["skip_range"] == ">=4.20.0 <4.21.2"

    result = _run("lvms-operator", "--catalog-graph")
    assert result.exit_code == 0, result.output
    assert f"  Image: {image}" in result.stdout
    assert "skipRange=>=4.20.0 <4.21.2" in result.stdout

    opm.write_text(f"#!{sys.executable}\nprint('invalid JSON')\n", encoding="utf-8")
    result = _run("lvms-operator", "--catalog-graph")
    assert result.exit_code == 0, result.output
    assert "Collection errors" in result.stdout
    assert "catalog_graph: invalid JSON from opm" in result.stdout
