"""Check disconnected operator upgrade paths in the filtered catalogs.

1. Read the core and plugin pins from the baseline Git commit and the working
   tree. Render the operator-only upgrade imagesets using each side's templates
   and catalog settings. Skip a selection if both its pins and filter are
   unchanged.
2. Run a dry run with the pinned oc-mirror executable for each changed
   selection. Read the target channel's entries and use bundle metadata to match
   the target version to its CSV. Hub-managed pins must also match the configured
   CSV name. New pins and unchanged fleet pins only need a matching target bundle.
3. To check an upgrade, construct the starting CSV from the baseline's
   configured CSV name and version. Walk backward from the target CSVs toward
   that starting CSV. Follow `replaces` and `skips` by name, and use `skipRange`
   to match the baseline version and retained channel bundles by version.
   Prefer a route through explicit edges; otherwise report one feasible
   range-based route. This checks catalog reachability, which does not predict
   OLM's choice of hops or whether the upgrade will succeed on a cluster.
4. Report results per package. Fail on a missing target, a missing route, or a
   catalog collection or inspection error. If no route is found and a relevant
   range could not be evaluated, report an inconclusive warning.
5. For a pin covered by `upgradeFrom` (all of the operator's packages, or
   those in `upgradeFrom.packages`), require a baseline pin and that version in
   the `upgradeFrom` channel of the filtered catalog. When a pin changes channel
   and its baseline or target pin belongs to a `csvMirror` operator, require
   `upgradeFrom` to cover it with the baseline channel and version, so that
   Subscriptions still on the baseline channel stay resolvable.
6. Fail when a `csvMirror` package that the baseline mirrored is no longer
   mirrored, because its existing Subscription would stop resolving.
"""

import json
import os
import re
import subprocess
import tarfile
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from operator import eq, ge, gt, le, lt, ne
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import click
import requests
import semver
import yaml
from jinja2 import (
    BaseLoader,
    DictLoader,
    FileSystemLoader,
    StrictUndefined,
    TemplateError,
)
from jinja2.sandbox import SandboxedEnvironment

from enclave_ci.oc_mirror import (
    RegistryAuth,
    filtered_catalog,
    registry_auth,
    resolve_oc_mirror,
)
from enclave_ci.verify.common import Report

CORE = "defaults/operators.yaml"
CATALOGS = "defaults/catalogs.yaml"
CONTROL_BINARIES = "defaults/control_binaries.yaml"
CORE_IMAGESET = "imagesetconfiguration.yaml.j2"
PLUGIN_IMAGESET = "plugin-imageset.yaml.j2"
type Document = dict[str, Any]
type Outcome = Literal["PASS", "FAIL", "WARNING"]


@dataclass(frozen=True)
class Pin:
    """A pinned package in an operator catalog."""

    channel: str
    version: str
    csv_name: str
    requires_configured_csv: bool = True
    upgrade_from: tuple[str, str] | None = None
    requires_upgrade_from: bool = False

    @property
    def csv(self) -> str:
        """Return the configured starting CSV for the pinned version."""
        return f"{self.csv_name}.v{self.version.replace('+', '-')}"


def _pins(descriptor: Document) -> dict[str, Pin]:
    """Index operator pins by package, including explicitly mirrored CSV packages."""
    pins: dict[str, Pin] = {}
    installs_on_hub = descriptor.get("installOperators") is not False
    for operator in descriptor.get("operators", []):
        package = operator["name"]
        names = operator.get("csvNames") or [package]
        packages = {package: names[0]}
        csv_mirror = bool(operator.get("csvMirror", False))
        if csv_mirror:
            packages.update({name: name for name in names if name != package})
        previous = operator.get("upgradeFrom") or {}
        upgrade_from = (previous["channel"], previous["version"]) if previous else None
        previous_packages = set(previous.get("packages") or packages)
        if unknown := previous_packages - packages.keys():
            raise ValueError(
                f"upgradeFrom packages {sorted(unknown)} are not mirrored for "
                f"operator {package}"
            )
        for name, csv_name in packages.items():
            if name in pins:
                raise ValueError(f"Multiple pins for package {name}")
            pins[name] = Pin(
                operator["channel"],
                operator["version"],
                csv_name,
                requires_configured_csv=installs_on_hub,
                upgrade_from=upgrade_from if name in previous_packages else None,
                requires_upgrade_from=csv_mirror,
            )
    return pins


def _git(repo: Path, *args: str) -> str:
    """Run Git in the given checkout and return its standard output."""
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _document(text: str, source: str) -> Document:
    """Parse a YAML mapping and identify its source if the type is wrong."""
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise TypeError(f"Expected a YAML mapping in {source}")
    return data


def _base_descriptors(repo: Path, base: str) -> dict[str, Document]:
    """Read core and plugin descriptors from the base commit, keyed by path."""
    result = {}
    for source in _git(
        repo, "ls-tree", "-r", "-z", "--name-only", base, "--", CORE, "plugins"
    ).split("\0"):
        if source == CORE or source.endswith("/plugin.yaml"):
            result[source] = _document(_git(repo, "show", f"{base}:{source}"), source)
    return result


def _templates(loader: BaseLoader) -> SandboxedEnvironment:
    """Create a sandboxed YAML template environment with strict variable lookup."""
    templates = SandboxedEnvironment(
        loader=loader,
        undefined=StrictUndefined,
        trim_blocks=True,
        autoescape=False,
    )
    templates.filters["bool"] = bool
    return templates


def _imageset(
    templates: SandboxedEnvironment,
    source: str,
    descriptor: Document,
    catalogs: Document,
) -> Document:
    """Render the operator-only imageset for a disconnected upgrade."""
    if source == CORE:
        rendered = templates.get_template(CORE_IMAGESET).render(
            **catalogs,
            catalog_operators={"core": descriptor},
            openshift_versions=[],
            fresh=False,
        )
    else:
        certified = descriptor.get("catalog") == "certified"
        prefix = "certified_operator_catalog" if certified else "rh_operator_catalog"
        mirror_key = (
            "mirror_certified_rh_operator_catalog"
            if certified
            else "mirror_rh_operator_catalog"
        )
        rendered = templates.get_template(PLUGIN_IMAGESET).render(
            plugin=descriptor,
            catalog_image=catalogs[prefix],
            catalog_version=catalogs[f"{prefix}_version"],
            catalog_mirror=f"{catalogs[mirror_key]}-{descriptor['name']}",
            fresh=False,
        )
    imageset = _document(rendered, source)
    imageset["mirror"] = {"operators": imageset["mirror"]["operators"]}
    return imageset


def _catalog_records(catalog: Path, package: str) -> Iterator[Document]:
    """Yield a package's records from its filtered catalog JSON stream."""
    catalog_file = catalog / package / "catalog.json"
    if not catalog_file.is_file():
        return
    records = catalog_file.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    next_record = re.compile(r"\S")
    offset = 0
    while match := next_record.search(records, offset):
        record, offset = decoder.raw_decode(records, match.start())
        if isinstance(record, dict) and record.get("package") == package:
            yield record


@dataclass
class PackageGraph:
    """Channel entries and their package's bundle versions."""

    entries: dict[str, Document]
    versions: dict[str, str]

    @classmethod
    def load(cls, catalog: Path, package: str, channel: str) -> "PackageGraph":
        """Read one channel and its package's bundle records."""
        entries: dict[str, Document] = {}
        versions: dict[str, str] = {}
        for record in _catalog_records(catalog, package):
            if record["schema"] == "olm.channel" and record["name"] == channel:
                entries = {entry["name"]: entry for entry in record["entries"]}
            elif record["schema"] == "olm.bundle":
                for prop in record["properties"]:
                    if prop["type"] == "olm.package":
                        versions[record["name"]] = prop["value"]["version"]
        return cls(entries, versions)


_COMPARATORS: dict[str, Callable[[semver.Version, semver.Version], bool]] = {
    "": eq,
    "=": eq,
    "==": eq,
    "!": ne,
    "!=": ne,
    ">": gt,
    ">=": ge,
    "<": lt,
    "<=": le,
}


def _range_matches(expression: str, versions: dict[str, str]) -> set[str]:
    """Match OLM comparator ranges, leaving unsupported syntax inconclusive."""
    groups = []
    for clause in expression.split(" || "):
        comparisons = []
        tokens = re.sub(r"([<>=]) +(?=[0-9])", r"\1", clause).split(" ")
        for token in filter(None, tokens):
            match = re.fullmatch(r"([<>=!]*)([0-9].*)", token)
            if match is None or match[1] not in _COMPARATORS:
                raise ValueError(f"Unsupported skipRange: {expression!r}")
            comparisons.append((_COMPARATORS[match[1]], semver.Version.parse(match[2])))
        if not comparisons:
            raise ValueError(f"Empty clause in skipRange: {expression!r}")
        groups.append(comparisons)

    parsed = {csv: semver.Version.parse(version) for csv, version in versions.items()}
    return {
        csv
        for csv, version in parsed.items()
        if any(
            all(compare(version, bound) for compare, bound in group) for group in groups
        )
    }


def _assess_path(
    graph: PackageGraph, base: Pin, targets: set[str]
) -> tuple[Outcome, str]:
    """Assess reachability from the configured CSV through the retained bundles."""
    installed = base.csv
    versions = {
        csv: version for csv, version in graph.versions.items() if csv in graph.entries
    }
    versions[installed] = base.version
    pending: deque[tuple[tuple[str, ...], bool]] = deque(
        ((csv,), False) for csv in sorted(targets)
    )
    visited: set[tuple[str, bool]] = set()
    range_path: tuple[str, ...] = ()
    unsupported_ranges: set[str] = set()
    while pending:
        path, uses_range = pending.popleft()
        csv = path[-1]
        if csv == installed:
            if not uses_range:
                return "PASS", "upgrade path via replaces or skips"
            range_path = range_path or path
            continue
        if csv not in graph.entries or (csv, uses_range) in visited:
            continue
        visited.add((csv, uses_range))
        entry = graph.entries[csv]
        predecessors = [entry.get("replaces"), *(entry.get("skips") or [])]
        pending.extend(
            ((*path, predecessor), uses_range)
            for predecessor in filter(None, predecessors)
        )
        if skip_range := entry.get("skipRange"):
            try:
                matches = _range_matches(skip_range, versions)
            except ValueError:
                unsupported_ranges.add(skip_range)
            else:
                pending.extend(
                    ((*path, predecessor), True) for predecessor in sorted(matches)
                )

    if range_path:
        hops = " → ".join(versions.get(csv, csv) for csv in reversed(range_path))
        return (
            "PASS",
            (
                f"one feasible catalog route via skipRange: {hops}. "
                "OLM may select different hops."
            ),
        )
    if unsupported_ranges:
        return (
            "WARNING",
            "upgrade path inconclusive: could not evaluate skipRange: "
            + ", ".join(sorted(unsupported_ranges)),
        )
    ranges = sorted({
        graph.entries[csv]["skipRange"]
        for csv in targets
        if graph.entries[csv].get("skipRange")
    })
    detail = f"; target skipRange: {', '.join(ranges)}" if ranges else ""
    return "FAIL", f"no upgrade path{detail}"


def _upgrade_from_finding(
    catalog: Path, package: str, base: Pin | None, target: Pin
) -> str | None:
    """Explain why the pin's upgradeFrom cannot keep the previous channel served."""
    if (
        base is not None
        and (base.requires_upgrade_from or target.requires_upgrade_from)
        and base.channel != target.channel
        and target.upgrade_from != (base.channel, base.version)
    ):
        return (
            f"channel changes from {base.channel}; upgradeFrom must cover this "
            f"package with channel {base.channel} and version {base.version} so "
            f"that Subscriptions still on {base.channel} stay resolvable"
        )
    if target.upgrade_from is None:
        return None
    channel, version = target.upgrade_from
    if channel == target.channel:
        return f"upgradeFrom channel {channel} matches the target channel"
    if base is None:
        return f"{package} has no baseline pin; leave it out of upgradeFrom.packages"
    previous = PackageGraph.load(catalog, package, channel)
    if not any(previous.versions.get(csv) == version for csv in previous.entries):
        return f"upgradeFrom version {version} is missing from channel {channel}"
    return None


def _check_pin(
    catalog: Path, package: str, base: Pin | None, target: Pin
) -> tuple[Outcome, str]:
    """Check target bundle availability and reachability from the baseline CSV."""
    graph = PackageGraph.load(catalog, package, target.channel)
    target_csvs = {
        csv
        for csv in graph.entries
        if graph.versions.get(csv) == target.version
        and (not target.requires_configured_csv or csv == target.csv)
    }
    if not target_csvs:
        required = (
            f"configured target CSV {target.csv} for bundle version {target.version}"
            if target.requires_configured_csv
            else f"target bundle version {target.version}"
        )
        return (
            "FAIL",
            f"{required} is missing from channel {target.channel}",
        )
    if finding := _upgrade_from_finding(catalog, package, base, target):
        return "FAIL", finding
    if base is None:
        return "PASS", "new pin; target CSV present"
    if base.csv in target_csvs:
        return "PASS", "already at target; target CSV present"
    if (
        not target.requires_configured_csv
        and not base.requires_configured_csv
        and (base.channel, base.version, base.csv_name)
        == (target.channel, target.version, target.csv_name)
    ):
        return "PASS", "unchanged fleet pin; target bundle present"
    return _assess_path(graph, base, target_csvs)


def _inventory(repo: Path) -> Iterator[tuple[str, Document]]:
    """Yield core and plugin descriptors from the working tree with their paths."""
    for path in [repo / CORE, *sorted((repo / "plugins").rglob("plugin.yaml"))]:
        source = path.relative_to(repo).as_posix()
        yield source, _document(path.read_text(encoding="utf-8"), source)


@dataclass(frozen=True)
class CatalogSelection:
    """A core or plugin catalog selection with its baseline and proposed pins."""

    source: str
    old_pins: dict[str, Pin]
    pins: dict[str, Pin]
    imageset: Document


def _changed_catalogs(
    repo: Path, base: str, report: Report
) -> Iterator[CatalogSelection]:
    """Yield selections whose pins or rendered catalog filters differ from the base."""
    baseline = _base_descriptors(repo, base)
    catalogs = _document((repo / CATALOGS).read_text(encoding="utf-8"), CATALOGS)
    old_catalogs = _document(_git(repo, "show", f"{base}:{CATALOGS}"), CATALOGS)
    templates = _templates(FileSystemLoader(repo / "templates"))
    old_templates = _templates(
        DictLoader({
            name: _git(repo, "show", f"{base}:templates/{name}")
            for name in (CORE_IMAGESET, PLUGIN_IMAGESET)
        })
    )
    for source, descriptor in _inventory(repo):
        pins = _pins(descriptor)
        if not pins:
            continue
        imageset = _imageset(templates, source, descriptor, catalogs)
        old = baseline.get(source)
        old_pins = _pins(old) if old is not None else {}
        if (
            old is not None
            and pins == old_pins
            and imageset == _imageset(old_templates, source, old, old_catalogs)
        ):
            report.line(f"- SKIP: {source}: pins and catalog selection unchanged")
            continue
        yield CatalogSelection(source, old_pins, pins, imageset)


def _dropped_packages(old_pins: dict[str, Pin], pins: dict[str, Pin]) -> list[str]:
    """Describe csvMirror packages that the baseline mirrored and the target drops."""
    return [
        f"{package} ({old.version}, {old.channel}): no longer mirrored; its "
        "existing Subscription would stop resolving, so keep it in csvNames"
        for package, old in sorted(old_pins.items())
        if old.requires_upgrade_from and package not in pins
    ]


def _baseline_drops(repo: Path, base: str) -> list[str]:
    """Describe dropped csvMirror packages across every baseline descriptor.

    Covers descriptors that lost their last operator or were deleted, which
    have no catalog selection to check.
    """
    current = dict(_inventory(repo))
    findings: list[str] = []
    for source, old in sorted(_base_descriptors(repo, base).items()):
        new = current.get(source)
        new_pins = _pins(new) if new is not None else {}
        findings.extend(
            f"{source}: {finding}"
            for finding in _dropped_packages(_pins(old), new_pins)
        )
    return findings


def _check_catalogs(
    selections: list[CatalogSelection],
    binary: Path,
    auth: RegistryAuth,
    work: Path,
    report: Report,
) -> bool:
    """Filter selected catalogs and report whether any package checks failed."""
    success = True
    for index, selection in enumerate(selections):
        scoped_work = work / f"catalog-{index}"
        scoped_work.mkdir()
        imageset = scoped_work / "imageset.yaml"
        imageset.write_text(yaml.safe_dump(selection.imageset), encoding="utf-8")
        report.line(f"\n**{selection.source}**")
        try:
            catalog = filtered_catalog(
                binary, imageset, auth, scoped_work, work / "registry-cache"
            )
            results = {
                package: _check_pin(
                    catalog, package, selection.old_pins.get(package), target
                )
                for package, target in selection.pins.items()
            }
        except (
            OSError,
            KeyError,
            TypeError,
            ValueError,
            subprocess.CalledProcessError,
        ) as exc:
            report.line(f"- ERROR: could not inspect filtered catalog: {exc}")
            success = False
            continue
        for package, (status, message) in results.items():
            old = selection.old_pins.get(package)
            start = f"{old.version} → " if old is not None else ""
            target = selection.pins[package]
            report.line(
                f"- {status}: {package} ({start}{target.version}, {target.channel}): {message}"
            )
            success = success and status != "FAIL"
    return success


def _run_check(
    base_sha: str,
    oc_mirror: Path | None,
    authfile: Path | None,
    pull_secret: str,
    report: Report,
) -> bool:
    """Check changed catalog selections between the base commit and the checkout."""
    repo = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    base = _git(
        repo, "rev-parse", "--verify", "--end-of-options", f"{base_sha}^{{commit}}"
    ).strip()
    report.line(f"Checking operator catalog upgrade paths from `{base}`")
    drops = _baseline_drops(repo, base)
    for finding in drops:
        report.line(f"- FAIL: {finding}")
    selections = list(_changed_catalogs(repo, base, report))
    if not selections:
        report.line("No operator catalog upgrades to check.")
        return not drops
    if authfile is None and not pull_secret:
        raise click.UsageError("Provide --authfile or set PULL_SECRET")

    pin = _document(
        (repo / CONTROL_BINARIES).read_text(encoding="utf-8"), CONTROL_BINARIES
    )["control_binaries"]["oc_mirror"]
    cache = (
        Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
        / "enclave-ci"
        / "oc-mirror"
    )
    with TemporaryDirectory(prefix="enclave-operator-upgrade-") as temp:
        work = Path(temp).absolute()
        binary = resolve_oc_mirror(
            pin["url"],
            pin["checksum"],
            oc_mirror and oc_mirror.resolve(),
            cache,
            work,
            report.log,
        )
        with registry_auth(authfile, pull_secret) as auth:
            success = _check_catalogs(selections, binary, auth, work, report)
    return success and not drops


@click.command()
@click.option(
    "--base-sha", required=True, help="Git commit to read the installed pins from."
)
@click.option(
    "--oc-mirror",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Reuse a local oc-mirror executable if it matches the pinned archive.",
)
@click.option(
    "--authfile",
    type=click.Path(exists=True, dir_okay=False, readable=True, path_type=Path),
    help="Registry authentication file. On Linux, defaults to the JSON in PULL_SECRET.",
)
def cli(base_sha: str, oc_mirror: Path | None, authfile: Path | None) -> None:
    """Check core and plugin operator paths from the checkout's old pins to its new pins."""
    pull_secret = os.environ.pop("PULL_SECRET", "")
    report = Report(os.environ.get("GITHUB_STEP_SUMMARY"), click.echo)
    try:
        success = _run_check(base_sha, oc_mirror, authfile, pull_secret, report)
    except subprocess.CalledProcessError as exc:
        raise click.ClickException(exc.stderr.strip() or str(exc)) from exc
    except (
        OSError,
        KeyError,
        TypeError,
        ValueError,
        requests.RequestException,
        tarfile.TarError,
        TemplateError,
        yaml.YAMLError,
    ) as exc:
        raise click.ClickException(str(exc)) from exc
    if not success:
        raise click.ClickException(
            "Operator catalog checks failed; see the results above"
        )
