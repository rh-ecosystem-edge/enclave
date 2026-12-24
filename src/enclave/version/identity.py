"""Resolve the identity of the running Enclave code.

The identity is a free-form string naming the exact code being run. It is
resolved from the Enclave checkout root, trying these sources in order:

1. The ``.version`` file. Release bundles carry it: a git tag for tagged
   builds, a commit sha otherwise. Its content is used verbatim (stripped).
2. The git ``HEAD`` commit sha, for git checkouts without ``.version``. A
   ``-dirty`` suffix is added when tracked files have uncommitted changes.
   Git is only used when the checkout root is the repository's top level, so
   a copy inside another repository doesn't report that repository's sha.
3. ``unknown``, when neither source is available.

Resolution never fails: a missing or unreadable source falls through to the
next one.
"""

import logging
import os
import subprocess
from pathlib import Path

from enclave.utils import enclave_checkout_root

logger = logging.getLogger(__name__)

VERSION_FILE = ".version"
UNKNOWN_IDENTITY = "unknown"
DIRTY_SUFFIX = "-dirty"
GIT_TIMEOUT_SECONDS = 10
# Variables that point git at another repository (git rev-parse --local-env-vars).
GIT_LOCATION_VARS = (
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_CONFIG",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_PARAMETERS",
    "GIT_DIR",
    "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
    "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
)


def resolve_identity(root: Path | None = None) -> str:
    """Return the identity of the code in ``root`` (default: the active checkout)."""
    checkout = root if root is not None else enclave_checkout_root()
    if checkout is None:
        logger.debug("No Enclave checkout found; identity is %s", UNKNOWN_IDENTITY)
        return UNKNOWN_IDENTITY

    from_file = _read_version_file(checkout / VERSION_FILE)
    if from_file:
        return from_file

    from_git = _git_identity(checkout)
    if from_git:
        return from_git

    return UNKNOWN_IDENTITY


def _read_version_file(path: Path) -> str | None:
    """Return the stripped content of ``path``, or None if it is missing or empty."""
    try:
        content = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Cannot read %s: %s", path, exc)
        return None
    return content or None


def git_env() -> dict[str, str]:
    """Return the current environment without git repository-location variables."""
    return {k: v for k, v in os.environ.items() if k not in GIT_LOCATION_VARS}


def _run_git(checkout: Path, *args: str) -> str | None:
    """Run a git command in ``checkout`` and return its stripped stdout.

    Returns None when git is unavailable, times out, or exits non-zero.
    Undecodable output bytes are replaced: callers only use a hex sha and
    whether the output is empty.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(checkout), *args],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=git_env(),
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.debug("git %s failed: %s", " ".join(args), exc)
        return None
    if result.returncode != 0:
        logger.debug(
            "git %s exited %d: %s", " ".join(args), result.returncode, result.stderr
        )
        return None
    return result.stdout.strip()


def _git_identity(checkout: Path) -> str | None:
    """Return the HEAD commit sha of ``checkout``, suffixed when the tree is dirty.

    A tree whose status cannot be read is reported as dirty, since it cannot be
    shown to match the commit.
    """
    toplevel = _run_git(checkout, "rev-parse", "--show-toplevel")
    if not toplevel or Path(toplevel).resolve() != checkout.resolve():
        logger.debug("%s is not the top level of a git repository", checkout)
        return None
    sha = _run_git(checkout, "rev-parse", "HEAD")
    if not sha:
        return None
    status = _run_git(checkout, "status", "--porcelain", "--untracked-files=no")
    if status is None or status:
        return f"{sha}{DIRTY_SUFFIX}"
    return sha
