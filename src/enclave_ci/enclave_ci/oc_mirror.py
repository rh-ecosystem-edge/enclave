"""Run a verified oc-mirror release to produce a filtered catalog.

1. Find an archive that matches the pinned SHA-256. Look for
   `../dist/oc-mirror.tar.gz` relative to the supplied executable's directory,
   then check the checksum-keyed cache before downloading. Verify a download
   before replacing the cache entry.
   Reuse a supplied executable only if it matches the archive's `oc-mirror`
   member; otherwise extract that member into the working directory.
2. Use an explicit registry auth file when supplied. On Linux, inline
   credentials can instead be passed in a memory-backed file that the
   subprocess inherits and opens via `/proc/self/fd`.
3. Run `oc-mirror --v2 --dry-run` with the supplied imageset, a file destination,
   and a designated cache directory. The dry run writes the filtered file-based
   catalog without copying payload images. Return its `catalog-config`
   directory and fail if the command fails or produces zero or multiple
   filtered catalog directories.
"""

import hashlib
import os
import re
import shutil
import subprocess
import tarfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import cast

import requests


@dataclass(frozen=True)
class RegistryAuth:
    """An authentication path and any descriptor needed to read it."""

    path: Path
    pass_fds: tuple[int, ...] = ()


@contextmanager
def registry_auth(authfile: Path | None, pull_secret: str) -> Generator[RegistryAuth]:
    """Expose inline credentials to oc-mirror without writing them to disk."""
    if authfile is not None:
        yield RegistryAuth(authfile.resolve())
        return
    if not hasattr(os, "memfd_create"):
        raise OSError("Inline registry credentials require Linux; use --authfile")
    fd = os.memfd_create("oc-mirror-auth")
    with os.fdopen(fd, "w+", encoding="utf-8") as auth:
        auth.write(pull_secret)
        auth.seek(0)
        yield RegistryAuth(Path(f"/proc/self/fd/{fd}"), (fd,))


def _sha256(path: Path) -> str:
    """Return the hex-encoded SHA-256 checksum of a file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _download(url: str, checksum: str, archive: Path) -> None:
    """Replace the destination archive only after verifying the downloaded checksum."""
    archive.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=archive.parent, delete_on_close=False) as download:
        with requests.get(url, stream=True, timeout=(15, 120)) as response:
            response.raise_for_status()
            for chunk in response.iter_content(chunk_size=1024 * 1024):
                download.write(chunk)
        download.close()
        received = Path(download.name)
        if _sha256(received) != checksum:
            raise ValueError(f"SHA-256 mismatch for {url}")
        received.replace(archive)


def resolve_oc_mirror(
    url: str,
    checksum: str,
    candidate: Path | None,
    cache: Path,
    work: Path,
    log: Callable[[str], None],
) -> Path:
    """Reuse a matching executable or extract the pinned, verified distribution."""
    checksum = checksum.removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("The oc-mirror pin must have a SHA-256 checksum")

    archive = cache / f"{checksum}.tar.gz"
    installed_archive = None
    if candidate is not None:
        installed_archive = candidate.parent.parent / "dist" / "oc-mirror.tar.gz"
    if (
        installed_archive is not None
        and installed_archive.is_file()
        and _sha256(installed_archive) == checksum
    ):
        archive = installed_archive
    elif not archive.is_file() or _sha256(archive) != checksum:
        log(f"Downloading pinned oc-mirror from {url}")
        _download(url, checksum, archive)

    with tarfile.open(archive, "r:gz") as distribution:
        member = distribution.getmember("oc-mirror")
        if (
            not member.isfile()
            or (executable := distribution.extractfile(member)) is None
        ):
            raise ValueError(f"No regular oc-mirror binary in {archive}")
        with executable:
            if (
                candidate is not None
                and candidate.is_file()
                and os.access(candidate, os.X_OK)
            ):
                digest = hashlib.file_digest(
                    cast("tarfile.ExFileObject", executable), "sha256"
                )
                if _sha256(candidate) == digest.hexdigest():
                    log(f"Using {candidate} (matches the pinned oc-mirror archive)")
                    return candidate
                executable.seek(0)
            if candidate is not None:
                log(
                    f"Cannot reuse {candidate}; using the executable from the pinned archive"
                )
            binary = work / "oc-mirror"
            with binary.open("wb") as stream:
                shutil.copyfileobj(executable, stream)
    binary.chmod(0o700)
    return binary


def filtered_catalog(
    binary: Path, imageset: Path, auth: RegistryAuth, work: Path, cache: Path
) -> Path:
    """Run a catalog-only dry run and return its filtered FBC directory."""
    mirror = work / "mirror"
    env = os.environ.copy()
    env.pop("OC_MIRROR_CACHE", None)
    subprocess.run(
        [
            str(binary),
            "--v2",
            "--dry-run",
            "--authfile",
            str(auth.path),
            "--cache-dir",
            str(cache),
            "-c",
            str(imageset),
            f"file://{mirror}",
        ],
        cwd=work,
        env=env,
        pass_fds=auth.pass_fds,
        check=True,
    )
    catalogs = list(
        mirror.glob(
            "working-dir/operator-catalogs/*/*/filtered-catalogs/*/catalog-config"
        )
    )
    if len(catalogs) != 1:
        raise ValueError(
            f"Expected one filtered catalog from oc-mirror; found {len(catalogs)}"
        )
    return catalogs[0]
