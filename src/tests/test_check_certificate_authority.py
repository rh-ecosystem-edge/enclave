"""Tests for check_certificate_authority: CA certificate and bundle validation."""

import pytest
from pytest_mock import MockerFixture

from enclave.tools.check_certificate_authority import (
    CertificateAuthorityError,
    check_certificate_authority,
)

FIELD = "rhbk_oidc_idp_ca_pem"


def test_ca_bundle_passes_with_mocks(mocker: MockerFixture, ca_pem: str) -> None:
    """Pass for a CA bundle whose blocks parse, are unexpired, and are CAs."""
    mocker.patch(
        "enclave.tools.check_certificate_authority.cert_validity_window_ok",
        return_value=True,
    )
    mocker.patch(
        "enclave.tools.check_certificate_authority.is_ca_cert", return_value=True
    )
    check_certificate_authority(FIELD, ca_pem)


def test_ca_bundle_raises_for_expired_cert(mocker: MockerFixture, ca_pem: str) -> None:
    """Raise when a bundle block is expired or not yet valid."""
    mocker.patch(
        "enclave.tools.check_certificate_authority.cert_validity_window_ok",
        return_value=False,
    )
    mocker.patch(
        "enclave.tools.check_certificate_authority.is_ca_cert", return_value=True
    )
    with pytest.raises(CertificateAuthorityError, match="expired or is not yet valid"):
        check_certificate_authority(FIELD, ca_pem)


def test_ca_bundle_raises_for_non_ca_cert(mocker: MockerFixture, ca_pem: str) -> None:
    """Raise when a bundle block does not carry basicConstraints CA:TRUE."""
    mocker.patch(
        "enclave.tools.check_certificate_authority.cert_validity_window_ok",
        return_value=True,
    )
    mocker.patch(
        "enclave.tools.check_certificate_authority.is_ca_cert", return_value=False
    )
    with pytest.raises(CertificateAuthorityError, match="not a CA"):
        check_certificate_authority(FIELD, ca_pem)


def test_ca_bundle_raises_when_no_pem_blocks() -> None:
    """Raise when the configured value contains no PEM certificate blocks."""
    with pytest.raises(CertificateAuthorityError, match="no PEM certificate blocks"):
        check_certificate_authority(FIELD, "not a pem")


def test_ca_bundle_raises_on_glued_boundary(mocker: MockerFixture) -> None:
    """Raise when two PEM blocks are glued without a newline."""
    mocker.patch(
        "enclave.tools.check_certificate_authority.cert_validity_window_ok",
        return_value=True,
    )
    mocker.patch(
        "enclave.tools.check_certificate_authority.is_ca_cert", return_value=True
    )
    glued = (
        "-----BEGIN CERTIFICATE-----\na\n-----END CERTIFICATE-----"
        "-----BEGIN CERTIFICATE-----\nb\n-----END CERTIFICATE-----"
    )
    with pytest.raises(CertificateAuthorityError, match="separated by a newline"):
        check_certificate_authority(FIELD, glued)


def test_ca_bundle_raises_on_unterminated_block(ca_pem: str) -> None:
    """Raise when a bundle contains a BEGIN marker with no matching END."""
    bundle = f"{ca_pem}\n-----BEGIN CERTIFICATE-----\ntruncated\n"
    with pytest.raises(CertificateAuthorityError, match="END CERTIFICATE"):
        check_certificate_authority(FIELD, bundle)


def test_ca_bundle_passes_with_real_ca(module_ca_pem: str) -> None:
    """Pass for a real self-signed CA generated with openssl."""
    check_certificate_authority(FIELD, module_ca_pem)


def test_ca_bundle_rejects_real_leaf_cert(module_leaf_pem: str) -> None:
    """Raise for a real leaf certificate (basicConstraints CA:FALSE)."""
    with pytest.raises(CertificateAuthorityError, match="not a CA"):
        check_certificate_authority(FIELD, module_leaf_pem)


def test_ca_bundle_passes_with_multiple_ca_blocks(module_ca_pem: str) -> None:
    """Pass for a bundle of multiple valid CA certificates."""
    check_certificate_authority(FIELD, f"{module_ca_pem}\n{module_ca_pem}\n")
