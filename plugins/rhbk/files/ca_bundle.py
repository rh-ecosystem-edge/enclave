#!/usr/bin/env python3
"""Validate and compare PEM certificate bundles for the RHBK plugin."""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from pathlib import Path


class CaBundleError(ValueError):
    """Raised when a PEM certificate bundle is invalid or incomplete."""


_BEGIN_LABEL = re.compile(rb"-----BEGIN ([A-Z0-9- ]+)-----")
_END_LABEL = re.compile(rb"-----END ([A-Z0-9- ]+)-----")
_CERTIFICATE_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)


def _certificate_blocks(data: bytes) -> list[bytes]:
    """Return certificate PEM blocks and reject every other PEM object."""
    begin_labels = _BEGIN_LABEL.findall(data)
    end_labels = _END_LABEL.findall(data)

    if not begin_labels:
        raise CaBundleError("no PEM certificate blocks found")

    if begin_labels != end_labels:
        raise CaBundleError("PEM begin and end labels do not match")

    if any(label != b"CERTIFICATE" for label in begin_labels):
        raise CaBundleError("only CERTIFICATE PEM blocks are allowed")

    blocks = _CERTIFICATE_BLOCK.findall(data)
    if len(blocks) != len(begin_labels):
        raise CaBundleError("PEM contains blocks that are not valid X.509 certificates")

    return blocks


def _openssl(block: bytes, *arguments: str) -> bytes:
    """Run OpenSSL on one PEM block and return its standard output."""
    result = subprocess.run(
        ["openssl", "x509", *arguments],
        input=block,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise CaBundleError("invalid X.509 certificate data")

    return result.stdout


def _validate_blocks(blocks: list[bytes]) -> None:
    """Validate every PEM block with OpenSSL before it is trusted."""
    for block in blocks:
        _openssl(block, "-noout")


def certificate_fingerprints(data: bytes) -> set[bytes]:
    """Return SHA-256 fingerprints for every certificate in a PEM bundle."""
    blocks = _certificate_blocks(data)
    _validate_blocks(blocks)

    return {
        hashlib.sha256(_openssl(block, "-outform", "DER")).digest() for block in blocks
    }


def validate_file(path: Path) -> None:
    """Validate that a file contains only parseable PEM certificates."""
    _validate_blocks(_certificate_blocks(path.read_bytes()))


def contains(expected_path: Path, bundle_data: bytes) -> bool:
    """Return whether every expected certificate is present in a bundle."""
    expected = certificate_fingerprints(expected_path.read_bytes())
    bundle = certificate_fingerprints(bundle_data)
    return expected.issubset(bundle)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate",
        help="validate a certificate-only PEM file",
    )
    validate.add_argument("path", type=Path)

    contains_parser = subparsers.add_parser(
        "contains",
        help="check that stdin contains every certificate in a PEM file",
    )
    contains_parser.add_argument("expected", type=Path)

    return parser


def _validate_command(path: Path) -> int:
    """Run the validate subcommand."""
    validate_file(path)
    sys.stdout.write(f"validated {path}\n")
    return 0


def _contains_command(expected: Path) -> int:
    """Run the contains subcommand against standard input."""
    bundle_data = sys.stdin.buffer.read()
    if contains(expected, bundle_data):
        sys.stdout.write(f"bundle contains every certificate in {expected}\n")
        return 0

    sys.stderr.write(
        f"bundle is missing one or more certificates from {expected}\n",
    )
    return 1


def main(argv: list[str] | None = None) -> int:
    """Run the certificate-bundle helper."""
    args = _build_parser().parse_args(argv)

    try:
        if args.command == "validate":
            return _validate_command(args.path)

        return _contains_command(args.expected)
    except (CaBundleError, OSError, subprocess.SubprocessError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
