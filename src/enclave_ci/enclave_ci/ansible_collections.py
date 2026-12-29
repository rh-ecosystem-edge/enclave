"""Install CI collections with a temporary fallback for public Galaxy API 503s.

Use the caller's normal Galaxy operation first. During the outage, fetch a
previously published Enclave OCI artifact and stage only the regular collection
archives named and hashed by this checkout. Ansible resolves those local files
offline with its normal dependency checks.
"""

import argparse
import hashlib
import json
import posixpath
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

# Published from Enclave main by https://github.com/rh-ecosystem-edge/enclave/actions/runs/51913660366
ARTIFACT = (
    "docker://quay.io/edge-infrastructure/enclave"
    "@sha256:03e554dc53afec704992b5e4b5bd2737222314e952611c64916b693edc72dd39"
)
LAYER = "a0d0ef91d866b1a61e36a0cbcfe62661105be94d06df2cdc96211e6243e0423e"
FALLBACK_LOCK = Path(__file__).with_name("ansible_collections_fallback.sha256")

CHECKSUM = re.compile(
    r"([a-f0-9]{64}) \*collections/([a-z0-9_]+-[a-z0-9_]+-"
    r"(\d+\.\d+\.\d+)\.tar\.gz)"
)
GALAXY_OUTAGE_1 = (
    "[ERROR]: Error when finding available api versions from default "
    "(https://galaxy.ansible.com) (HTTP Code: 503, Message: Service Unavailable)"
)
GALAXY_OUTAGE_2 = (
    "ERROR! Error when finding available api versions from default "
    "(https://galaxy.ansible.com) (HTTP Code: 503, Message: Service Unavailable)"
)

class CollectionFallbackError(Exception):
    """The published artifact cannot satisfy the checkout's collection pins."""


def _read_lock(path: Path) -> dict[str, tuple[str, str]]:
    """Read exact archive names, versions and checksums from a checkout lock."""
    archives = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = CHECKSUM.fullmatch(line)
        if match is None:
            raise CollectionFallbackError(f"{path}: invalid collection checksum line")
        digest, name, version = match.groups()
        if name in archives:
            raise CollectionFallbackError(f"{path}: duplicate entry for {name}")
        archives[name] = (digest, version)
    if not archives:
        raise CollectionFallbackError(f"{path}: empty collection checksum lock")
    return archives


def _locked_archives(checkout: Path) -> dict[str, tuple[str, str]]:
    """Keep fallback pins in sync with the current checkout's direct requirements."""
    direct = _read_lock(checkout / "ansible_collections.sha256")
    transitive = _read_lock(FALLBACK_LOCK)
    with (checkout / "ansible_collections.txt").open(encoding="utf-8") as stream:
        requirements = yaml.safe_load(stream)
    if not isinstance(requirements, dict) or not isinstance(
        rows := requirements.get("collections"), list
    ):
        raise CollectionFallbackError(
            "Expected pinned collections in ansible_collections.txt"
        )
    wanted = []
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"name", "version"}:
            raise CollectionFallbackError(
                "Expected only collection name and version pins"
            )
        name, version = row["name"], row["version"]
        if not isinstance(name, str) or not isinstance(version, str):
            raise CollectionFallbackError(
                "Expected string collection names and versions"
            )
        wanted.append(f"{name.replace('.', '-')}-{version}.tar.gz")
    if len(wanted) != len(direct) or set(wanted) != direct.keys():
        raise CollectionFallbackError(
            "ansible_collections.sha256 does not match ansible_collections.txt"
        )
    if direct.keys() & transitive.keys():
        raise CollectionFallbackError(
            "Direct and fallback locks contain the same archive"
        )
    return direct | transitive


def _stage_collections(
    layer: Path, stage: Path, archives: dict[str, tuple[str, str]]
) -> None:
    """Copy verified regular members by exact path and write local requirements."""
    expected = {
        f"collections/{name}": (name, digest) for name, (digest, _) in archives.items()
    }
    seen: set[str] = set()
    with tarfile.open(layer, "r|gz") as archive:
        for member in archive:
            path = posixpath.normpath(member.name)
            if path not in expected:
                continue
            if member.name != f"./{path}" or path in seen:
                raise CollectionFallbackError(f"Ambiguous archive entry for {path}")
            if (
                member.type not in {tarfile.REGTYPE, tarfile.AREGTYPE}
                or member.issparse()
            ):
                raise CollectionFallbackError(f"Expected a regular archive for {path}")
            name, digest = expected[path]
            source = archive.extractfile(member)
            if source is None:
                raise CollectionFallbackError(f"Unable to read archive entry {path}")
            staged = stage / name
            with source, staged.open("xb") as dest:
                shutil.copyfileobj(source, dest)
            with staged.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise CollectionFallbackError(f"Checksum mismatch for {path}")
            seen.add(path)
    if missing := sorted(expected.keys() - seen):
        raise CollectionFallbackError(
            f"Missing collection archives: {', '.join(missing)}"
        )
    # A JSON document is valid YAML. Build it from the checkout's verified pins.
    (stage / "requirements.yml").write_text(
        json.dumps({
            "collections": [
                {"name": name, "version": version}
                for name, (_, version) in archives.items()
            ]
        }),
        encoding="utf-8",
    )


def _install_fallback(checkout: Path) -> None:
    """Install the pinned OCI snapshot from a disposable private directory."""
    archives = _locked_archives(checkout)
    with TemporaryDirectory(prefix="enclave-ci-collections-") as tmp:
        root = Path(tmp)
        oci = root / "oci"
        stage = root / "collections"
        stage.mkdir()
        subprocess.run(
            [
                "skopeo",
                "copy",
                "--src-no-creds",
                "--preserve-digests",
                ARTIFACT,
                f"dir:{oci}",
            ],
            check=True,
        )
        _stage_collections(oci / LAYER, stage, archives)
        subprocess.run(
            [
                "ansible-galaxy",
                "collection",
                "install",
                "-r",
                "requirements.yml",
                "--offline",
            ],
            cwd=stage,
            check=True,
        )


def _install(checkout: Path, download: bool) -> int:
    """Keep each caller's healthy path and recover only the observed API failure."""
    operation = (
        ["download", "--download-path", "collections"] if download else ["install"]
    )
    galaxy = subprocess.run(
        ["ansible-galaxy", "collection", *operation, "-r", "ansible_collections.txt"],
        cwd=checkout,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    sys.stdout.write(galaxy.stdout)
    sys.stdout.flush()
    if galaxy.returncode:
        diagnostics = [
            line
            for line in galaxy.stdout.splitlines()
            if line.startswith(("[ERROR]:", "[WARNING]:", "ERROR!"))
        ]
        if (
            galaxy.returncode != 1 or
            diagnostics != [GALAXY_OUTAGE_1] or
            diagnostics != [GALAXY_OUTAGE_2]
        ):
            return galaxy.returncode
        sys.stderr.write(
            "Public Ansible Galaxy API returned HTTP 503. Trying the pinned Enclave artifact.\n"
        )
        _install_fallback(checkout)
    elif download:
        subprocess.run(
            ["sha256sum", "-c", "ansible_collections.sha256"], cwd=checkout, check=True
        )
        subprocess.run(
            [
                "ansible-galaxy",
                "collection",
                "install",
                "-r",
                "requirements.yml",
                "--offline",
            ],
            cwd=checkout / "collections",
            check=True,
        )
    return 0


def main() -> int:
    """Run the CI image or Landing Zone installer without requiring the CI CLI."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "checkout", type=Path, help="Directory containing the collection locks"
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Verify Galaxy downloads before installing offline",
    )
    args = parser.parse_args()
    try:
        return _install(args.checkout, args.download)
    except subprocess.CalledProcessError as exc:
        return exc.returncode
    except (CollectionFallbackError, OSError, tarfile.TarError, yaml.YAMLError) as exc:
        sys.stderr.write(f"Unable to install CI collections: {exc}\n")
        return 1


if __name__ == "__main__":
    sys.exit(main())
