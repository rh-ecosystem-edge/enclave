"""Tests for selecting and validating unit metadata in an external registry."""

import io
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from click.testing import CliRunner
from pytest_mock import MockerFixture

from enclave.tools import validate_units as vu
from enclave.tools.cli import cli
from enclave.tools.cluster_resources import ENDPOINT_PLACEHOLDER
from enclave.tools.image_presence import PresenceResult, pull_location
from enclave.tools.validate_units import Registry, Runner, UnitOutcome

ENDPOINT = "reg.example.com:8443/enclave"
DIGEST = "sha256:" + "e" * 64
LAYER_DIGEST = "sha256:" + "f" * 64


def _idms(source: str, mirror: str) -> str:
    return yaml.safe_dump({
        "kind": "ImageDigestMirrorSet",
        "metadata": {"name": "idms-operator-0"},
        "spec": {"imageDigestMirrors": [{"source": source, "mirrors": [mirror]}]},
    })


def _layer(files: dict[str, str]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for name, content in files.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return raw.getvalue()


class FakeRunner(Runner):
    """Serve metadata images and tool outputs from memory."""

    def __init__(self, metadata: dict[str, dict[str, dict[str, Any]]]) -> None:
        """Keep ``metadata[unit][tag] = meta`` (cluster resources under "files")."""
        super().__init__(Registry(endpoint=ENDPOINT, authfile="auth.json"))
        self.metadata = metadata
        self.missing: set[str] = set()
        self.release_components: list[str] = []
        self.mapping_sources: list[str] = []
        self.graph_present = True

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        """Answer skopeo, oc-mirror and oc commands."""
        if command[1] == "list-tags":
            unit = command[-1].rsplit("/", 1)[-1]
            if unit not in self.metadata:
                return subprocess.CompletedProcess(command, 1, "", "not found")
            tags = sorted(self.metadata[unit])
            return subprocess.CompletedProcess(
                command, 0, json.dumps({"Tags": tags}), ""
            )
        if command[1] == "copy":
            ref = command[-2].removeprefix("docker://")
            unit, tag = ref.rsplit("/", 1)[-1].split(":")
            meta = self.metadata[unit][tag]
            if meta.get("broken"):
                return subprocess.CompletedProcess(command, 1, "", "denied")
            target = Path(command[-1].removeprefix("dir:"))
            target.mkdir(parents=True)
            files = {
                f"cluster-resources/{k}": v for k, v in meta.get("files", {}).items()
            }
            files["meta.json"] = json.dumps({
                k: v for k, v in meta.items() if k != "files"
            })
            (target / LAYER_DIGEST.removeprefix("sha256:")).write_bytes(_layer(files))
            (target / "manifest.json").write_text(
                json.dumps({"layers": [{"digest": LAYER_DIGEST}]})
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if "--dry-run" in command:
            workspace = Path(
                command[command.index("--workspace") + 1].removeprefix("file://")
            )
            mapping = workspace / "working-dir" / "dry-run" / "mapping.txt"
            mapping.parent.mkdir(parents=True)
            mapping.write_text(
                "".join(f"docker://{s}=docker://dest\n" for s in self.mapping_sources)
            )
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[1:4] == ["adm", "release", "info"]:
            info = {
                "references": {
                    "spec": {
                        "tags": [{"from": {"name": c}} for c in self.release_components]
                    }
                }
            }
            return subprocess.CompletedProcess(command, 0, json.dumps(info), "")
        raise AssertionError(f"unexpected command {command}")

    def manifest_exists(self, location: str) -> bool:
        """Report the graph image."""
        return self.graph_present and location.endswith(DIGEST)

    def check_presence(
        self, references: list[str], rules_files: list[Path]
    ) -> PresenceResult:
        """Use the real mapping, with ``missing`` images absent."""
        rules = vu.load_mirror_rules(rules_files)
        result = PresenceResult()
        for reference in references:
            location = pull_location(reference, rules)
            if location is None:
                result.unmapped.append(reference)
            elif reference in self.missing:
                result.missing.append(reference)
            else:
                result.present.append(reference)
        return result


def _image_meta(key: str, built_at: str, images: list[str]) -> dict[str, Any]:
    return {
        "format_version": 1,
        "unit": "images-core",
        "key": key,
        "built_at": built_at,
        "imageset": {"mirror": {"additionalImages": [{"name": i} for i in images]}},
        "files": {
            "itms-oc-mirror.yaml": yaml.safe_dump({
                "kind": "ImageTagMirrorSet",
                "metadata": {"name": "itms-generic-0"},
                "spec": {
                    "imageTagMirrors": [
                        {
                            "source": "registry.redhat.io/ubi8",
                            "mirrors": [f"{ENDPOINT_PLACEHOLDER}/ubi8"],
                        }
                    ]
                },
            })
        },
    }


UNIT = {"name": "images-core", "kind": "images", "key": "k1"}


def test_exact_key_selected(tmp_path: Path) -> None:
    """The exact key is checked first and selected when valid."""
    runner = FakeRunner({
        "images-core": {
            "k0": _image_meta(
                "k0", "2026-11-30T10:00:00Z", ["registry.redhat.io/ubi8/ubi:latest"]
            ),
            "k1": _image_meta(
                "k1", "2026-11-01T10:00:00Z", ["registry.redhat.io/ubi8/ubi:latest"]
            ),
        }
    })
    outcome = vu.validate_unit(runner, UNIT, tmp_path)
    assert outcome.ok
    assert outcome.selected_key == "k1"
    assert outcome.to_dict()["exact"] is True
    assert Path(outcome.directory or "").joinpath("meta.json").is_file()


def test_newest_valid_other_key_selected(tmp_path: Path) -> None:
    """Without the exact key, the newest valid candidate is selected."""
    runner = FakeRunner({
        "images-core": {
            "old": _image_meta(
                "old", "2026-10-01T00:00:00Z", ["registry.redhat.io/ubi8/ubi:latest"]
            ),
            "new": _image_meta(
                "new", "2026-11-01T00:00:00Z", ["registry.redhat.io/ubi8/ubi:9"]
            ),
            "broken": {"broken": True},
        }
    })
    runner.missing = {"registry.redhat.io/ubi8/ubi:9"}
    outcome = vu.validate_unit(runner, UNIT, tmp_path)
    assert outcome.selected_key == "old"
    assert "1 images not available" in outcome.rejected["new"]
    assert "unreadable metadata" in outcome.rejected["broken"]
    assert outcome.to_dict()["exact"] is False


def test_unmapped_image_rejected(tmp_path: Path) -> None:
    """A candidate whose mirror sets do not map an image is rejected."""
    runner = FakeRunner({
        "images-core": {"k1": _image_meta("k1", "t", ["quay.io/other/image:1"])}
    })
    outcome = vu.validate_unit(runner, UNIT, tmp_path)
    assert not outcome.ok
    assert "unmapped quay.io/other/image:1" in outcome.rejected["k1"]


def test_no_metadata(tmp_path: Path) -> None:
    """A unit with no metadata in the registry fails."""
    outcome = vu.validate_unit(FakeRunner({}), UNIT, tmp_path)
    assert not outcome.ok
    assert outcome.rejected == {}


def _catalog_meta() -> dict[str, Any]:
    return {
        "format_version": 1,
        "unit": "catalog-lvms",
        "key": "c1",
        "built_at": "t",
        "catalog": {
            "target_catalog": "redhat/redhat-operator-index-lvms",
            "digest": DIGEST,
            "source_tag": "v4.21",
        },
        "imageset": {
            "kind": "ImageSetConfiguration",
            "mirror": {
                "operators": [
                    {
                        "catalog": "registry.redhat.io/redhat/redhat-operator-index:v4.21",
                        "packages": [],
                    }
                ]
            },
        },
        "files": {
            "idms-oc-mirror.yaml": _idms(
                "registry.redhat.io/lvms4", f"{ENDPOINT_PLACEHOLDER}/lvms4"
            )
        },
    }


def test_catalog_unit(tmp_path: Path) -> None:
    """Catalog units are resolved with a dry-run against the recorded catalog."""
    runner = FakeRunner({"catalog-lvms": {"c1": _catalog_meta()}})
    runner.mapping_sources = [f"registry.redhat.io/lvms4/op@{DIGEST}"]
    outcome = vu.validate_unit(
        runner, {"name": "catalog-lvms", "kind": "catalog", "key": "c1"}, tmp_path
    )
    assert outcome.ok
    imageset = yaml.safe_load(
        (tmp_path / "catalog-lvms" / "c1.check" / "imageset.yaml").read_text()
    )
    entry = imageset["mirror"]["operators"][0]
    assert entry["catalog"] == f"{ENDPOINT}/redhat/redhat-operator-index-lvms@{DIGEST}"
    assert entry["targetTag"] == "c1"


def _ocp_meta() -> dict[str, Any]:
    return {
        "format_version": 1,
        "unit": "ocp-4.21.32",
        "key": "o1",
        "built_at": "t",
        "imageset": {"mirror": {"platform": {}}},
        "release": {"version": "4.21.32", "digest": DIGEST},
        "graph_image_digest": DIGEST,
        "files": {
            "idms-oc-mirror.yaml": _idms(
                "quay.io/openshift-release-dev", f"{ENDPOINT_PLACEHOLDER}/openshift"
            )
        },
    }


def test_ocp_unit(tmp_path: Path) -> None:
    """OCP units are resolved from the release digest, graph image included."""
    runner = FakeRunner({"ocp-4.21.32": {"o1": _ocp_meta()}})
    runner.release_components = [
        f"quay.io/openshift-release-dev/ocp-v4.0-art-dev@{DIGEST}"
    ]
    unit = {"name": "ocp-4.21.32", "kind": "ocp", "key": "o1"}
    assert vu.validate_unit(runner, unit, tmp_path).ok
    idms = yaml.safe_load(
        (tmp_path / "ocp-4.21.32" / "o1.check" / "idms.yaml").read_text()
    )
    entry = idms["spec"]["imageDigestMirrors"][0]
    assert entry["mirrorSourcePolicy"] == "NeverContactSource"
    assert entry["mirrors"] == [f"{ENDPOINT}/openshift"]

    runner.graph_present = False
    outcome = vu.validate_unit(runner, unit, tmp_path / "again")
    assert outcome.rejected["o1"] == "graph image missing"


def test_resolve_failures_reject(tmp_path: Path) -> None:
    """A failing resolution rejects the candidate with the reason."""
    runner = FakeRunner({"ocp-4.21.32": {"o1": _ocp_meta()}})
    original = runner.run

    def failing(command: list[str]) -> subprocess.CompletedProcess[str]:
        if command[1:4] == ["adm", "release", "info"] or "--dry-run" in command:
            return subprocess.CompletedProcess(command, 1, "", "boom")
        return original(command)

    runner.run = failing  # type: ignore[method-assign]
    outcome = vu.validate_unit(
        runner, {"name": "ocp-4.21.32", "kind": "ocp", "key": "o1"}, tmp_path
    )
    assert "oc adm release info failed: boom" in outcome.rejected["o1"]

    runner.metadata = {"catalog-lvms": {"c1": _catalog_meta()}}
    outcome = vu.validate_unit(
        runner, {"name": "catalog-lvms", "kind": "catalog", "key": "c1"}, tmp_path
    )
    assert "oc-mirror dry-run failed" in outcome.rejected["c1"]


def test_runner_sets_ca_bundle(mocker: MockerFixture) -> None:
    """The real runner passes the CA bundle to commands and maps timeouts."""
    run = mocker.patch.object(
        vu.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")
    )
    runner = Runner(Registry(endpoint=ENDPOINT, authfile="a", ca_bundle="/ca.pem"))
    runner.run(["oc", "version"])
    assert run.call_args.kwargs["env"]["SSL_CERT_FILE"] == "/ca.pem"
    run.side_effect = subprocess.TimeoutExpired("oc", 1)
    with pytest.raises(vu.ValidateUnitsError, match="timed out"):
        runner.run(["oc", "version"])


def test_runner_delegates_checks(mocker: MockerFixture, tmp_path: Path) -> None:
    """The real runner delegates manifest and presence checks."""
    exists = mocker.patch.object(vu, "manifest_exists", return_value=True)
    presence = mocker.patch.object(vu, "check_presence", return_value=PresenceResult())
    rules = tmp_path / "rules.yaml"
    rules.write_text("")
    runner = Runner(Registry(endpoint=ENDPOINT, authfile="a", cert_dir="/certs"))
    assert runner.manifest_exists("reg/x@sha256:1")
    assert exists.call_args.args == ("reg/x@sha256:1", "a", "/certs", "skopeo")
    assert runner.check_presence(["x"], [rules]).ok
    assert presence.call_args.kwargs["cert_dir"] == "/certs"


def test_validate_units_cli(tmp_path: Path, mocker: MockerFixture) -> None:
    """validate-units reports outcomes and fails when a unit has no valid metadata."""
    units = tmp_path / "units.json"
    units.write_text(json.dumps({"units": [UNIT, {**UNIT, "name": "images-x"}]}))
    mocker.patch(
        "enclave.tools.cli.validate_units",
        return_value=[
            UnitOutcome(
                unit="images-core", key="k1", selected_key="k0", directory="/d"
            ),
            UnitOutcome(unit="images-x", key="k1", rejected={"k9": "missing"}),
        ],
    )
    output = tmp_path / "out.json"
    result = CliRunner().invoke(
        cli,
        [
            "validate-units",
            "--units",
            str(units),
            "--endpoint",
            ENDPOINT,
            "--authfile",
            "auth.json",
            "--work-dir",
            str(tmp_path / "work"),
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 1
    assert "[OK] images-core: k0 (other key)" in result.output
    assert "[FAIL] images-x" in result.output
    assert "k9: missing" in result.output
    assert json.loads(output.read_text())[0]["selected_key"] == "k0"


def test_validate_units_cli_bad_units(tmp_path: Path) -> None:
    """validate-units rejects an unreadable units file."""
    units = tmp_path / "units.json"
    units.write_text("{}")
    result = CliRunner().invoke(
        cli,
        [
            "validate-units",
            "--units",
            str(units),
            "--endpoint",
            "e",
            "--authfile",
            "a",
            "--work-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "cannot read units" in result.output


def test_list_tags_errors() -> None:
    """An absent repository has no candidates; access errors and bad output fail loudly."""
    runner = FakeRunner({})
    original = runner.run

    def answer(stderr: str, stdout: str = "", code: int = 1) -> None:
        def run(command: list[str]) -> subprocess.CompletedProcess[str]:
            if command[1] == "list-tags":
                return subprocess.CompletedProcess(command, code, stdout, stderr)
            return original(command)

        runner.run = run  # type: ignore[method-assign]

    answer("repository name not known to registry")
    assert vu.list_metadata_tags(runner, "images-core") == []
    answer("unauthorized: authentication required")
    with pytest.raises(vu.ValidateUnitsError, match="unauthorized"):
        vu.list_metadata_tags(runner, "images-core")
    answer("", stdout="not json", code=0)
    with pytest.raises(vu.ValidateUnitsError, match="unexpected list-tags output"):
        vu.list_metadata_tags(runner, "images-core")


def test_hostile_or_broken_candidates_are_rejected(tmp_path: Path) -> None:
    """Bad tags, layer digests, archives and mirror sets reject only that candidate."""
    good = _image_meta(
        "good", "2026-01-01T00:00:00Z", ["registry.redhat.io/ubi8/ubi:latest"]
    )
    bad_sets = _image_meta(
        "badsets", "2026-12-01T00:00:00Z", ["registry.redhat.io/ubi8/ubi:latest"]
    )
    bad_sets["files"] = {"itms-oc-mirror.yaml": "kind: ImageTagMirrorSet\nspec: ["}
    runner = FakeRunner({
        "images-core": {
            "good": good,
            "badsets": bad_sets,
            "badlayer": good,
            "badtar": good,
            "../x": good,
        }
    })
    original = runner.run

    def run(command: list[str]) -> subprocess.CompletedProcess[str]:
        result = original(command)
        if command[1] == "copy":
            target = Path(command[-1].removeprefix("dir:"))
            if ":badlayer" in command[-2]:
                (target / "manifest.json").write_text(
                    json.dumps({"layers": [{"digest": "/etc/passwd"}]})
                )
            if ":badtar" in command[-2]:
                (target / LAYER_DIGEST.removeprefix("sha256:")).write_bytes(
                    b"not a tar"
                )
        return result

    runner.run = run  # type: ignore[method-assign]
    outcome = vu.validate_unit(runner, {**UNIT, "key": "wanted"}, tmp_path)
    assert outcome.selected_key == "good"
    assert outcome.rejected["../x"] == "invalid tag name"
    assert "unexpected layer digest" in outcome.rejected["badlayer"]
    assert "unreadable metadata" in outcome.rejected["badtar"]
    assert "invalid candidate" in outcome.rejected["badsets"]


def test_presence_errors_reason(tmp_path: Path) -> None:
    """Registry access errors are reported as such, not as missing images."""
    runner = FakeRunner({
        "images-core": {
            "k1": _image_meta("k1", "t", ["registry.redhat.io/ubi8/ubi:latest"])
        }
    })

    def errors(references: list[str], _rules_files: list[Path]) -> PresenceResult:
        return PresenceResult(
            errors=dict.fromkeys(references, "x509: unknown authority")
        )

    runner.check_presence = errors  # type: ignore[method-assign,assignment]
    outcome = vu.validate_unit(runner, UNIT, tmp_path)
    assert (
        "could not be checked (registry access: x509: unknown authority"
        in outcome.rejected["k1"]
    )
