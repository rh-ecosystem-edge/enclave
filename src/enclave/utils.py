"""Shared helpers for the enclave package (logging, kubeconfig, oc, versions)."""

import logging
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import click

logger = logging.getLogger(__name__)

SemverIdentifierKey = tuple[int, str, int, int]
SemverKey = tuple[tuple[int, ...], tuple[int, tuple[SemverIdentifierKey, ...]]]

LOG_LEVELS = ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
LOG_FORMATS = ["full", "plain"]


def enclave_checkout_root() -> Path | None:
    """Find the checkout whose playbooks and defaults belong to this CLI."""
    package_dir = Path(__file__).resolve().parent
    for start in (Path.cwd(), package_dir):
        for candidate in (start, *start.parents):
            if (candidate / "defaults/platforms.yaml").is_file() and (
                candidate / "playbooks/common/load-vars.yaml"
            ).is_file():
                return candidate
    return None


def package_data_path(*parts: str) -> Path:
    """Resolve a data file from the active checkout or the installed package.

    Installed: site-packages/enclave/utils.py → site-packages/enclave/<parts>.
    Editable: src/enclave/utils.py → src/enclave/ has no data, so fall back
    to repo_root/<parts>.
    """
    checkout = enclave_checkout_root()
    if checkout is not None:
        return checkout.joinpath(*parts)

    enclave_pkg = Path(__file__).resolve().parent
    path = enclave_pkg.joinpath(*parts)
    if not path.exists():
        path = enclave_pkg.parent.parent.joinpath(*parts)
    return path


def find_plugin_descriptor(plugins_dir: Path, plugin_name: str) -> Path:
    """Find an available plugin by its directory name."""
    for descriptor in plugins_dir.glob("*/plugin.yaml"):
        if descriptor.parent.name == plugin_name and descriptor.is_file():
            return descriptor
    raise click.ClickException(f"Plugin {plugin_name!r} not found")


def configure_logging(log_level: str, log_format: str = "full") -> None:
    """Configure logging with the specified level and format if not already configured.

    This helper is shared across all CLI entry points to avoid duplication.
    Logging is only configured if the root logger has no handlers yet, so parent
    CLIs can set up logging once and subcommands will skip reconfiguration.
    Timestamps in the full format use UTC.
    """
    if not logging.getLogger().handlers:
        fmt = (
            "%(message)s"
            if log_format == "plain"
            else "%(asctime)s %(levelname)-8s %(message)s"
        )
        formatter = logging.Formatter(fmt, datefmt="%Y-%m-%dT%H:%M:%S")
        formatter.converter = time.gmtime
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        logging.basicConfig(
            level=getattr(logging, log_level.upper()), handlers=[handler]
        )


class KubeconfigNotFoundError(RuntimeError):
    """Raised when neither KUBECONFIG nor the fallback kubeconfig is available."""


def setup_kubeconfig() -> None:
    """Ensure KUBECONFIG is set before running cluster commands.

    If KUBECONFIG is already set, nothing happens. Otherwise tries
    ~/.config/enclave/kubeconfig (symlinked by the deploy playbook).
    Raises KubeconfigNotFoundError with a helpful message if neither is available.
    """
    if os.environ.get("KUBECONFIG"):
        return

    fallback = Path.home() / ".config" / "enclave" / "kubeconfig"
    if fallback.exists():
        os.environ["KUBECONFIG"] = str(fallback)
        logger.debug("KUBECONFIG not set; using %s", fallback)
        return

    raise KubeconfigNotFoundError(
        "KUBECONFIG is not set and ~/.config/enclave/kubeconfig does not exist.\n"
        "Set KUBECONFIG to your kubeconfig file, for example:\n"
        "  export KUBECONFIG=<enclave-workingDir>/ocp-cluster/auth/kubeconfig"
    )


class KubeconfigGroup(click.Group):
    """Click group that ensures a kubeconfig is set before running a subcommand."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Parse args, then set up the kubeconfig unless help or completion is shown.

        Subcommands with a truthy ``no_kubeconfig`` attribute skip the check.
        """
        # Read the subcommand name from the raw args list before super() consumes it.
        # The group itself has no positional options, so the first non-flag token is
        # always the subcommand name (help flags cause early exit inside super()).
        subcommand_name = next((a for a in args if not a.startswith("-")), None)
        remaining = super().parse_args(ctx, args)
        # ctx.args holds the subcommand's own args (empty when no subcommand was given, or
        # when a bare subcommand name was given with no further args). Only check kubeconfig
        # when there are actual subcommand args — otherwise Click will show help and kubeconfig
        # is irrelevant. Also skip during shell-completion parsing and for --help.
        if not ctx.resilient_parsing and ctx.args:
            help_flags = set(ctx.help_option_names or ["--help", "-h"])
            if not any(f in ctx.args for f in help_flags):
                subcommand = (
                    self.get_command(ctx, subcommand_name) if subcommand_name else None
                )
                if not (subcommand and getattr(subcommand, "no_kubeconfig", False)):
                    try:
                        setup_kubeconfig()
                    except KubeconfigNotFoundError as exc:
                        raise click.ClickException(str(exc)) from exc
        return remaining


def parse_jsonpath_value(raw: str) -> str:
    """Strip surrounding whitespace and quotes from a JSONPath output value."""
    return raw.strip().strip("'\"")


def semver_key(v_string: str) -> SemverKey:
    """Return a sort key for semantic version strings so release versions rank above pre-releases.

    A version without a suffix (e.g. '4.20.0') sorts higher than one with a suffix
    (e.g. '4.20.0-rc1'), matching the convention that release > pre-release.
    Pre-release suffixes are compared as dot-separated identifiers. Numeric
    identifiers compare numerically, and tokens such as 'rc10' retain label-number
    ordering instead of lexicographic ordering.
    """
    parts = v_string.split("-", 1)
    main_version = tuple(map(int, parts[0].split(".")))

    if len(parts) == 1:
        return (main_version, (2**31, ()))

    identifiers: list[SemverIdentifierKey] = []
    for identifier in parts[1].split("."):
        if re.fullmatch(r"[0-9]+", identifier):
            identifiers.append((0, "", 0, int(identifier)))
            continue

        label_and_number = re.fullmatch(r"([a-zA-Z]+)([0-9]+)", identifier)
        if label_and_number is not None:
            identifiers.append((
                1,
                label_and_number.group(1),
                1,
                int(label_and_number.group(2)),
            ))
        else:
            identifiers.append((1, identifier, 0, 0))

    return (main_version, (0, tuple(identifiers)))


def log_subprocess_output(
    header: str, output: str, level: int = logging.WARNING
) -> None:
    """Log multi-line subprocess output with a header on the first line.

    Blank lines are skipped. The first non-blank line is logged as
    '<header>: <line>'; subsequent lines are indented with two spaces.
    Does nothing if output is empty or whitespace-only.
    """
    if not output or not output.strip():
        return
    lines = [line for line in output.splitlines() if line.strip()]
    if not lines:
        return
    logger.log(level, "%s: %s", header, lines[0])
    for line in lines[1:]:
        logger.log(level, "  %s", line)


def run_oc_command(args: list[str]) -> subprocess.CompletedProcess[str]:
    """Run an oc command with a 60-second timeout and return its CompletedProcess.

    stdout and stderr are captured as text. The process is never killed on a
    non-zero exit code (check=False) — callers inspect returncode themselves.
    Raises TimeoutError if the command does not finish within 60 seconds.
    """
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        cmd_str = " ".join(args)
        raise TimeoutError(f"Command timed out after 60 seconds: {cmd_str}") from exc


def wait_for_resource_status(
    kind: str,
    name: str,
    status_field: str,
    desired_state: str,
    *,
    namespace: str | None = None,
    timeout_minutes: int = 180,
    sleep_interval: int = 60,
) -> None:
    """Poll a Kubernetes resource's status field until it reaches the desired state.

    Builds an oc get command for the given kind/name, optionally scoped to a
    namespace, and polls status.<status_field> every sleep_interval seconds.
    Per-call oc timeouts (60 s) are retried as long as the global deadline has
    not been exceeded. A non-zero oc exit code is logged as a warning but does
    not abort polling. Raises TimeoutError if the desired state is not observed
    within timeout_minutes.
    """
    logger.debug(
        "Waiting for %s/%s to reach status.%s=%s (timeout: %d min, interval: %d s)",
        kind,
        name,
        status_field,
        desired_state,
        timeout_minutes,
        sleep_interval,
    )

    timeout = time.time() + (timeout_minutes * 60)
    oc_args = ["oc", "get", kind, name]
    if namespace is not None:
        oc_args += ["-n", namespace]
    oc_args += ["-o", f"jsonpath={{.status.{status_field}}}"]

    while True:
        try:
            result = run_oc_command(oc_args)
        except TimeoutError as e:
            logger.warning(
                "oc get %s/%s timed out after 60 seconds, retrying", kind, name
            )
            if time.time() >= timeout:
                raise TimeoutError(
                    f"{kind}/{name} polling exceeded global timeout of {timeout_minutes} minutes"
                ) from e
            time.sleep(sleep_interval)
            continue

        if result.returncode != 0:
            log_subprocess_output(
                f"oc get {kind}/{name} failed (exit {result.returncode})",
                result.stderr or "",
                logging.WARNING,
            )
            current_time = time.time()
            if current_time >= timeout:
                raise TimeoutError(
                    f"{kind}/{name} did not reach status.{status_field}={desired_state}"
                    f" within {timeout_minutes} minutes"
                    f" (last observed: oc command failure exit {result.returncode})"
                )
            time.sleep(sleep_interval)
            continue

        current_state = parse_jsonpath_value(result.stdout or "")
        if current_state == desired_state:
            logger.info(
                "%s/%s has reached status.%s=%s.",
                kind,
                name,
                status_field,
                desired_state,
            )
            return

        current_time = time.time()
        if current_time >= timeout:
            raise TimeoutError(
                f"{kind}/{name} did not reach status.{status_field}={desired_state}"
                f" within {timeout_minutes} minutes"
                f" (last observed: {current_state!r})"
            )

        minutes_to_limit = round((timeout - current_time) / 60)
        logger.debug(
            "Current status %r != %r. %d minutes remaining.",
            current_state,
            desired_state,
            minutes_to_limit,
        )

        time.sleep(sleep_interval)
