"""Tests for the RHBK PEM certificate-bundle helper."""

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

from tests.cert_helpers import generate_ca

SCRIPT_PATH = (
    Path(__file__).resolve().parents[2] / "plugins" / "rhbk" / "files" / "ca_bundle.py"
)


def run_helper(
    arguments: list[str], stdin_data: bytes | None = None
) -> subprocess.CompletedProcess[bytes]:
    """Run the RHBK CA-bundle helper and return its completed process."""
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *arguments],
        input=stdin_data,
        capture_output=True,
        check=False,
    )


def test_validate_accepts_multiple_certificates(tmp_path: Path) -> None:
    """Validate a file containing more than one PEM certificate."""
    cert_a, _, _ = generate_ca(tmp_path, "CA A")
    cert_b, _, _ = generate_ca(tmp_path, "CA B")
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(f"{cert_a}\n{cert_b}\n", encoding="utf-8")

    result = run_helper(["validate", str(bundle)])

    assert result.returncode == 0


def test_validate_rejects_private_key_blocks(tmp_path: Path) -> None:
    """Reject a file that contains a private-key PEM block."""
    cert, _, key_path = generate_ca(tmp_path, "CA A")
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(
        f"{cert}\n{key_path.read_text(encoding='utf-8')}",
        encoding="utf-8",
    )

    result = run_helper(["validate", str(bundle)])

    assert result.returncode == 1
    assert b"only CERTIFICATE PEM blocks are allowed" in result.stderr


def test_validate_rejects_malformed_certificate_body(tmp_path: Path) -> None:
    """Reject a syntactically valid PEM block with invalid X.509 data."""
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(
        "-----BEGIN CERTIFICATE-----\nQQ==\n-----END CERTIFICATE-----\n",
        encoding="utf-8",
    )

    result = run_helper(["validate", str(bundle)])

    assert result.returncode == 1
    assert b"invalid X.509 certificate data" in result.stderr


def test_contains_ignores_certificate_order_and_duplicates(tmp_path: Path) -> None:
    """Compare certificates by identity rather than PEM text or order."""
    cert_a, _, _ = generate_ca(tmp_path, "CA A")
    cert_b, _, _ = generate_ca(tmp_path, "CA B")
    expected = tmp_path / "expected.pem"
    expected.write_text(f"{cert_a}\n{cert_b}\n", encoding="utf-8")
    bundle = f"{cert_b}\n{cert_a}\n{cert_b}\n".encode()

    result = run_helper(["contains", str(expected)], bundle)

    assert result.returncode == 0


def test_contains_rejects_missing_certificate(tmp_path: Path) -> None:
    """Reject when a requested certificate is absent from the bundle."""
    cert_a, _, _ = generate_ca(tmp_path, "CA A")
    cert_b, _, _ = generate_ca(tmp_path, "CA B")
    expected = tmp_path / "expected.pem"
    expected.write_text(f"{cert_a}\n{cert_b}\n", encoding="utf-8")

    result = run_helper(["contains", str(expected)], cert_a.encode())

    assert result.returncode == 1
    assert b"missing one or more certificates" in result.stderr


def test_wait_script_rereads_live_configmap(tmp_path: Path) -> None:
    """Retry the wait script after trust-manager updates the live bundle."""
    cert_a, _, _ = generate_ca(tmp_path, "CA A")
    cert_b, _, _ = generate_ca(tmp_path, "CA B")
    expected = tmp_path / "expected.pem"
    expected.write_text(f"{cert_a}\n{cert_b}\n", encoding="utf-8")

    fake_oc = tmp_path / "oc"
    first_bundle = json.dumps({"data": {"bundle.pem": cert_a}})
    second_bundle = json.dumps({"data": {"bundle.pem": f"{cert_a}\n{cert_b}"}})
    fake_oc.write_text(
        "#!/bin/bash\n"
        'count_file="$TMPDIR/rhbk-ca-wait-count"\n'
        'count=$(cat "$count_file" 2>/dev/null || echo 0)\n'
        'echo $((count + 1)) > "$count_file"\n'
        'if [ "$count" -eq 0 ]; then\n'
        f"  printf '%s\n' {shlex.quote(first_bundle)}\n"
        "else\n"
        f"  printf '%s\n' {shlex.quote(second_bundle)}\n"
        "fi\n",
        encoding="utf-8",
    )
    Path(fake_oc).chmod(0o755)

    wait_script = (
        Path(__file__).resolve().parents[2]
        / "plugins"
        / "rhbk"
        / "files"
        / "ca_bundle_wait.sh"
    )
    environment = {
        **os.environ,
        "OC_BIN": str(fake_oc),
        "BUNDLE_NAME": "ca-bundle",
        "BUNDLE_NAMESPACE": "keycloak",
        "BUNDLE_KEY": "bundle.pem",
        "HELPER_PATH": str(SCRIPT_PATH),
        "EXPECTED_PATH": str(expected),
        "TMPDIR": str(tmp_path),
    }

    first = subprocess.run(
        [str(wait_script)],
        capture_output=True,
        check=False,
        env=environment,
    )
    second = subprocess.run(
        [str(wait_script)],
        capture_output=True,
        check=False,
        env=environment,
    )

    assert first.returncode != 0
    assert second.returncode == 0
