"""Check upgrade paths in the operator catalogs selected by a PR."""

import json
import os
import re
import subprocess
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import click
import requests
import yaml
from jinja2 import FileSystemLoader, StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from enclave_ci.oc_mirror import filtered_catalog, resolve_oc_mirror
from enclave_ci.verify.common import Report

CORE = "defaults/operators.yaml"
CATALOGS = "defaults/catalogs.yaml"
CONTROL_BINARIES = "defaults/control_binaries.yaml"
type Document = dict[str, Any]
type Outcome = Literal["PASS", "FAIL", "WARNING"]


@dataclass(frozen=True)
class Pin:
    """A pinned package in an operator catalog."""

    channel: str
    version: str
    csv_names: tuple[str, ...]

    @property
    def csvs(self) -> set[str]:
        """Return the possible CSV names for the pinned version."""
        return {f"{name}.v{self.version.replace('+', '-')}" for name in self.csv_names}


def _pins(descriptor: Document) -> dict[str, Pin]:
    pins: dict[str, Pin] = {}
    for operator in descriptor.get("operators", []):
        package = operator["name"]
        names = tuple(operator.get("csvNames", [package]))
        packages = (
            {name: (name,) for name in (package, *names)}
            if operator.get("csvMirror", False)
            else {package: names}
        )
        for name, csv_names in packages.items():
            if name in pins:
                raise ValueError(f"Multiple pins for package {name}")
            pins[name] = Pin(operator["channel"], operator["version"], csv_names)
    return pins


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _document(text: str, source: str) -> Document:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        raise TypeError(f"Expected a YAML mapping in {source}")
    return data


def _base_pins(repo: Path, base: str) -> dict[str, dict[str, Pin]]:
    result = {}
    for source in _git(
        repo, "ls-tree", "-r", "-z", "--name-only", base, "--", CORE, "plugins"
    ).split("\0"):
        if source == CORE or source.endswith("/plugin.yaml"):
            result[source] = _pins(
                _document(_git(repo, "show", f"{base}:{source}"), source)
            )
    return result


def _imageset(
    templates: SandboxedEnvironment,
    source: str,
    descriptor: Document,
    catalogs: Document,
) -> Document:
    if source == CORE:
        rendered = templates.get_template("imagesetconfiguration.yaml.j2").render(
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
        rendered = templates.get_template("plugin-imageset.yaml.j2").render(
            plugin=descriptor,
            catalog_image=catalogs[prefix],
            catalog_version=catalogs[f"{prefix}_version"],
            catalog_mirror=f"{catalogs[mirror_key]}-{descriptor['name']}",
            fresh=False,
        )
    imageset = _document(rendered, source)
    imageset["mirror"] = {"operators": imageset["mirror"]["operators"]}
    return imageset


def _channel_entries(catalog: Path, package: str, channel: str) -> dict[str, Document]:
    catalog_file = catalog / package / "catalog.json"
    if not catalog_file.is_file():
        return {}
    records = catalog_file.read_text(encoding="utf-8")
    decoder = json.JSONDecoder()
    next_record = re.compile(r"\S")
    offset = 0
    while match := next_record.search(records, offset):
        record, offset = decoder.raw_decode(records, match.start())
        if (
            isinstance(record, dict)
            and record.get("schema") == "olm.channel"
            and record.get("package") == package
            and record.get("name") == channel
        ):
            return {entry["name"]: entry for entry in record["entries"]}
    return {}


def _has_path(
    entries: dict[str, Document], installed: set[str], targets: set[str]
) -> bool | None:
    """Return None when a path may exist only via an unevaluated skipRange."""
    pending = list(targets)
    visited: set[str] = set()
    has_range = False
    while pending:
        csv = pending.pop()
        if csv in installed:
            return True
        if csv not in entries or csv in visited:
            continue
        visited.add(csv)
        entry = entries[csv]
        has_range |= bool(entry.get("skipRange"))
        if predecessor := entry.get("replaces"):
            pending.append(predecessor)
        pending.extend(entry.get("skips") or [])
    return None if has_range else False


def _check_pin(
    catalog: Path, package: str, base: Pin | None, target: Pin
) -> tuple[Outcome, str]:
    entries = _channel_entries(catalog, package, target.channel)
    target_csvs = target.csvs & entries.keys()
    if not target_csvs:
        return "FAIL", f"missing target CSV ({', '.join(sorted(target.csvs))})"
    if base is None:
        return "PASS", "new pin; target CSV present"
    if base.csvs & target_csvs:
        return "PASS", "already at target; target CSV present"
    path = _has_path(entries, base.csvs, target_csvs)
    if path is True:
        return "PASS", "upgrade path via replaces or skips"
    if path is None:
        return "WARNING", "upgrade path inconclusive: depends on a skipRange"
    return "FAIL", "no upgrade path"


def _inventory(repo: Path) -> Iterator[tuple[str, Document]]:
    for path in [repo / CORE, *sorted((repo / "plugins").rglob("plugin.yaml"))]:
        source = path.relative_to(repo).as_posix()
        yield source, _document(path.read_text(encoding="utf-8"), source)


def _check_catalogs(
    repo: Path, base: str, binary: Path, authfile: Path, work: Path, report: Report
) -> bool:
    baseline = _base_pins(repo, base)
    catalogs = _document((repo / CATALOGS).read_text(encoding="utf-8"), CATALOGS)
    templates = SandboxedEnvironment(
        loader=FileSystemLoader(repo / "templates"),
        undefined=StrictUndefined,
        trim_blocks=True,
        autoescape=False,
    )
    templates.filters["bool"] = bool
    success = True
    for index, (source, descriptor) in enumerate(_inventory(repo)):
        pins = _pins(descriptor)
        if not pins:
            continue
        scoped_work = work / f"catalog-{index}"
        scoped_work.mkdir()
        imageset = scoped_work / "imageset.yaml"
        imageset.write_text(
            yaml.safe_dump(_imageset(templates, source, descriptor, catalogs)),
            encoding="utf-8",
        )
        report.line(f"\n**{source}**")
        old_pins = baseline.get(source, {})
        try:
            catalog = filtered_catalog(
                binary, imageset, authfile, scoped_work, work / "registry-cache"
            )
            results = {
                package: _check_pin(catalog, package, old_pins.get(package), target)
                for package, target in pins.items()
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
            old = old_pins.get(package)
            start = f"{old.version} → " if old is not None else ""
            target = pins[package]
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
    repo = Path(_git(Path.cwd(), "rev-parse", "--show-toplevel").strip())
    base = _git(
        repo, "rev-parse", "--verify", "--end-of-options", f"{base_sha}^{{commit}}"
    ).strip()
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
        if authfile is None:
            authfile = work / "auth.json"
            authfile.write_text(pull_secret, encoding="utf-8")
        binary = resolve_oc_mirror(
            pin["url"],
            pin["checksum"],
            oc_mirror and oc_mirror.resolve(),
            cache,
            work,
            report.log,
        )
        report.line(f"Checking operator catalog upgrade paths from `{base}`")
        return _check_catalogs(repo, base, binary, authfile.resolve(), work, report)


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
    help="Registry authentication file. Defaults to the JSON in PULL_SECRET.",
)
def cli(base_sha: str, oc_mirror: Path | None, authfile: Path | None) -> None:
    """Check core and plugin operator paths from the checkout's old pins to its new pins."""
    pull_secret = os.environ.pop("PULL_SECRET", "")
    if authfile is None and not pull_secret:
        raise click.UsageError("Provide --authfile or set PULL_SECRET")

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
