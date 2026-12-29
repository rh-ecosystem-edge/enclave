"""Update ansible_collections.sha256 with checksums from Ansible Galaxy.

Reads ansible_collections.txt from the working directory and rewrites the
checksum line of every pinned collection by querying the Ansible Galaxy v3
API. Exposed as the ``enclave-ci update-collection-checksums`` command and
run by the update-ansible-checksums workflow inside the CI image, which
commits the rewritten checksum file back to the pull request branch.
"""

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import click
import yaml

COLLECTION_NAME = re.compile(r"^[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+$")
COLLECTION_VERSION = re.compile(r"^[a-zA-Z0-9._-]+$")
GALAXY_VERSION_URL = (
    "https://galaxy.ansible.com/api/v3/plugin/ansible/content/published/"
    "collections/index/{namespace}/{name}/versions/{version}/"
)
CURL_FLAGS = [
    "-sf",
    "--connect-timeout",
    "10",
    "--max-time",
    "30",
    "--retry",
    "3",
    "--retry-max-time",
    "60",
]


class ChecksumUpdateError(Exception):
    """A collection's published checksum cannot be fetched or parsed."""


def update_collection_sha256(fqcn: str, version: str, sha256_file: Path) -> None:
    """Update one collection's checksum line in the checksum file."""
    # Validate collection name and version to prevent injection
    if not COLLECTION_NAME.fullmatch(fqcn):
        msg = f"Invalid collection name '{fqcn}' (expected namespace.name)"
        raise ValueError(msg)
    if not COLLECTION_VERSION.fullmatch(version):
        msg = f"Invalid version '{version}'"
        raise ValueError(msg)

    namespace, name = fqcn.split(".", 1)
    url = GALAXY_VERSION_URL.format(namespace=namespace, name=name, version=version)

    try:
        result = subprocess.run(
            ["curl", *CURL_FLAGS, url], check=True, capture_output=True, text=True
        )
        metadata = json.loads(result.stdout)
    except subprocess.CalledProcessError as exc:
        msg = f"Failed to fetch metadata for {fqcn} {version}: {exc.stderr}"
        raise ChecksumUpdateError(msg) from exc
    except json.JSONDecodeError as exc:
        msg = f"Failed to parse Galaxy API response for {fqcn} {version}: {exc}"
        raise ChecksumUpdateError(msg) from exc

    artifact = metadata.get("artifact") if isinstance(metadata, dict) else None
    if not isinstance(artifact, dict):
        msg = f"No artifact metadata found for {fqcn} {version}"
        raise ChecksumUpdateError(msg)
    sha256 = artifact.get("sha256")
    filename = artifact.get("filename")
    if not isinstance(sha256, str) or not isinstance(filename, str):
        msg = f"Missing sha256 or filename in artifact metadata for {fqcn} {version}"
        raise ChecksumUpdateError(msg)

    try:
        lines = sha256_file.read_text(encoding="utf-8").splitlines(keepends=True)
    except FileNotFoundError:
        lines = []
    lines = [line for line in lines if f"*collections/{namespace}-{name}-" not in line]
    lines.append(f"{sha256} *collections/{filename}\n")
    sha256_file.write_text("".join(lines), encoding="utf-8")

    click.echo(f"✅ Updated checksum for {fqcn} {version}")


def _update_collections(rows: list[Any], sha256_file: Path) -> list[str]:
    """Update every pinned collection, returning the failed pin labels."""
    failed: list[str] = []
    for row in rows:
        pin = row if isinstance(row, dict) else {}
        name = pin.get("name")
        version = pin.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            click.echo(f"❌ Invalid collection pin: {row!r}")
            failed.append(str(row))
            continue
        click.echo(f"Updating checksum for {name} {version}...")
        try:
            update_collection_sha256(name, version, sha256_file)
        except (ChecksumUpdateError, ValueError) as exc:
            click.echo(f"❌ Failed to update {name}: {exc}")
            failed.append(name)
    return failed


@click.command()
def cli() -> None:
    """Update ansible_collections.sha256 with checksums from Ansible Galaxy."""
    collections_file = Path("ansible_collections.txt")
    sha256_file = Path("ansible_collections.sha256")

    if not collections_file.exists():
        raise click.ClickException(f"File not found: {collections_file}")

    data = yaml.safe_load(collections_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(
        rows := data.get("collections"), list
    ):
        msg = f"Expected pinned collections in {collections_file}"
        raise click.ClickException(msg)

    if not rows:
        click.echo(f"No collections found in {collections_file}")
        return

    failed = _update_collections(rows, sha256_file)
    if failed:
        msg = f"Failed to update checksums for: {', '.join(failed)}"
        raise click.ClickException(msg)
