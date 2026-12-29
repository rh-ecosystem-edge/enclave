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
        "odf": """
operators:
  - name: odf-operator
    version: 4.22.9-rhodf
    namespace: openshift-storage
    channel: stable-4.22
    csvNames: [odf-operator, cephcsi-operator]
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
    """Invoke the operator-upgrade command with the supplied options."""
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
    api.write_text(
        json.dumps({"clusterserviceversions": "Forbidden"}), encoding="utf-8"
    )
    result = _run("lvms-operator", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["install_plans"] == []
    assert report["csvs"] is None
    assert "csvs" in report["errors"]
    assert "target_plan_missing" not in {
        finding["code"] for finding in report["findings"]
    }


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


def test_primary_csv_alias_uses_configured_package(api: Path) -> None:
    """A starting CSV with a different name still uses its configured package."""
    api.write_text(
        json.dumps({
            "subscriptions": [
                {
                    "metadata": {"name": "cincinnati-operator"},
                    "spec": {
                        "name": "cincinnati-operator",
                        "source": "core",
                        "sourceNamespace": "openshift-marketplace",
                    },
                }
            ]
        }),
        encoding="utf-8",
    )
    result = _run("update-service-operator", "--output", "json")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["desired_state"]["target_csvs"] == [
        "update-service-operator.v5.0.3-build"
    ]
    assert report["catalog"]["package"] == "cincinnati-operator"


@pytest.fixture
def graph_api(api: Path) -> tuple[Path, str, str]:
    """Provide a running LVMS catalog and its target CSV."""
    target = "lvms-operator.v4.21.2"
    image = f"mirror.example.test:8443/redhat/lvms@sha256:{'1' * 64}"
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
    return api, target, image


def _write_graph_config(config: Path, work: Path, domain: str = "example.test") -> None:
    """Write a minimal global config with a working directory and base domain."""
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(f"workingDir: {work}\nbaseDomain: {domain}\n", encoding="utf-8")


@pytest.fixture
def mirror_credentials() -> dict[str, dict[str, str]]:
    """Provide credentials for the mirror and an unrelated registry."""
    return {
        "mirror.example.test:8443": {"auth": "bWlycm9yOnBhc3M="},
        "external.example.test": {"auth": "b3RoZXI6cGFzcw=="},
    }


def _write_registry_files(
    work: Path, credentials: dict[str, dict[str, str]]
) -> tuple[Path, Path]:
    """Create an empty mirror CA file and a pull secret with fixture credentials."""
    ca = work / "data/quay-rootCA/rootCA.pem"
    ca.parent.mkdir(parents=True)
    ca.touch()
    auth = work / "config/pull-secret.internal.json"
    auth.parent.mkdir()
    auth.write_text(json.dumps({"auths": credentials}), encoding="utf-8")
    return ca, auth


def test_catalog_graph_uses_digest_and_preserves_other_evidence(
    graph_api: tuple[Path, str, str],
    mirror_credentials: dict[str, dict[str, str]],
) -> None:
    """The optional render targets the running digest and reads streamed JSON."""
    api, target, image = graph_api
    work = api.parent / "work"
    _write_graph_config(api.parent / "config/global.yaml", work)
    _write_registry_files(work, mirror_credentials)
    result = _run("lvms-operator", "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["csvs"][0]["phase"] == "Succeeded"
    assert "opm" in report["errors"]["catalog_graph"]["message"]

    opm = work / "bin/opm"
    opm.parent.mkdir()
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


@pytest.mark.parametrize("dependency_subscribed", [False, True])
def test_catalog_graph_for_odf_dependency(
    graph_api: tuple[Path, str, str],
    mirror_credentials: dict[str, dict[str, str]],
    dependency_subscribed: bool,
) -> None:
    """Inspect the dependency graph and assess plans against the full ODF pin."""
    api, _, _ = graph_api
    checkout = api.parent
    work = checkout / "work"
    _write_graph_config(checkout / "config/global.yaml", work)
    _write_registry_files(work, mirror_credentials)

    package = "cephcsi-operator"
    target = f"{package}.v4.22.9-rhodf"
    installed = f"{package}.v4.21.18-rhodf"
    source = "odf-legacy" if dependency_subscribed else "odf"
    snapshot = json.loads(api.read_text(encoding="utf-8"))
    snapshot["subscriptions"] = [
        {
            "metadata": {"name": "odf-operator"},
            "spec": {
                "name": "odf-operator",
                "channel": "stable-4.22",
                "source": "odf",
                "sourceNamespace": "openshift-marketplace",
            },
            "status": {"installedCSV": "odf-operator.v4.21.18-rhodf"},
        }
    ]
    if dependency_subscribed:
        snapshot["subscriptions"].append({
            "metadata": {"name": "cephcsi-operator-stable-4.21-odf-legacy"},
            "spec": {
                "name": package,
                "channel": "stable-4.21",
                "source": source,
                "sourceNamespace": "openshift-marketplace",
            },
            "status": {"installedCSV": installed},
        })
    snapshot["installplans"] = [
        {
            "metadata": {"name": "install-odf"},
            "spec": {
                "clusterServiceVersionNames": ["odf-operator.v4.22.9-rhodf", target]
            },
            "status": {"phase": "RequiresApproval"},
        }
    ]
    api.write_text(json.dumps(snapshot), encoding="utf-8")

    channel = {
        "schema": "olm.channel",
        "package": package,
        "name": "stable-4.22",
        "entries": [{"name": target}],
    }
    opm = checkout / "bin/opm"
    opm.write_text(
        f"#!{sys.executable}\nprint({json.dumps(channel)!r})\n", encoding="utf-8"
    )
    opm.chmod(0o700)

    result = _run(package, "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["errors"] == {}
    assert report["desired_state"]["configured_operator"] == "odf-operator"
    assert report["desired_state"]["target_csvs"] == [target]
    assert report["catalog"]["name"] == source
    assert report["catalog_graph"]["package"] == package
    assert report["catalog_graph"]["target_csvs_in_channel"] == [target]
    assert report["install_plans"][0]["assessment"] == "eligible"
    codes = {finding["code"] for finding in report["findings"]}
    assert "subscription_missing" not in codes
    assert ("catalog_upgrade_path_missing" in codes) == dependency_subscribed


@pytest.mark.parametrize("edge", ["missing", "intermediate", "skip_range"])
def test_catalog_graph_reports_a_missing_upgrade_path(
    graph_api: tuple[Path, str, str],
    mirror_credentials: dict[str, dict[str, str]],
    edge: str,
) -> None:
    """Distinguish an unreachable target from bundles with a possible path."""
    api, installed, _ = graph_api
    checkout = api.parent
    work = checkout / "work"
    _write_graph_config(checkout / "config/global.yaml", work)
    _write_registry_files(work, mirror_credentials)
    plugin = checkout / "plugins/lvms/plugin.yaml"
    plugin.write_text(
        """
operators:
  - name: lvms-operator
    version: 4.22.0
    namespace: openshift-storage
    channel: stable-4.22
""",
        encoding="utf-8",
    )
    snapshot = json.loads(api.read_text(encoding="utf-8"))
    snapshot["subscriptions"][0]["spec"]["channel"] = "stable-4.22"
    snapshot["subscriptions"][0]["status"] = {"installedCSV": installed}
    api.write_text(json.dumps(snapshot), encoding="utf-8")

    target = "lvms-operator.v4.22.0"
    intermediate = "lvms-operator.v4.22.0-rc.1"
    entries: list[dict[str, str | list[str]]] = [{"name": target}]
    if edge == "intermediate":
        entries = [
            {"name": target, "replaces": intermediate},
            {"name": intermediate, "skips": [installed]},
        ]
    if edge == "skip_range":
        entries = [{"name": target, "skipRange": ">=4.21.0 <4.22.0"}]
    channel = {
        "schema": "olm.channel",
        "package": "lvms-operator",
        "name": "stable-4.22",
        "entries": entries,
    }
    opm = checkout / "bin/opm"
    opm.write_text(
        f"#!{sys.executable}\nprint({json.dumps(channel)!r})\n", encoding="utf-8"
    )
    opm.chmod(0o700)

    result = _run("lvms-operator", "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    findings = {item["code"]: item["message"] for item in report["findings"]}
    assert report["errors"] == {}
    assert "target_plan_missing" in findings
    if edge == "missing":
        assert findings["catalog_upgrade_path_missing"] == (
            f"Target {target} is in the catalog, but channel stable-4.22 "
            f"has no upgrade path from installed CSV {installed}."
        )
    else:
        assert "catalog_upgrade_path_missing" not in findings


@pytest.mark.parametrize(
    ("override", "domain"),
    [(False, "example.test"), (True, "example.test"), (True, "EXAMPLE.TEST")],
)
def test_catalog_graph_uses_working_dir_registry_files(
    graph_api: tuple[Path, str, str],
    mirror_credentials: dict[str, dict[str, str]],
    override: bool,
    domain: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve the configured workingDir and isolate registry credentials to opm."""
    api, _, _ = graph_api
    checkout = api.parent
    work = checkout / "default-work"
    _write_graph_config(checkout / "config/global.yaml", work)
    args: tuple[str, ...] = ()
    if override:
        config = checkout / "custom.yaml"
        work = checkout / "override-work"
        _write_graph_config(config, work, domain)
        args = ("--config", str(config))

    mirror_auth = mirror_credentials.pop("mirror.example.test:8443")
    mirror_credentials[f"mirror.{domain}:8443"] = mirror_auth
    ca, auth = _write_registry_files(work, mirror_credentials)
    docker_config = checkout / "host-docker"
    monkeypatch.setenv("DOCKER_CONFIG", str(docker_config))
    opm = checkout / "bin/opm"
    opm.write_text(
        f"""#!{sys.executable}
import json
import os
from pathlib import Path

directory = Path(os.environ["DOCKER_CONFIG"])
auth = directory / "config.json"
assert os.environ["SSL_CERT_FILE"] == {str(ca)!r}
assert os.environ["REGISTRY_AUTH_FILE"] == str(auth)
assert json.loads(auth.read_text()) == {{"auths": {{"mirror.example.test:8443": {mirror_auth!r}}}}}
assert auth.stat().st_mode & 0o077 == 0
assert directory.stat().st_mode & 0o077 == 0
Path("opm-config-path").write_text(str(directory))
print(json.dumps({{
    "schema": "olm.channel",
    "package": "lvms-operator",
    "name": "stable-4.21",
    "entries": [],
}}))
""",
        encoding="utf-8",
    )
    opm.chmod(0o700)

    result = _run("lvms-operator", "--output", "json", "--catalog-graph", *args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["catalog_graph"]["channel_present"]
    assert not report["errors"]
    temporary_config = Path((checkout / "opm-config-path").read_text(encoding="utf-8"))
    assert not temporary_config.exists()
    assert not docker_config.exists()
    assert json.loads(auth.read_text(encoding="utf-8")) == {"auths": mirror_credentials}


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("no_config", "Pass --config"),
        ("wrong_host", "does not match the Enclave mirror"),
        ("wrong_port", "does not match the Enclave mirror"),
        ("no_ca", "Mirror CA not found"),
        ("no_internal_auth_file", "pull-secret.internal.json"),
        ("no_mirror_auth", "No mirror credentials for mirror.example.test:8443"),
    ],
)
def test_catalog_graph_does_not_pull_without_trusted_registry_access(
    graph_api: tuple[Path, str, str],
    mirror_credentials: dict[str, dict[str, str]],
    case: str,
    message: str,
) -> None:
    """Refuse to invoke opm when the registry or its credentials cannot be verified."""
    api, target, image = graph_api
    checkout = api.parent
    work = checkout / "work"
    if case != "no_config":
        _write_graph_config(checkout / "config/global.yaml", work)
    if case == "no_mirror_auth":
        mirror_credentials.pop("mirror.example.test:8443")
    ca, auth = _write_registry_files(work, mirror_credentials)
    if case == "no_ca":
        ca.unlink()
    if case == "no_internal_auth_file":
        auth.rename(auth.with_name("pull-secret.json"))
    if case in {"wrong_host", "wrong_port"}:
        host = (
            "external.example.test:8443"
            if case == "wrong_host"
            else "mirror.example.test:443"
        )
        wrong_image = f"{host}/{image.split('/', 1)[1]}"
        api.write_text(
            api.read_text(encoding="utf-8").replace(image, wrong_image),
            encoding="utf-8",
        )

    opm = checkout / "bin/opm"
    opm.write_text(
        f"#!{sys.executable}\nfrom pathlib import Path\nPath('opm-ran').touch()\n",
        encoding="utf-8",
    )
    opm.chmod(0o700)
    result = _run("lvms-operator", "--output", "json", "--catalog-graph")
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["csvs"][0]["name"] == target
    assert report["catalog_graph"] is None
    assert message in report["errors"]["catalog_graph"]["message"]
    assert not (checkout / "opm-ran").exists()


def test_invalid_global_config_only_affects_graph(
    graph_api: tuple[Path, str, str],
) -> None:
    """Keep cluster evidence available without exposing malformed config contents."""
    api, _, _ = graph_api
    config = api.parent / "malformed.yaml"
    config.write_text("pullSecret: [secret-value\n", encoding="utf-8")
    args = ("--output", "json", "--config", str(config))
    result = _run("lvms-operator", *args)
    assert result.exit_code == 0, result.output
    assert not json.loads(result.stdout)["errors"]
    result = _run("lvms-operator", "--catalog-graph", *args)
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["csvs"][0]["phase"] == "Succeeded"
    assert "Cannot parse" in report["errors"]["catalog_graph"]["message"]
    assert "secret-value" not in result.stdout


def test_catalog_graph_rejects_relative_working_dir(
    graph_api: tuple[Path, str, str],
) -> None:
    """Registry files cannot depend on the CLI's launch directory."""
    api, _, _ = graph_api
    config = api.parent / "relative.yaml"
    config.write_text(
        "workingDir: relative/work\nbaseDomain: example.test\n", encoding="utf-8"
    )
    result = _run(
        "lvms-operator", "--catalog-graph", "--config", str(config), "--output", "json"
    )
    assert result.exit_code == 0, result.output
    report = json.loads(result.stdout)
    assert report["csvs"][0]["phase"] == "Succeeded"
    assert (
        "workingDir must be an absolute path"
        in report["errors"]["catalog_graph"]["message"]
    )
