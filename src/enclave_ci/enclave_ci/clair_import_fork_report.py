"""Inspect public Git objects for the isolated Clair import fork advisory.

The workflow supplies BASE_SHA and MERGE_SHA. The helper compares their
Clair plugin tree entries, then compares the parsed Quay Operator version
if the operator defaults entry changed. Only the version comparison loads
the checksum-verified PyYAML wheel, using its safe loader for public data.
The helper emits one status for the workflow to render: required for a
relevant change, not-needed when neither changed, or undetermined when the
inputs or required data cannot be read or validated.
"""

import base64
import hashlib
import json
import os
import re
import sys
from functools import cache
from http.client import HTTPException
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import override
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

API = "https://api.github.com/repos/rh-ecosystem-edge/enclave/git"
# The PyYAML wheel from uv.lock. Use its pure-Python fallback via zipimport.
WHEEL_URL = (
    "https://files.pythonhosted.org/packages/04/ab/"
    "fceba584a2f90d2a598200c932c94f1c2ce6f01290a0b0a4971097e46004/"
    "pyyaml-6.0.5-cp312-cp312-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64.whl"
)
WHEEL_SHA256 = "16aa9de7f6e3f71936a4bd131b00fe968a35c5964ae7a2af6395c69686860426"
GitEntry = tuple[str, str, str]


class NoRedirect(HTTPRedirectHandler):
    """Keep public reads on their original HTTPS origin."""

    @override
    def redirect_request(
        self,
        _request: object,
        _response: object,
        _code: int,
        _message: str,
        _headers: object,
        _url: str,
    ) -> None:
        """Decline all redirects."""


def read(url: str, limit: int) -> bytes:
    """Read at most the given size from a fixed public endpoint."""
    with build_opener(ProxyHandler({}), NoRedirect).open(url, timeout=8) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Public response exceeds limit")
    return data


def oid(value: str) -> str:
    """Require a full immutable Git object ID."""
    if not re.fullmatch(r"[0-9a-f]{40}", value or ""):
        raise ValueError("Invalid Git object ID")
    return value


@cache
def tree(sha: str) -> list[dict[str, str]]:
    """Load a complete nonrecursive tree from the canonical repository."""
    result = json.loads(read(f"{API}/trees/{oid(sha)}", 1 << 20))
    if result["truncated"] is not False or not isinstance(result["tree"], list):
        raise ValueError("Incomplete Git tree")
    return result["tree"]


def entry(commit: str, directory: str, name: str) -> GitEntry | None:
    """Locate one path without reading unrelated blobs."""
    for parent in tree(commit):
        if parent["path"] == directory and parent["type"] == "tree":
            for item in tree(parent["sha"]):
                if item["path"] == name:
                    return item["type"], item["mode"], oid(item["sha"])
    return None


def defaults(item: GitEntry) -> bytes:
    """Read the bounded contents of a regular operator defaults file."""
    kind, mode, sha = item
    if kind != "blob" or mode not in {"100644", "100755"}:
        raise ValueError("Expected a regular defaults file")
    result = json.loads(read(f"{API}/blobs/{sha}", 96 * 1024))
    if result["encoding"] != "base64" or not 0 <= result["size"] <= 64 * 1024:
        raise ValueError("Invalid defaults blob")
    data = base64.b64decode("".join(result["content"].splitlines()), validate=True)
    if len(data) != result["size"]:
        raise ValueError("Incomplete defaults blob")
    return data


def versions_differ(before: bytes, after: bytes) -> bool:
    """Compare the Quay Operator pin with the checksum-verified YAML parser."""
    # Only load the YAML dependency when the defaults file changed.
    data = read(WHEEL_URL, 1 << 20)
    if hashlib.sha256(data).hexdigest() != WHEEL_SHA256:
        raise ValueError("YAML parser checksum mismatch")
    with TemporaryDirectory() as directory:
        wheel = Path(directory) / "pyyaml.whl"
        wheel.write_bytes(data)
        sys.path.insert(0, str(wheel))
        try:
            yaml = import_module("yaml")

            def quay_version(document: bytes) -> str:
                """Read the sole Quay Operator version from parsed defaults."""
                versions = [
                    item["version"]
                    for item in yaml.safe_load(document)["operators"]
                    if item["name"] == "quay-operator"
                ]
                if (
                    len(versions) != 1
                    or not isinstance(versions[0], str)
                    or not versions[0]
                ):
                    raise ValueError("Expected one Quay Operator version")
                return versions[0]

            try:
                return quay_version(before) != quay_version(after)
            except yaml.YAMLError as error:
                raise ValueError("Unreadable operator defaults") from error
        finally:
            sys.path.pop(0)


def status(base: str, merge: str) -> str:
    """Compare the plugin tree and parsed Quay Operator version."""
    # A tree entry changes for any file, mode, rename, or deletion beneath it.
    if entry(base, "plugins", "clair-import") != entry(
        merge, "plugins", "clair-import"
    ):
        return "required"
    before = entry(base, "defaults", "operators.yaml")
    after = entry(merge, "defaults", "operators.yaml")
    if before is None or after is None:
        raise ValueError("Operator defaults missing")
    if before != after and versions_differ(defaults(before), defaults(after)):
        return "required"
    return "not-needed"


def main() -> None:
    """Return only a fixed status for the workflow to render."""
    try:
        result = status(oid(os.environ["BASE_SHA"]), oid(os.environ["MERGE_SHA"]))
    except (
        OSError,
        HTTPException,
        ValueError,
        TypeError,
        KeyError,
        ImportError,
        RecursionError,
    ):
        result = "undetermined"

    sys.stdout.write(f"{result}\n")


if __name__ == "__main__":
    main()
