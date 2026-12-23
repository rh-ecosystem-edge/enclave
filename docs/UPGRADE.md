# Enclave Upgrade Guide

## Overview

An Enclave upgrade is the process of updating the deployed infrastructure to a new Enclave release. Each Enclave tarball is distributed with a tested combination of:

1. **Enclave automation** (playbooks, scripts, configuration)
2. **Landing Zone components** (mirror-registry, metal3 stack, packages, binaries, etc.)
3. **Management Cluster OpenShift version** (e.g., 4.20.8)
4. **Operator versions** (ACM, Quay, etc.)

The tarball contains all version definitions in `defaults/*.yaml` files and is the artifact as-is—a complete, tested release.

### The Upgrade Process

Upgrading to a new Enclave release follows this sequence:

1. **Sync/Mirror current content** - Run the sync process with `fresh=false` to download and mirror the configured operator version ranges in case intermediate bundles are needed for the upgrade process.
1. **Deploy new Enclave tarball** - Extract new release to Landing Zone, preserving your `config/*.yaml` customizations
1. **Sync/Mirror new content** - Run sync process to download and mirror new OpenShift and operator images to local registry (disconnected mode)
1. **Upgrade Landing Zone components** - Update components to the versions specified in the new tarball (includes Metal3 stack)
1. **Upgrade the management cluster** - Update OpenShift to the version specified in the new tarball
1. **Upgrade foundation plugin operators** - Update the operators of enabled foundation plugins (e.g. LVMS, ODF) to the versions specified in the new tarball. Their versions follow the OpenShift minor version, so they are upgraded after the cluster
1. **Upgrade operators** - Update operators to the versions specified in the new tarball
1. **Upgrade addon plugin operators** - Update the operators of enabled addon plugins that install operators on the management cluster (e.g. rhbk) to the versions specified in the new tarball. Addons deployed day 2 are recorded in `enabled_plugins`, and an upgrade migration backfills already-installed ones

**Key Principle**: Each Enclave tarball is a versioned release with a pre-defined set of component versions. Upgrades move from one tarball release to another.

**Important**: Components must be upgraded in order—tarball first, then sync content, then landing zone, then cluster, then foundation plugin operators, then operators, then addon plugin operators.

---

## Upgrading to a New Enclave Release

Each Enclave tarball release includes:
- Automation code (playbooks, scripts)
- Tested version matrix (OpenShift, operators, control binaries) in `defaults/*.yaml`
- Bug fixes and new features
- Updated documentation

### Upgrade Steps

1. **Sync current release contents**

    ```sh
    ./sync.sh
    ```
1. **Obtain new tarball** - Download the new Enclave release tarball
1. **Backup configurations** - Save your `config/*.yaml` files (these contain your site-specific settings)
1. **Extract tarball** - Deploy to Landing Zone, replacing automation and defaults
1. **Restore configurations** - Copy your `config/*.yaml` files back (or merge if needed)
1. **Validate configuration** - Ensure your configs are compatible with new release
1. **Sync content** - Run the sync process with `fresh=false` to mirror new OpenShift releases and the configured operator version ranges (disconnected mode)
    Before running `./sync.sh`, ensure `defaultDNS` in `config/global.yaml` matches
    one of the detected Landing Zone DNS addresses (`/etc/resolv.conf` nameserver
    entries, or `resolvectl status` **Current DNS Server** entries when using the
    active systemd-resolved stub). Align the configuration with the intended
    deployment DNS before proceeding.

    ```sh
    ./sync.sh
    ```
1. **Execute upgrade script** - Run the upgrade automation to apply configuration migrations, upgrade Landing Zone components (Metal3 stack), then upgrade operators and the management cluster to the versions pinned in the tarball.

    ```sh
    ./upgrade.sh
    ```
    **Metal3 Upgrade Phase**: Upgrades Ironic and Baremetal Operator in persistent mode (`metal3_persistent: true`) to match the management cluster OpenShift version. For intermediate version requirements, use the migration system.

    **Management Cluster Upgrade Phase**: For a minor version upgrade (for example 4.20 → 4.21), `enclave reconcile mgmt-cluster-version` first checks that ClusterVersion doesn't report `Upgradeable=False`. Administrator acknowledgments in the `admin-acks` ConfigMap must be given beforehand. It then switches the update channel to the target minor, keeping the current prefix (`stable-4.20` → `stable-4.21`); the channel must be offered for the current release. With `--dry-run`, the channel switch is only logged, and whether the target version is offered isn't checked until the channel is actually switched. If the target version isn't offered, the error shows the cluster's update upstream, channel and `RetrievedUpdates` status.


8. **(Optional) Run cluster/operator upgrades separately** - By default `upgrade.yaml` performs both the management cluster and operator upgrades (including plugin operators). To skip either step (e.g. to control upgrade timing independently) pass `upgrade_mgmt_cluster=false` and/or `upgrade_operators=false`, then run the corresponding command manually when ready:

    ```sh
    ansible-playbook playbooks/upgrade.yaml -e workingDir=<your global.yaml workingDir variable> -e upgrade_mgmt_cluster=false -e upgrade_operators=false

    WORKING_DIR=<your global.yaml workingDir variable>
    export PATH="$WORKING_DIR/bin:$HOME/.local/bin:$PATH"
    export KUBECONFIG="$WORKING_DIR/ocp-cluster/auth/kubeconfig"
    enclave reconcile mgmt-cluster-version --use-defaults
    enclave reconcile plugin-operator-versions --plugin=<storage plugin, e.g. lvms>
    enclave reconcile operator-versions --use-defaults
    enclave reconcile plugin-operator-versions --plugin=<enabled addon plugin, e.g. rhbk>
    ```

    The installation history records which of the two steps `upgrade.yaml` ran. Once the manual
    commands are done, run `./upgrade.sh` again with both steps enabled, so that the history
    records a complete upgrade.

---

## Migration System

Enclave uses a versioned migration system to apply one-time operational changes to an existing
cluster as part of an upgrade. Migrations are Ansible task files named with a UTC
timestamp prefix (`YYYYMMDDHHMMSS_description.yaml`) and live under `playbooks/tasks/migrations/`.

### How it works

A control file on the Landing Zone host records the filename of every migration that has already
been applied (one per line, append-only). The default path is
`<workingDir>/migrations/tasks.txt`; override it by setting `migrationTasksFilePath` in
`config/global.yaml`. When `upgrade.sh` runs, the migration runner computes the set of pending
migrations (all files minus those in the control file) and applies them in lexicographic
(timestamp) order.

Each migration is recorded in the control file only after it succeeds. If a migration fails,
Ansible stops and the migration is not recorded, so the next upgrade attempt will retry from that
migration.

### Fresh installs

`bootstrap.sh` seeds the control file with all migration filenames present at install time. This
ensures that migrations already baked into the release are not re-applied on the first upgrade.

If the control file is absent (a pre-migration-system installation), all migrations are run on
the next `upgrade.sh` execution. They are designed to be safe to run on an up-to-date enclave
installation.

### Adding a migration

Create a new file under `playbooks/tasks/migrations/` with a UTC timestamp prefix:

```sh
# Use the current UTC time as the filename prefix
date -u +%Y%m%d%H%M%S
# e.g. 20261231235959_my_change.yaml
```

The file should be a plain Ansible task list. If the migration only applies under certain
conditions (e.g., only in disconnected mode), add a `when:` condition inside the file using
an Ansible `block:`. Migrations are immutable once merged — modify behavior with a new migration,
not by editing an existing one.

CI validates that all migration timestamps are monotonically increasing, not in the future,
unique, and that existing merged files have not been modified:

```sh
make -f Makefile.ci validate-migrations
```

---

## Release Line and Installation History

### Release line and identity

Each Enclave release belongs to a **release line**: the management cluster OpenShift minor version
it installs and upgrades to (e.g. `4.21`). It is read from the `default: true` entry of
`openshift_versions` in the shipped `defaults/platforms.yaml`. Overrides in `config/platforms.yaml`
don't change it.

The **identity** names the exact code. It's the content of the `.version` file in release
tarballs (a tag for tagged releases, a commit sha otherwise). In a git checkout without
`.version` it's the `HEAD` commit sha, with a `-dirty` suffix if tracked files have local changes.
Git is only used when the Enclave directory is the top level of its repository.

`bootstrap.sh`, `sync.sh` and `upgrade.sh` print both, together with the last operation recorded
for the installation. `bootstrap.sh` and `sync.sh` print it once the `enclave` command is installed
by their setup step, and print just the identity (`Enclave identity: ...`) when they start:

```
Enclave release line 4.21 | identity 0.1.4 | last operation: sync at 2026-12-21T16:00:00Z (line 4.21, identity 0.1.4)
```

Print it at any time with:

```sh
enclave version show --working-dir <workingDir>             # one-line header
enclave version show --working-dir <workingDir> --format json
```

### Installation history

Successful operations are recorded in `<workingDir>/history/enclave.jsonl` as described
below. Failed runs are not recorded. Keep `workingDir` outside the Enclave directory (the default
is `$HOME`), so that replacing the Enclave directory during an upgrade leaves the history in place.
If `workingDir` is the Enclave directory or inside it, copy `<workingDir>/history/` before
replacing the directory and restore it before running the new release.

| Operation | Recorded by |
|---|---|
| `bootstrap` | the final `bootstrap.sh` step, `finalize` (run by a full `bootstrap.sh` or `--step finalize`) |
| `sync` | `sync.sh` |
| `upgrade` | `upgrade.sh` (`playbooks/upgrade.yaml`) |
| `deploy-cluster` | `make deploy-cluster` (`playbooks/main.yaml`) |
| `mirror-plugin` | `make mirror-plugin`, and `make deploy-plugin`, which mirrors before deploying; only when the run mirrored content (disconnected mode, plugin with operators or additional images) |
| `deploy-plugin` | `make deploy-plugin`, and each plugin deployed by bootstrap or `deploy-cluster` |

The e2e CI deployments check the history at the end of every run (`make -f Makefile.ci
verify-history`): it must hold exactly the operations the run performed, with the expected line,
identity and plugin versions.

The file is in [JSON Lines](https://jsonlines.org/) format, one JSON object per line:

```json
{"v": 1, "ts": "2026-12-21T16:00:00Z", "op": "deploy-plugin", "result": "success", "line": "4.21", "identity": "0.1.4", "cluster_version": "4.21.32", "user": "cloud-user", "log": "/home/cloud-user/logs/20261221_160000", "details": {"plugin": "openshift-ai", "type": "addon"}, "plugins": {"openshift-ai": {"type": "addon", "target": "managed", "declared": {"operators": {"rhods-operator": "3.5.6"}}}}}
```

| Field | Meaning |
|---|---|
| `v` | Entry format version |
| `ts` | Completion time (UTC) |
| `op` | Operation name |
| `result` | Always `success` for now |
| `line`, `identity` | Release line and identity of the code that ran |
| `cluster_version` | Newest completed OpenShift version of the management cluster, `null` if it couldn't be read |
| `user` | User that ran the operation |
| `log` | Log file of the run, `null` if unknown |
| `details` | Operation-specific data (see below) |
| `plugins` | Versions of the plugins the operation mirrored or declared (see below) |

`details` holds:

- `upgrade`: `mgmt_cluster` and `operators`, whether the run upgraded the management cluster and
  reconciled operators (both `false` with `upgrade_mgmt_cluster=false upgrade_operators=false`).
  If you skip either and run the reconcile commands by hand, run `upgrade.sh` again with both
  enabled once you're done, so that the history records a complete upgrade. The reconciles are
  idempotent.
- `deploy-plugin`: `plugin` and `type`. A run whose Ansible tags select only some of the phases
  that change the cluster (`operators`, `post-operators`, `helm`, `deploy`) is recorded too, if a
  phase that applies to the plugin ran. `skipped_phases` then lists the phases that apply to the
  plugin but were excluded. It describes the tag selection only, not what the cluster runs.
- `mirror-plugin`: `plugin`.

### Plugin versions

`plugins` only holds the plugins that the operation touched. The versions come from the plugin
descriptors (`plugins/<name>/plugin.yaml`) of the code that ran. Each plugin has:

- `type`: `foundation` or `addon`.
- `target`: where its operators run. `management` is the management cluster; `managed` means
  managed clusters only (`installOperators: false`).
- `mirrored`: the descriptor's primary channel range per operator package (`channel`, `min`,
  `max`). A fresh mirror covers only each operator's `version`; other mirrors start at its
  `init_version`. It isn't the complete mirror result: other channels a mirror may include, such
  as an `upgradeFrom` channel, aren't recorded.
- `declared`: the operator versions the operation set for the plugin, under `operators`. It is
  the target from the descriptor, not a version read from the cluster: an operation that finds
  the operator already subscribed still records it.

| Operation | `mirrored` | `declared` |
|---|---|---|
| `bootstrap`, `deploy-cluster` | every enabled plugin | every enabled plugin |
| `sync` | every enabled plugin | — |
| `upgrade` | — | the plugins whose operators it reconciled |
| `mirror-plugin` | that plugin | — |
| `deploy-plugin` | — | that plugin |

`mirrored` is only recorded in disconnected mode. For `managed` plugins, `declared` is the version
Enclave set when it applied the plugin; the versions running on each managed cluster are not
recorded. Helm chart versions are not recorded.

`enclave version show --working-dir <workingDir> --format json` reports the latest recorded
`mirrored` and `declared` parts of each plugin under `plugins`.

### Reading the history

The history is a log of what happened, not the current state. For example, the enabled plugins
are still defined by `enabled_plugins` in `config/global.yaml`. Don't edit the file by hand.
Tools that read it ignore unknown fields and entries whose `result` isn't `success`.

---

## Resources

- [Enclave Deployment Guide](DEPLOYMENT_GUIDE.md)
- [Configuration Reference](CONFIGURATION_REFERENCE.md)
- [OpenShift Upgrade Documentation](https://docs.openshift.com/container-platform/latest/updating/index.html)
- [Red Hat Life Cycle Policy](https://access.redhat.com/support/policy/updates/openshift)

---

**Note**: This is a high-level guide. Consult OpenShift and operator-specific documentation for detailed upgrade procedures and troubleshooting.

---

## Version-Specific Upgrade Notes

### Upgrading from 0.1.0 to 0.1.1

This section documents changes, migrations, and operator version updates when upgrading from Enclave 0.1.0 to 0.1.1.

#### What's Changed

**Management Cluster Version Update:**
- **OpenShift**: 4.20.8 → 4.20.21

**Operator Version Updates:**
- **Quay**: 3.15.3 → 3.15.5
- **Multicluster Engine (MCE)**: 2.10.1 → 2.10.3
- **Advanced Cluster Management (ACM)**: 2.15.1 → 2.15.3

**Architecture Changes:**
- **Plugin Catalog Source Migration**: Foundation plugins (ODF, LVMS) now use dedicated catalog sources instead of the shared core catalog source
  - Before: All operators used `cs-redhat-operator-index-v4-20` (or equivalent mirrored catalog)
  - After: Foundation plugins have plugin-specific catalog sources (e.g., `cs-redhat-operator-index-odf-v4-20`)
  - This change improves plugin isolation and allows independent catalog management per plugin
- **Per-Plugin Configuration System**: plugins global configuration migrated to per-plugin config files under `config/plugins/`
- **Operator Source Definitions Removed**: The explicit `source:` field has been removed from most operators in `defaults/operators.yaml` as catalog sources are now derived automatically
- **MCE Subscription Management**: ACM is prevented from changing the MCE subscription installPlanApproval to Automatic (keeps it as Manual for upgrade control)
- **clair-import**: Standalone addon plugin for Clair security scanning (migrated from inline integration)
