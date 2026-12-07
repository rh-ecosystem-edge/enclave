"""Tests for the external registry image presence check."""

import json
import subprocess
from pathlib import Path

import pytest
from pytest_mock import MockerFixture

from enclave.tools import image_presence
from enclave.tools.image_presence import (
    ImagePresenceError,
    MirrorRule,
    check_presence,
    load_mirror_rules,
    manifest_exists,
    pull_location,
    read_mapping_sources,
    read_release_components,
    split_reference,
)

MIRROR_SETS = """\
apiVersion: config.openshift.io/v1
kind: ImageDigestMirrorSet
metadata:
  name: idms-operator-0
spec:
  imageDigestMirrors:
  - mirrors:
    - reg.example.com:8443/enclave/lvms4
    source: registry.redhat.io/lvms4
  - mirrors:
    - reg.example.com:8443/enclave/lvms4/special
    source: registry.redhat.io/lvms4/special
---
apiVersion: config.openshift.io/v1
kind: ImageTagMirrorSet
metadata:
  name: itms-generic-0
spec:
  imageTagMirrors:
  - mirrors:
    - reg.example.com:8443/enclave/ubi8
    source: registry.redhat.io/ubi8
---
kind: ConfigMap
metadata:
  name: ignored
"""

DIGEST = "sha256:" + "a" * 64


@pytest.fixture
def rules(tmp_path: Path) -> list[MirrorRule]:
    """Mirror rules of the sample mirror sets."""
    path = tmp_path / "sets.yaml"
    path.write_text(MIRROR_SETS, encoding="utf-8")
    return load_mirror_rules([path])


def test_load_mirror_rules(rules: list[MirrorRule]) -> None:
    """IDMS and ITMS entries become digest and tag rules."""
    assert [(r.source, r.by_digest) for r in rules] == [
        ("registry.redhat.io/lvms4", True),
        ("registry.redhat.io/lvms4/special", True),
        ("registry.redhat.io/ubi8", False),
    ]


def test_load_mirror_rules_bad_file(tmp_path: Path) -> None:
    """An unreadable mirror set file fails."""
    with pytest.raises(ImagePresenceError):
        load_mirror_rules([tmp_path / "missing.yaml"])


@pytest.mark.parametrize(
    ("reference", "expected"),
    [
        (f"quay.io/a/b@{DIGEST}", ("quay.io/a/b", f"@{DIGEST}")),
        ("quay.io/a/b:v1", ("quay.io/a/b", ":v1")),
        ("localhost:5000/a/b", ("localhost:5000/a/b", ":latest")),
        ("localhost:5000/a/b:v2", ("localhost:5000/a/b", ":v2")),
    ],
)
def test_split_reference(reference: str, expected: tuple[str, str]) -> None:
    """References split into repository and digest or tag."""
    assert split_reference(reference) == expected


def test_pull_location_digest_longest_match(rules: list[MirrorRule]) -> None:
    """Digest references use the longest matching IDMS source."""
    assert (
        pull_location(f"registry.redhat.io/lvms4/lvms-operator@{DIGEST}", rules)
        == f"reg.example.com:8443/enclave/lvms4/lvms-operator@{DIGEST}"
    )
    assert (
        pull_location(f"registry.redhat.io/lvms4/special/x@{DIGEST}", rules)
        == f"reg.example.com:8443/enclave/lvms4/special/x@{DIGEST}"
    )


def test_pull_location_tag_uses_itms(rules: list[MirrorRule]) -> None:
    """Tag references only use ITMS rules."""
    assert (
        pull_location("registry.redhat.io/ubi8/ubi:latest", rules)
        == "reg.example.com:8443/enclave/ubi8/ubi:latest"
    )
    assert pull_location("registry.redhat.io/lvms4/lvms-operator:v1", rules) is None


def test_pull_location_no_prefix_confusion(rules: list[MirrorRule]) -> None:
    """A source only matches whole repository path segments."""
    assert pull_location(f"registry.redhat.io/lvms4x/a@{DIGEST}", rules) is None


def test_read_mapping_sources(tmp_path: Path) -> None:
    """mapping.txt sources skip oc-mirror's cache registry lines."""
    mapping = tmp_path / "mapping.txt"
    mapping.write_text(
        f"docker://registry.redhat.io/lvms4/op@{DIGEST}=docker://reg/lvms4/op:sha256-a\n"
        "docker://reg/redhat/index@sha256:b=docker://localhost:55000/redhat/index:x\n"
        "docker://localhost:55000/redhat/index:x=docker://reg/redhat/index:k\n"
        "garbage\n",
        encoding="utf-8",
    )
    assert read_mapping_sources(mapping) == [f"registry.redhat.io/lvms4/op@{DIGEST}"]


def test_read_mapping_sources_missing(tmp_path: Path) -> None:
    """A missing mapping file fails."""
    with pytest.raises(ImagePresenceError):
        read_mapping_sources(tmp_path / "missing.txt")


def test_read_release_components(tmp_path: Path) -> None:
    """Release components are read from release info."""
    info = tmp_path / "release.json"
    info.write_text(
        json.dumps({
            "references": {
                "spec": {
                    "tags": [
                        {"name": "a", "from": {"name": "quay.io/x/art@sha256:1"}},
                        {"name": "b", "from": {"name": "quay.io/x/art@sha256:1"}},
                        {"name": "c"},
                    ]
                }
            }
        }),
        encoding="utf-8",
    )
    assert read_release_components(info) == ["quay.io/x/art@sha256:1"]


def test_read_release_components_bad(tmp_path: Path) -> None:
    """Invalid release info fails."""
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    with pytest.raises(ImagePresenceError):
        read_release_components(bad)


def test_check_presence(rules: list[MirrorRule], mocker: MockerFixture) -> None:
    """Images are reported as present, missing or unmapped."""
    exists = mocker.patch.object(
        image_presence,
        "probe_manifest",
        side_effect=lambda location, *_: (
            ("missing", "") if "missing" in location else ("present", "")
        ),
    )
    result = check_presence(
        [
            f"registry.redhat.io/lvms4/op@{DIGEST}",
            f"registry.redhat.io/lvms4/missing@{DIGEST}",
            "registry.redhat.io/ubi8/ubi:latest",
            "quay.io/unmapped/image:1",
        ],
        rules,
        authfile="auth.json",
        parallel=2,
    )
    assert result.present == [
        f"registry.redhat.io/lvms4/op@{DIGEST}",
        "registry.redhat.io/ubi8/ubi:latest",
    ]
    assert result.missing == [f"registry.redhat.io/lvms4/missing@{DIGEST}"]
    assert result.unmapped == ["quay.io/unmapped/image:1"]
    assert not result.ok
    assert result.to_dict()["present"] == 2
    assert exists.call_count == 3


def test_manifest_exists_command(mocker: MockerFixture) -> None:
    """The skopeo command carries the authfile and CA directory."""
    run = mocker.patch.object(
        image_presence.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 0),
    )
    assert manifest_exists("reg/a:b", "auth.json", "/certs", "skopeo")
    assert run.call_args.args[0] == [
        "skopeo",
        "inspect",
        "--raw",
        "--authfile",
        "auth.json",
        "--cert-dir",
        "/certs",
        "docker://reg/a:b",
    ]


def test_manifest_exists_failure_and_timeout(mocker: MockerFixture) -> None:
    """Failures and timeouts count as missing."""
    mocker.patch.object(
        image_presence.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], 1),
    )
    assert not manifest_exists("reg/a:b", None, None, "skopeo")
    mocker.patch.object(
        image_presence.subprocess,
        "run",
        side_effect=subprocess.TimeoutExpired("skopeo", 1),
    )
    assert not manifest_exists("reg/a:b", None, None, "skopeo")


def test_split_reference_tag_and_digest() -> None:
    """A tag next to a digest is not part of the repository."""
    assert split_reference(f"quay.io/a/b:1@{DIGEST}") == ("quay.io/a/b", f"@{DIGEST}")
    assert split_reference(f"localhost:5000/a@{DIGEST}") == (
        "localhost:5000/a",
        f"@{DIGEST}",
    )


@pytest.mark.parametrize(
    ("returncode", "stderr", "expected"),
    [
        (0, "", ("present", "")),
        (1, "manifest unknown: manifest unknown", ("missing", "")),
        (1, "reading manifest: name unknown", ("missing", "")),
        (
            1,
            "line\nunauthorized: authentication required",
            ("error", "unauthorized: authentication required"),
        ),
        (1, "", ("error", "skopeo exit 1")),
    ],
)
def test_probe_manifest(
    mocker: MockerFixture, returncode: int, stderr: str, expected: tuple[str, str]
) -> None:
    """Missing manifests are told apart from access errors."""
    mocker.patch.object(
        image_presence.subprocess,
        "run",
        return_value=subprocess.CompletedProcess([], returncode, "", stderr),
    )
    assert image_presence.probe_manifest("reg/a:b", None, None, "skopeo") == expected


def test_probe_manifest_no_skopeo(mocker: MockerFixture) -> None:
    """A missing skopeo binary is an access error, not a traceback."""
    mocker.patch.object(
        image_presence.subprocess, "run", side_effect=FileNotFoundError("skopeo")
    )
    status, cause = image_presence.probe_manifest("reg/a:b", None, None, "skopeo")
    assert status == "error"
    assert "skopeo" in cause


def test_check_presence_errors(rules: list[MirrorRule], mocker: MockerFixture) -> None:
    """Access errors are reported with their cause and fail the check."""
    mocker.patch.object(
        image_presence,
        "probe_manifest",
        return_value=("error", "x509: unknown authority"),
    )
    result = check_presence([f"registry.redhat.io/lvms4/op@{DIGEST}"], rules)
    assert result.errors == {
        f"registry.redhat.io/lvms4/op@{DIGEST}": "x509: unknown authority"
    }
    assert not result.ok
