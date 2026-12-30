"""Determine the release line of the running Enclave code.

An Enclave release line follows the management cluster OpenShift minor: the
code that installs and upgrades to OpenShift 4.21 is the ``4.21`` line. The
line is read from the single ``openshift_versions`` entry marked
``default: true`` in the shipped ``defaults/platforms.yaml``.

Overrides in ``config/platforms.yaml`` are ignored on purpose: the line
describes the code, not the operator's configuration.
"""

import re
from pathlib import Path

import yaml

from enclave.utils import package_data_path
from enclave.version.errors import ReleaseLineError

OPENSHIFT_VERSION_PATTERN = re.compile(r"(\d+)\.(\d+)\.\d+(?:-[A-Za-z0-9.]+)?")
LINE_PATTERN = re.compile(r"(\d+)\.(\d+)")


def minor_of(version: str) -> str | None:
    """Return the major.minor of an OpenShift version (4.21.32 -> 4.21).

    Returns None when ``version`` is not a full OpenShift version.
    """
    match = OPENSHIFT_VERSION_PATTERN.fullmatch(version)
    if match is None:
        return None
    return f"{match.group(1)}.{match.group(2)}"


def release_line(platforms_file: Path | None = None) -> str:
    """Return the release line declared by ``platforms_file``.

    ``platforms_file`` defaults to the shipped ``defaults/platforms.yaml``.
    Raises ReleaseLineError when the file cannot be read or does not declare
    exactly one valid default OpenShift version.
    """
    path = platforms_file or package_data_path("defaults", "platforms.yaml")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ReleaseLineError(f"Cannot read {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ReleaseLineError(f"Cannot parse {path}: {exc}") from exc

    versions = data.get("openshift_versions") if isinstance(data, dict) else None
    if not isinstance(versions, list):
        raise ReleaseLineError(f"{path} must define an 'openshift_versions' list")

    defaults = [
        entry
        for entry in versions
        if isinstance(entry, dict) and entry.get("default") is True
    ]
    if len(defaults) != 1:
        raise ReleaseLineError(
            f"{path} must have exactly one openshift_versions entry with "
            f"'default: true', found {len(defaults)}"
        )

    version = defaults[0].get("version")
    line = minor_of(version) if isinstance(version, str) else None
    if line is None:
        raise ReleaseLineError(
            f"{path} default OpenShift version {version!r} is not a valid version"
        )
    return line
