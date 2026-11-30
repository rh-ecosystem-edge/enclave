"""Select and validate the metadata of each required unit in an external registry.

For every unit the installation needs, the candidates are the unit's metadata
images: the one tagged with the exact key first, then the others, newest build
first. A candidate is selected when every image the unit resolves to is present
at the location its own IDMS/ITMS give, without contacting upstream:

- catalog units are resolved with an oc-mirror dry-run against the catalog the
  candidate recorded, referenced by digest;
- OCP units are resolved with ``oc adm release info --idms-file`` on the release
  digest the candidate recorded, plus the graph image;
- image units are the listed images.

Every external command is run through :class:`Runner` so the procedure can be
tested without a registry.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from enclave.tools.cluster_resources import ENDPOINT_PLACEHOLDER, merge_mirror_sets
from enclave.tools.image_presence import (
    ImagePresenceError,
    PresenceResult,
    check_presence,
    load_mirror_rules,
    manifest_exists,
    read_mapping_sources,
    read_release_components,
)
from enclave.tools.unit_metadata import (
    METADATA_REPOSITORY,
    UnitMetadataError,
    read_meta,
)

COMMAND_TIMEOUT = 1800
RELEASE_REPOSITORY = "quay.io/openshift-release-dev/ocp-release"
# Registry-supplied strings used in local paths are checked against these.
TAG_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$")
DIGEST_PATTERN = re.compile(r"^sha256:[a-f0-9]{64}$")
REPOSITORY_NOT_FOUND_MARKERS = (
    "name unknown",
    "repository name not known",
    "not found",
    "404",
)


class ValidateUnitsError(RuntimeError):
    """Raised when an external command fails in an unexpected way."""


# Errors a malformed or hostile metadata image, or bad candidate content, can raise.
# They reject that candidate instead of aborting the validation of every unit.
CANDIDATE_ERRORS = (
    ValidateUnitsError,
    UnitMetadataError,
    ImagePresenceError,
    OSError,
    KeyError,
    IndexError,
    TypeError,
    AttributeError,
    ValueError,
    tarfile.TarError,
    yaml.YAMLError,
)


@dataclass
class Registry:
    """How to reach the external registry and the tools to use."""

    endpoint: str
    authfile: str
    cert_dir: str | None = None
    ca_bundle: str | None = None
    skopeo: str = "skopeo"
    oc: str = "oc"
    oc_mirror: str = "oc-mirror"
    parallel: int = 8


class Runner:
    """Run external commands; replaced in tests."""

    def __init__(self, registry: Registry) -> None:
        """Keep the registry settings used for every command."""
        self.registry = registry

    def run(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        """Run a command and return the completed process without raising."""
        env = dict(os.environ)
        if self.registry.ca_bundle:
            env["SSL_CERT_FILE"] = self.registry.ca_bundle
        try:
            return subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=COMMAND_TIMEOUT,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise ValidateUnitsError(f"timed out: {' '.join(command[:3])}") from exc

    def manifest_exists(self, location: str) -> bool:
        """Return whether the registry serves a manifest at ``location``."""
        return manifest_exists(
            location,
            self.registry.authfile,
            self.registry.cert_dir,
            self.registry.skopeo,
        )

    def check_presence(
        self, references: list[str], rules_files: list[Path]
    ) -> PresenceResult:
        """Check references against the mirror rules in ``rules_files``."""
        return check_presence(
            references,
            load_mirror_rules(rules_files),
            authfile=self.registry.authfile,
            cert_dir=self.registry.cert_dir,
            skopeo=self.registry.skopeo,
            parallel=self.registry.parallel,
        )


@dataclass
class UnitOutcome:
    """Validation outcome of one unit."""

    unit: str
    key: str
    selected_key: str | None = None
    directory: str | None = None
    rejected: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Whether a candidate was selected."""
        return self.selected_key is not None

    def to_dict(self) -> dict[str, Any]:
        """Return the outcome as a JSON-serializable dict."""
        return {
            "unit": self.unit,
            "key": self.key,
            "selected_key": self.selected_key,
            "exact": self.selected_key == self.key,
            "directory": self.directory,
            "rejected": self.rejected,
        }


def _skopeo_auth(registry: Registry) -> list[str]:
    args = ["--authfile", registry.authfile]
    if registry.cert_dir:
        args += ["--cert-dir", registry.cert_dir]
    return args


def list_metadata_tags(runner: Runner, unit: str) -> list[str]:
    """Return the metadata tags of a unit; an absent repository has none."""
    registry = runner.registry
    result = runner.run([
        registry.skopeo,
        "list-tags",
        *_skopeo_auth(registry),
        f"docker://{registry.endpoint}/{METADATA_REPOSITORY}/{unit}",
    ])
    if result.returncode != 0:
        stderr = result.stderr.strip()
        if any(m in stderr.lower() for m in REPOSITORY_NOT_FOUND_MARKERS):
            return []
        raise ValidateUnitsError(
            f"cannot list the metadata of {unit} in {registry.endpoint}: "
            f"{stderr.splitlines()[-1] if stderr else 'skopeo failed'}"
        )
    try:
        return list(json.loads(result.stdout).get("Tags") or [])
    except (json.JSONDecodeError, AttributeError) as exc:
        raise ValidateUnitsError(
            f"unexpected list-tags output for {unit}: {exc}"
        ) from exc


def fetch_metadata(
    runner: Runner, unit: str, tag: str, destination: Path
) -> dict[str, Any]:
    """Download a unit metadata image and unpack it to ``destination``."""
    registry = runner.registry
    with tempfile.TemporaryDirectory() as tmp:
        image_dir = Path(tmp) / "image"
        result = runner.run([
            registry.skopeo,
            "copy",
            "--src-authfile",
            registry.authfile,
            *(["--src-cert-dir", registry.cert_dir] if registry.cert_dir else []),
            f"docker://{registry.endpoint}/{METADATA_REPOSITORY}/{unit}:{tag}",
            f"dir:{image_dir}",
        ])
        if result.returncode != 0:
            raise ValidateUnitsError(
                f"cannot fetch metadata {unit}:{tag}: {result.stderr.strip()}"
            )
        manifest = json.loads((image_dir / "manifest.json").read_text(encoding="utf-8"))
        digest = manifest["layers"][0]["digest"]
        if not isinstance(digest, str) or not DIGEST_PATTERN.match(digest):
            raise ValidateUnitsError(f"unexpected layer digest in {unit}:{tag}")
        layer = image_dir / digest.removeprefix("sha256:")
        if destination.exists():
            shutil.rmtree(destination)
        destination.mkdir(parents=True)
        with tarfile.open(layer, mode="r:gz") as tar:
            tar.extractall(destination, filter="data")
    return read_meta(destination / "meta.json")


def _mirror_rules_files(unit_dir: Path, endpoint: str, work: Path) -> tuple[Path, Path]:
    """Write the candidate's IDMS/ITMS, endpoint substituted and sources blocked.

    Returns the file with both kinds and the file with only the IDMS.
    """
    docs: list[dict[str, Any]] = []
    for path in sorted((unit_dir / "cluster-resources").glob("i[dt]ms-*.yaml")):
        text = path.read_text(encoding="utf-8").replace(ENDPOINT_PLACEHOLDER, endpoint)
        docs += [d for d in yaml.safe_load_all(text) if isinstance(d, dict)]
    merged = merge_mirror_sets(docs)
    rules = work / "mirror-sets.yaml"
    rules.write_text(
        yaml.safe_dump_all(merged["idms"] + merged["itms"], sort_keys=False),
        encoding="utf-8",
    )
    idms = work / "idms.yaml"
    idms.write_text(
        yaml.safe_dump_all(merged["idms"], sort_keys=False), encoding="utf-8"
    )
    return rules, idms


def resolve_catalog(runner: Runner, meta: dict[str, Any], work: Path) -> list[str]:
    """Resolve a catalog unit with an oc-mirror dry-run against its recorded catalog."""
    registry = runner.registry
    catalog = meta.get("catalog") or {}
    imageset = copy.deepcopy(meta["imageset"])
    for entry in imageset["mirror"].get("operators", []):
        entry["catalog"] = (
            f"{registry.endpoint}/{catalog['target_catalog']}@{catalog['digest']}"
        )
        entry["targetTag"] = meta["key"]
    config = work / "imageset.yaml"
    config.write_text(yaml.safe_dump(imageset, sort_keys=False), encoding="utf-8")
    workspace = work / "dry-run"
    result = runner.run([
        registry.oc_mirror,
        "--v2",
        "--dry-run",
        "--authfile",
        registry.authfile,
        "-c",
        str(config),
        "--workspace",
        f"file://{workspace}",
        "--cache-dir",
        str(work / "cache"),
        f"docker://{registry.endpoint}",
    ])
    mapping = workspace / "working-dir" / "dry-run" / "mapping.txt"
    if result.returncode != 0 or not mapping.is_file():
        raise ValidateUnitsError(
            f"oc-mirror dry-run failed: {result.stderr.strip()[-500:]}"
        )
    return read_mapping_sources(mapping)


def resolve_release(
    runner: Runner, meta: dict[str, Any], idms: Path, work: Path
) -> list[str]:
    """Resolve an OCP unit from its recorded release digest, through its IDMS."""
    registry = runner.registry
    release = f"{RELEASE_REPOSITORY}@{meta['release']['digest']}"
    result = runner.run([
        registry.oc,
        "adm",
        "release",
        "info",
        f"--registry-config={registry.authfile}",
        f"--idms-file={idms}",
        release,
        "-o",
        "json",
    ])
    if result.returncode != 0:
        raise ValidateUnitsError(
            f"oc adm release info failed: {result.stderr.strip()[-500:]}"
        )
    info = work / "release-info.json"
    info.write_text(result.stdout, encoding="utf-8")
    return [release, *read_release_components(info)]


def resolve_images(meta: dict[str, Any]) -> list[str]:
    """Return the images an image unit lists."""
    mirror = meta["imageset"]["mirror"]
    blocked = {i["name"] for i in mirror.get("blockedImages", [])}
    return [
        i["name"]
        for i in mirror.get("additionalImages", [])
        if i["name"] not in blocked
    ]


def _resolve(
    runner: Runner, kind: str, meta: dict[str, Any], idms: Path, work: Path
) -> list[str]:
    """Return the source references a candidate resolves to."""
    if kind == "catalog":
        return resolve_catalog(runner, meta, work)
    if kind == "ocp":
        return resolve_release(runner, meta, idms, work)
    return resolve_images(meta)


def check_candidate(
    runner: Runner, kind: str, meta: dict[str, Any], unit_dir: Path, work: Path
) -> str | None:
    """Return why a candidate is rejected, or None when it is valid."""
    work.mkdir(parents=True, exist_ok=True)
    try:
        rules, idms = _mirror_rules_files(unit_dir, runner.registry.endpoint, work)
    except CANDIDATE_ERRORS as exc:
        return f"invalid candidate: {exc}"
    try:
        references = _resolve(runner, kind, meta, idms, work)
    except CANDIDATE_ERRORS as exc:
        return f"cannot resolve images: {exc}"
    graph = meta.get("graph_image_digest")
    if (
        kind == "ocp"
        and graph
        and not runner.manifest_exists(
            f"{runner.registry.endpoint}/openshift/graph-image@{graph}"
        )
    ):
        return "graph image missing"
    try:
        result = runner.check_presence(references, [rules])
    except CANDIDATE_ERRORS as exc:
        return f"invalid candidate: {exc}"
    return _presence_reason(result)


def _presence_reason(result: PresenceResult) -> str | None:
    """Return why a presence check rejects a candidate, or None."""
    if result.errors:
        reference, cause = next(iter(sorted(result.errors.items())))
        return (
            f"{len(result.errors)} images could not be checked (registry access: "
            f"{cause}; first: {reference})"
        )
    if not result.ok:
        problems = [f"missing {r}" for r in result.missing[:3]]
        problems += [f"unmapped {r}" for r in result.unmapped[:3]]
        total = len(result.missing) + len(result.unmapped)
        return f"{total} images not available ({', '.join(problems)})"
    return None


def validate_unit(runner: Runner, unit: dict[str, Any], work: Path) -> UnitOutcome:
    """Select the first valid metadata candidate of a unit."""
    name, key, kind = unit["name"], unit["key"], unit["kind"]
    outcome = UnitOutcome(unit=name, key=key)
    tags = list_metadata_tags(runner, name)
    candidates: list[tuple[str, Path, dict[str, Any]]] = []
    for tag in tags:
        if not TAG_PATTERN.match(tag):
            outcome.rejected[tag] = "invalid tag name"
            continue
        directory = work / name / tag
        try:
            meta = fetch_metadata(runner, name, tag, directory)
        except CANDIDATE_ERRORS as exc:
            outcome.rejected[tag] = f"unreadable metadata: {exc}"
            continue
        candidates.append((tag, directory, meta))
    # Exact key first, then the newest builds (two stable sorts).
    candidates.sort(key=lambda c: str(c[2].get("built_at", "")), reverse=True)
    candidates.sort(key=lambda c: c[0] != key)

    for tag, directory, meta in candidates:
        reason = check_candidate(
            runner, kind, meta, directory, work / name / f"{tag}.check"
        )
        if reason is None:
            outcome.selected_key = tag
            outcome.directory = str(directory)
            break
        outcome.rejected[tag] = reason
    return outcome


def validate_units(
    runner: Runner, units: list[dict[str, Any]], work: Path
) -> list[UnitOutcome]:
    """Validate every unit and return the outcomes."""
    return [validate_unit(runner, unit, work) for unit in units]
