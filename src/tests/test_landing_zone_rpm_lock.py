"""Check that the Landing Zone bootstrap readers preserve the RPM pins.

The tests use PyYAML as an independent reference for the narrow awk readers
needed before Python dependencies are available on the Landing Zone. They
compare the requested package specs and each locked package's version,
architecture, repository, and checksum using the checked-in YAML. Testing
the actual files catches generator changes that are valid YAML but would
otherwise cause the bootstrap readers to miss or misread a pin.

The rejection cases cover unsupported lockfile versions, missing checksums,
and duplicate pins so those inputs cannot pass validation.
"""

import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
RPM_DIR = ROOT / "rpm" / "landing-zone" / "rhel10"
DEPLOY_DIR = ROOT / "scripts" / "deploy"


def test_read_lock_matches_yaml() -> None:
    """Keep generated lockfile changes compatible with the bootstrap reader."""
    lock = RPM_DIR / "rpms.lock.yaml"
    data = yaml.safe_load(lock.read_text(encoding="utf-8"))
    assert data["lockfileVersion"] == 1
    assert data["lockfileVendor"] == "redhat"
    arch = data["arches"][0]
    assert arch["arch"] == "x86_64"

    expected = []
    for package in arch["packages"]:
        evr = package["evr"]
        if ":" not in evr:
            evr = f"0:{evr}"
        filename = urlsplit(package["url"]).path
        _, package_arch, _ = filename.rsplit(".", 2)
        expected.append(
            "\t".join((
                package["name"],
                evr,
                package_arch,
                package["repoid"],
                package["checksum"].removeprefix("sha256:"),
            ))
        )
    result = subprocess.run(
        ["awk", "-f", str(DEPLOY_DIR / "read-lock.awk"), str(lock)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == expected


def test_read_packages_matches_yaml() -> None:
    """Keep the package specs shared by DNF and the generator."""
    rpm_input = RPM_DIR / "rpms.in.yaml"
    expected = yaml.safe_load(rpm_input.read_text(encoding="utf-8"))["packages"]
    result = subprocess.run(
        ["awk", "-f", str(DEPLOY_DIR / "read-packages.awk"), str(rpm_input)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stdout.splitlines() == expected


@pytest.mark.parametrize(
    ("pattern", "substitution", "error"),
    [
        ("lockfileVersion: 1", "lockfileVersion: 2", "unexpected v1 lockfile header"),
        (r"    checksum: [^\n]+\n", "", "missing or invalid SHA-256 checksum"),
        (
            r"(?ms)(^  - url:.*?)(?=^  - url:)",
            r"\1\1",
            "duplicate package",
        ),
    ],
)
def test_read_lock_rejects_unsupported_data(
    pattern: str, substitution: str, error: str
) -> None:
    """Fail rather than partially accepting a malformed lockfile."""
    lock = (RPM_DIR / "rpms.lock.yaml").read_text(encoding="utf-8")
    result = subprocess.run(
        ["awk", "-f", str(DEPLOY_DIR / "read-lock.awk")],
        input=re.sub(pattern, substitution, lock, count=1),
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0
    assert error in result.stderr
