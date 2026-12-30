"""Exercise the offline plugin validator through the shipped CLI."""

import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from enclave.cli import cli

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def bundle(tmp_path: Path) -> Path:
    """Create a minimal Enclave installation with the real descriptor schema."""
    bundle_dir = tmp_path / "enclave"
    (bundle_dir / "plugins").mkdir(parents=True)
    (bundle_dir / "schemas").mkdir()
    shutil.copyfile(_ROOT / "schemas/plugin.yaml", bundle_dir / "schemas/plugin.yaml")
    return bundle_dir


@pytest.fixture
def plugin_dir(bundle: Path) -> Path:
    """Create a third-party plugin with a valid descriptor."""
    path = bundle / "plugins" / "vendor-storage"
    path.mkdir()
    (path / "plugin.yaml").write_text(
        "name: vendor-storage\ntype: addon\n", encoding="utf-8"
    )
    return path


def _validate(*args: str) -> Result:
    """Run the plugin command without a kubeconfig in the environment."""
    return CliRunner().invoke(
        cli, ["tools", "validate-plugin", *args], env={"KUBECONFIG": None}
    )


def test_validate_all_bundled_plugins(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discover the real installation when invoked from a subdirectory."""
    monkeypatch.chdir(_ROOT / "playbooks")
    result = _validate("--all")
    assert result.exit_code == 0, result.output
    assert "Validated " in result.output
    assert "Validated 0 plugin(s)" not in result.output


def test_validate_named_plugins_from_outside_bundle(
    bundle: Path, plugin_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Check only explicitly named plugins, even if a disabled plugin is malformed."""
    monkeypatch.chdir(bundle.parent)
    monkeypatch.setenv("HOME", str(bundle.parent))
    (bundle / "plugins" / "disabled").mkdir()
    second = bundle / "plugins" / "external"
    second.mkdir()
    (second / "plugin.yaml").write_text(
        "name: external\ntype: addon\n", encoding="utf-8"
    )
    result = _validate(
        "--enclave-dir",
        str(bundle),
        f"--name={plugin_dir.name}",
        "--name=external",
        f"--name={plugin_dir.name}",
    )
    assert result.exit_code == 0, result.output
    assert "Validated 2 plugin(s)" in result.output


def test_validate_requires_enclosing_bundle(
    monkeypatch: pytest.MonkeyPatch, bundle: Path
) -> None:
    """An invocation outside an installation needs an explicit path."""
    monkeypatch.chdir(bundle.parent)
    result = _validate("--all")
    assert result.exit_code == 1
    assert "no Enclave installation found; use --enclave-dir" in result.output


@pytest.mark.parametrize("args", [(), ("--all", "--name=vendor-storage")])
def test_validate_requires_one_selection_mode(
    bundle: Path, args: tuple[str, ...]
) -> None:
    """Require either named plugins or all plugins."""
    result = _validate("--enclave-dir", str(bundle), *args)
    assert result.exit_code == 2
    assert "specify either --all or one or more --name options" in result.output


@pytest.mark.parametrize("name", ["", "../external", "/external", "--all", "two names"])
def test_validate_rejects_names_that_are_not_plugin_names(
    bundle: Path, name: str
) -> None:
    """Only allow names that identify one directory directly under plugins."""
    result = _validate("--enclave-dir", str(bundle), f"--name={name}")
    assert result.exit_code == 2
    assert "invalid plugin name" in result.output


def test_validate_finds_missing_plugin(bundle: Path) -> None:
    """A configured plugin that was never installed is an error."""
    result = _validate("--enclave-dir", str(bundle), "--name=missing")
    assert result.exit_code == 1
    assert "plugins/missing: plugin directory not found" in result.output


def test_validate_all_reports_errors_across_plugins(
    bundle: Path, plugin_dir: Path
) -> None:
    """Report every invalid directory, including one with no descriptor."""
    (bundle / "plugins" / "missing").mkdir()
    (plugin_dir / "plugin.yaml").write_text(
        "name: other\ntype: invalid\noperators:\n  - name: example\nunknown: true\n",
        encoding="utf-8",
    )
    result = _validate("--enclave-dir", str(bundle), "--all")
    assert result.exit_code == 1
    assert "plugins/missing/plugin.yaml: file not found" in result.output
    assert "name must match the directory name 'vendor-storage'" in result.output
    assert "$.type: expected enum" in result.output
    assert "$.operators[0]: 'channel' is a required property" in result.output
    assert (
        "Additional properties are not allowed ('unknown' was unexpected)"
        in result.output
    )


def test_validate_reports_layout_errors(bundle: Path, plugin_dir: Path) -> None:
    """Enforce defaults exclusivity, allowed entries, schema names, and task lists."""
    (plugin_dir / "plugin.yaml").write_text(
        "name: vendor-storage\ntype: addon\ndefaults: {}\n", encoding="utf-8"
    )
    (plugin_dir / "defaults.yaml").touch()
    (plugin_dir / "unexpected.txt").touch()
    (plugin_dir / "tasks").mkdir()
    (plugin_dir / "tasks/deploy.yaml").write_text(
        "- name: a mapping\n- invalid scalar\n", encoding="utf-8"
    )
    (plugin_dir / "tasks/pre-validate.yaml").write_text(
        "name: not a list\n", encoding="utf-8"
    )
    (plugin_dir / "schemas").mkdir()
    (plugin_dir / "schemas/config.yaml").write_text(
        "properties:\n  vendorStorageOne: {}\n  vendorSTORAGETwo: {}\n"
        "  vendor_storage_three: {}\n  noPrefix: {}\n",
        encoding="utf-8",
    )
    (plugin_dir / "schemas/defaults.yaml").write_text(
        "properties: []\n", encoding="utf-8"
    )
    result = _validate("--enclave-dir", str(bundle), f"--name={plugin_dir.name}")
    assert result.exit_code == 1
    assert "defaults and defaults.yaml are mutually exclusive" in result.output
    assert "unexpected.txt: unexpected file or directory" in result.output
    assert "config.yaml: property 'noPrefix' must start with" in result.output
    assert "defaults.yaml: expected a schema mapping" in result.output
    assert "deploy.yaml: task 2 must be a mapping" in result.output
    assert "pre-validate.yaml: expected a YAML list of tasks" in result.output
    assert "property 'vendor" not in result.output


def test_invalid_yaml_output_does_not_include_source(
    bundle: Path, plugin_dir: Path
) -> None:
    """Report a YAML file and location without revealing its source lines."""
    (plugin_dir / "plugin.yaml").write_text(
        "defaults: [secret-value: invalid: syntax]\n", encoding="utf-8"
    )
    result = _validate("--enclave-dir", str(bundle), f"--name={plugin_dir.name}")
    assert result.exit_code == 1
    assert "plugin.yaml:1:" in result.output
    assert "invalid YAML" in result.output
    assert "secret-value" not in result.output
