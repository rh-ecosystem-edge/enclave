"""Read OLM and catalog evidence from OpenShift."""

import json
import os
import re
import shutil
import subprocess
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import quote, urlencode

from enclave.utils import run_oc_command

JsonObject = dict[str, Any]


class Snapshot:
    """Read API lists and collect errors by report section."""

    def __init__(self) -> None:
        """Start with no collection errors."""
        self.errors: dict[str, dict[str, str]] = {}

    def error(self, section: str, message: str) -> None:
        """Record that an API list query failed."""
        self.errors[section] = {"code": "query_failed", "message": message}

    def items(
        self, section: str, endpoint: str, **selectors: str
    ) -> list[JsonObject] | None:
        """Return the items of a read-only GET, or record why they are unavailable."""
        if selectors:
            endpoint += f"?{urlencode(selectors)}"
        try:
            result = run_oc_command(["oc", "get", "--raw", endpoint])
        except OSError as exc:
            self.error(section, str(exc))
            return None
        if result.returncode != 0:
            self.error(
                section, result.stderr.strip() or f"oc exited {result.returncode}"
            )
            return None
        try:
            items = json.loads(result.stdout)["items"]
        except (json.JSONDecodeError, KeyError, TypeError) as exc:
            self.error(section, f"Unexpected API response: {exc}")
            return None
        if not isinstance(items, list) or not all(
            isinstance(item, dict) for item in items
        ):
            self.error(section, "API response items are not an array of objects")
            return None
        return items


def olm_endpoint(namespace: str, resource: str) -> str:
    """Return the OLM v0 API path for a namespaced resource."""
    return f"/apis/operators.coreos.com/v1alpha1/namespaces/{quote(namespace, safe='')}/{resource}"


def _catalog_pods(pods: list[JsonObject]) -> list[JsonObject]:
    """Summarize the running catalog containers and their image IDs."""
    return [
        {
            "name": pod["metadata"]["name"],
            "terminating": bool(pod["metadata"].get("deletionTimestamp")),
            "containers": [
                {
                    "name": container["name"],
                    "image": container.get("image"),
                    "image_id": container.get("imageID"),
                    "ready": container.get("ready", False),
                    "state": list((container.get("state") or {}).keys()),
                }
                for container in (pod.get("status") or {}).get("containerStatuses", [])
            ],
        }
        for pod in pods
    ]


def read_catalog(
    snapshot: Snapshot, source: str, namespace: str, package: str
) -> JsonObject:
    """Summarize the selected catalog, its pods, and visible package channels."""
    sources = snapshot.items(
        "catalog.source",
        olm_endpoint(namespace, "catalogsources"),
        fieldSelector=f"metadata.name={source}",
    )
    pods = snapshot.items(
        "catalog.pods",
        f"/api/v1/namespaces/{quote(namespace, safe='')}/pods",
        labelSelector=f"olm.catalogSource={source}",
    )
    manifests = snapshot.items(
        "catalog.packages",
        f"/apis/packages.operators.coreos.com/v1/namespaces/{quote(namespace, safe='')}/packagemanifests",
        fieldSelector=f"metadata.name={package}",
    )
    source_data = (sources or [{}])[0]
    status = source_data.get("status") or {}
    return {
        "name": source,
        "namespace": namespace,
        "present": bool(sources) if sources is not None else None,
        "image": (source_data.get("spec") or {}).get("image"),
        "state": (status.get("connectionState") or {}).get("lastObservedState"),
        "reason": status.get("reason"),
        "message": status.get("message"),
        "pods": _catalog_pods(pods) if pods is not None else None,
        "packages": [
            {
                "source": data.get("catalogSource"),
                "source_namespace": data.get("catalogSourceNamespace"),
                "channels": [
                    {"name": channel["name"], "head_csv": channel.get("currentCSV")}
                    for channel in data.get("channels") or []
                ],
            }
            for manifest in manifests
            if (data := manifest.get("status"))
        ]
        if manifests is not None
        else None,
    }


class CatalogGraphError(RuntimeError):
    """Raised when the served catalog graph cannot be inspected."""


def _served_image(catalog: JsonObject) -> str:
    """Identify a single pullable catalog image from ready, non-terminating pods."""
    servers = [
        container
        for pod in catalog["pods"] or []
        if not pod["terminating"]
        for container in pod["containers"]
        if container["name"] == "registry-server" and container["ready"]
    ]
    images = {
        (container["image_id"] or "").split("://", 1)[-1] for container in servers
    }
    if len(images) != 1:
        raise CatalogGraphError("no unique served image across ready catalog pods")
    image = images.pop()
    if re.fullmatch(r"[\w][\w./:-]*@sha256:[a-f0-9]{64}", image) is None:
        raise CatalogGraphError(
            "ready catalog pods did not report a pullable image digest"
        )
    return image


def _opm_environment(
    working_dir: Path, registry: str, stack: ExitStack
) -> dict[str, str]:
    """Configure registry access for the opm process."""
    ca = working_dir / "data/quay-rootCA/rootCA.pem"
    if not ca.is_file():
        raise CatalogGraphError(f"Mirror CA not found: {ca}")
    pull_secret = working_dir / "config/pull-secret.internal.json"
    try:
        with pull_secret.open(encoding="utf-8") as stream:
            auth = json.load(stream)["auths"][registry]["auth"]
    except OSError as exc:
        raise CatalogGraphError(f"Cannot read {pull_secret}: {exc.strerror}") from exc
    except (json.JSONDecodeError, UnicodeError) as exc:
        raise CatalogGraphError(f"Cannot parse {pull_secret} as JSON") from exc
    except (KeyError, TypeError) as exc:
        raise CatalogGraphError(
            f"No mirror credentials for {registry} in {pull_secret}"
        ) from exc
    if not isinstance(auth, str) or not auth.strip():
        raise CatalogGraphError(
            f"No mirror credentials for {registry} in {pull_secret}"
        )

    try:
        directory = stack.enter_context(TemporaryDirectory(prefix="enclave-opm-"))
        # Some opm builds look for config.json even with REGISTRY_AUTH_FILE set.
        auth_file = Path(directory) / "config.json"
        with auth_file.open("x", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump({"auths": {registry.lower(): {"auth": auth}}}, stream)
    except OSError as exc:
        raise CatalogGraphError(
            f"Could not configure registry authentication: {exc.strerror}"
        ) from exc
    return {
        **os.environ,
        "SSL_CERT_FILE": str(ca),
        "DOCKER_CONFIG": directory,
        "REGISTRY_AUTH_FILE": str(auth_file),
    }


def _render_channel(
    image: str, package: str, channel: str, working_dir: Path, registry: str
) -> JsonObject | None:
    """Find an OLM channel record in opm's stream of JSON objects."""
    bin_dir = working_dir / "bin"
    opm = shutil.which("opm", path=str(bin_dir)) or "opm"
    with ExitStack() as stack:
        env = _opm_environment(working_dir, registry, stack)
        try:
            result = subprocess.run(
                [opm, "render", "-o", "json", "--", image],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
                env=env,
            )
        except FileNotFoundError as exc:
            raise CatalogGraphError(
                f"opm is not available in {bin_dir} or on PATH"
            ) from exc
        except OSError as exc:
            raise CatalogGraphError(f"could not run opm: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise CatalogGraphError("opm render timed out after 180 seconds") from exc
    if result.returncode != 0:
        raise CatalogGraphError(
            result.stderr.strip() or f"opm exited {result.returncode}"
        )

    decoder = json.JSONDecoder()
    next_record = re.compile(r"\S")
    offset = 0
    while match := next_record.search(result.stdout, offset):
        try:
            record, offset = decoder.raw_decode(result.stdout, match.start())
        except json.JSONDecodeError as exc:
            raise CatalogGraphError(f"invalid JSON from opm: {exc}") from exc
        if (
            isinstance(record, dict)
            and record.get("schema") == "olm.channel"
            and record.get("package") == package
            and record.get("name") == channel
        ):
            return record
    return None


def read_catalog_graph(
    catalog: JsonObject,
    package: str,
    channel: str,
    targets: set[str],
    working_dir: Path,
    registry: str,
) -> JsonObject:
    """Summarize the FBC entries and target membership in the served image."""
    image = _served_image(catalog)
    host, separator, _ = image.partition("/")
    if not separator or host.lower() != registry.lower():
        raise CatalogGraphError(
            f"Catalog image registry {host!r} does not match the Enclave mirror {registry}."
        )
    record = _render_channel(image, package, channel, working_dir, registry)
    raw_entries = (record or {}).get("entries", [])
    if not isinstance(raw_entries, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
        for entry in raw_entries
    ):
        raise CatalogGraphError("opm returned invalid channel entries")
    entries = [
        {
            "name": entry["name"],
            "replaces": entry.get("replaces"),
            "skips": entry.get("skips") or [],
            "skip_range": entry.get("skipRange"),
        }
        for entry in raw_entries
    ]
    return {
        "image": image,
        "package": package,
        "channel": channel,
        "channel_present": record is not None,
        "target_csvs_in_channel": sorted(
            targets.intersection(entry["name"] for entry in entries)
        ),
        "entries": entries,
    }
