"""Validation for a CA certificate or bundle, e.g. an external tenant OIDC IdP CA."""

import logging

from enclave.tools.cert_utils import (
    cert_validity_window_ok,
    is_ca_cert,
    pem_blocks,
    pem_glued_boundary_issue,
)

logger = logging.getLogger(__name__)


class CertificateAuthorityError(Exception):
    """Raised when CA validation fails."""


def check_certificate_authority(field: str, cert_pem: str) -> None:
    """Raise CertificateAuthorityError if cert_pem is not a valid CA bundle."""
    issues: list[str] = []
    boundary_issue = pem_glued_boundary_issue(field, cert_pem)
    if boundary_issue:
        issues.append(boundary_issue)
    certs = pem_blocks(cert_pem)
    begin_markers = cert_pem.count("-----BEGIN CERTIFICATE-----")
    if begin_markers > len(certs):
        issues.append(
            f"{field}: {begin_markers - len(certs)} PEM certificate block(s) "
            "lack a matching -----END CERTIFICATE----- marker"
        )
    if not certs:
        issues.append(
            f"{field}: configured but contains no PEM certificate blocks — "
            "check the value"
        )
        raise CertificateAuthorityError("\n".join(issues))
    for index, cert in enumerate(certs, start=1):
        if not cert_validity_window_ok(cert):
            issues.append(
                f"{field}: certificate #{index} has expired or is not yet valid."
            )
        if not is_ca_cert(cert):
            issues.append(
                f"{field}: certificate #{index} is not a CA "
                "(basicConstraints CA:TRUE not set)."
            )
    if issues:
        raise CertificateAuthorityError("\n".join(issues))
    logger.info("certificate authority validation passed for %s", field)
