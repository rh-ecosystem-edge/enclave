"""Check that the images of a unit are present in the external registry.

Each source image reference is mapped to its pull location the way nodes do it:
digest references through ImageDigestMirrorSets, tag references through
ImageTagMirrorSets, using the longest matching source. The manifest at that
location is then requested from the registry with ``skopeo inspect --raw``.
An image whose repository no mirror set maps is reported as unmapped.
"""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SKOPEO_TIMEOUT = 120
OC_MIRROR_CACHE_PREFIX = "localhost:"
# skopeo stderr fragments that mean the manifest or repository does not exist.
NOT_FOUND_MARKERS = ("manifest unknown", "name unknown", "not found", "404")
PRESENT = "present"
MISSING = "missing"
ERROR = "error"


class ImagePresenceError(RuntimeError):
    """Raised when an input file cannot be read or parsed."""


@dataclass(frozen=True)
class MirrorRule:
    """One source with its mirrors, from an IDMS (digest) or ITMS (tag)."""

    source: str
    mirrors: tuple[str, ...]
    by_digest: bool


@dataclass
class PresenceResult:
    """Outcome of a presence check."""

    present: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unmapped: list[str] = field(default_factory=list)
    # Images the registry could not be asked about (access, TLS, outage), with the cause.
    errors: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """Whether every image is mapped and present."""
        return not self.missing and not self.unmapped and not self.errors

    def to_dict(self) -> dict[str, Any]:
        """Return the result as a JSON-serializable dict."""
        return {
            "present": len(self.present),
            "missing": sorted(self.missing),
            "unmapped": sorted(self.unmapped),
            "errors": dict(sorted(self.errors.items())),
        }


def load_mirror_rules(paths: list[Path]) -> list[MirrorRule]:
    """Read IDMS/ITMS objects (YAML streams) and return their rules."""
    rules: list[MirrorRule] = []
    for path in paths:
        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8")))
        except (OSError, yaml.YAMLError) as exc:
            raise ImagePresenceError(f"cannot read mirror sets {path}: {exc}") from exc
        objects: list[Any] = []
        for doc in docs:
            if isinstance(doc, dict) and isinstance(doc.get("items"), list):
                objects.extend(doc["items"])
            else:
                objects.append(doc)
        for doc in objects:
            if not isinstance(doc, dict):
                continue
            spec = doc.get("spec") or {}
            if doc.get("kind") == "ImageDigestMirrorSet":
                entries, by_digest = spec.get("imageDigestMirrors") or [], True
            elif doc.get("kind") == "ImageTagMirrorSet":
                entries, by_digest = spec.get("imageTagMirrors") or [], False
            else:
                continue
            rules.extend(
                MirrorRule(
                    source=entry["source"],
                    mirrors=tuple(entry.get("mirrors") or ()),
                    by_digest=by_digest,
                )
                for entry in entries
                if entry.get("mirrors")
            )
    return rules


def split_reference(reference: str) -> tuple[str, str]:
    """Split an image reference into repository and ``@digest`` or ``:tag`` suffix."""
    if "@" in reference:
        repository, digest = reference.split("@", 1)
        # A tag next to the digest (repo:tag@digest) is not part of the repository.
        if repository.rfind(":") > repository.rfind("/"):
            repository = repository[: repository.rfind(":")]
        return repository, f"@{digest}"
    slash = reference.rfind("/")
    colon = reference.rfind(":")
    if colon > slash:
        return reference[:colon], reference[colon:]
    return reference, ":latest"


def pull_location(reference: str, rules: list[MirrorRule]) -> str | None:
    """Return where a node pulls ``reference`` from, or None if no rule maps it."""
    repository, suffix = split_reference(reference)
    by_digest = suffix.startswith("@")
    candidates = [
        rule
        for rule in rules
        if rule.by_digest == by_digest
        and (repository == rule.source or repository.startswith(rule.source + "/"))
    ]
    if not candidates:
        return None
    rule = max(candidates, key=lambda r: len(r.source))
    return rule.mirrors[0] + repository[len(rule.source) :] + suffix


def read_mapping_sources(path: Path) -> list[str]:
    """Return the source references of an oc-mirror dry-run ``mapping.txt``.

    Lines that involve oc-mirror's internal cache registry (the catalog itself
    being rebuilt) are skipped.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ImagePresenceError(f"cannot read {path}: {exc}") from exc
    sources: list[str] = []
    for line in lines:
        if "=" not in line:
            continue
        source, destination = (
            part.removeprefix("docker://") for part in line.split("=", 1)
        )
        if source.startswith(OC_MIRROR_CACHE_PREFIX) or destination.startswith(
            OC_MIRROR_CACHE_PREFIX
        ):
            continue
        sources.append(source)
    return sources


def read_release_components(path: Path) -> list[str]:
    """Return the component images of ``oc adm release info -o json`` output."""
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ImagePresenceError(f"cannot read release info {path}: {exc}") from exc
    tags = (info.get("references") or {}).get("spec", {}).get("tags") or []
    return sorted({tag["from"]["name"] for tag in tags if tag.get("from")})


def probe_manifest(
    location: str, authfile: str | None, cert_dir: str | None, skopeo: str
) -> tuple[str, str]:
    """Ask the registry for the manifest at ``location``.

    Returns ``(PRESENT, "")``, ``(MISSING, "")`` when the registry reports that the
    manifest or repository does not exist, or ``(ERROR, cause)`` when the registry
    could not answer (access denied, TLS, outage, timeout, no skopeo).
    """
    command = [skopeo, "inspect", "--raw"]
    if authfile:
        command += ["--authfile", authfile]
    if cert_dir:
        command += ["--cert-dir", cert_dir]
    command.append(f"docker://{location}")
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=SKOPEO_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return ERROR, f"timed out after {SKOPEO_TIMEOUT}s"
    except OSError as exc:
        return ERROR, str(exc)
    if result.returncode == 0:
        return PRESENT, ""
    stderr = (result.stderr or "").strip()
    if any(marker in stderr.lower() for marker in NOT_FOUND_MARKERS):
        return MISSING, ""
    return ERROR, stderr.splitlines()[
        -1
    ] if stderr else f"skopeo exit {result.returncode}"


def manifest_exists(
    location: str, authfile: str | None, cert_dir: str | None, skopeo: str
) -> bool:
    """Return whether the registry serves a manifest at ``location``."""
    return probe_manifest(location, authfile, cert_dir, skopeo)[0] == PRESENT


def check_presence(
    references: list[str],
    rules: list[MirrorRule],
    *,
    authfile: str | None = None,
    cert_dir: str | None = None,
    skopeo: str = "skopeo",
    parallel: int = 8,
) -> PresenceResult:
    """Map every reference and check that its manifest exists at the pull location."""
    result = PresenceResult()
    locations: dict[str, str] = {}
    for reference in sorted(set(references)):
        location = pull_location(reference, rules)
        if location is None:
            result.unmapped.append(reference)
        else:
            locations[reference] = location

    with ThreadPoolExecutor(max_workers=max(1, parallel)) as executor:
        outcomes = executor.map(
            lambda item: (
                item[0],
                probe_manifest(item[1], authfile, cert_dir, skopeo),
            ),
            locations.items(),
        )
        for reference, (status, cause) in outcomes:
            if status == PRESENT:
                result.present.append(reference)
            elif status == MISSING:
                result.missing.append(reference)
            else:
                result.errors[reference] = cause
    return result
