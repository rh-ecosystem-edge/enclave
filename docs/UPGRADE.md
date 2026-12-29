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

    **Operator Upgrade Phase**: Operator Subscriptions use Manual InstallPlan approval, and `enclave reconcile` approves InstallPlans up to the pinned versions. For an operator with `csvMirror: true` (ODF), reconcile switches its Subscription to Automatic approval while an upgrade installs, then sets it back to Manual. The operator approves the InstallPlans of its packages itself, and that write can keep OLM from processing a Manual plan. During the upgrade, the Subscription carries the `enclave.redhat.com/restore-install-plan-approval` annotation, so the next reconcile of that operator restores Manual if an earlier run was interrupted. If an installed operator reports that it is not upgradeable (for example, ODF while Ceph health is not `HEALTH_OK`), OLM holds the new CSV in `Pending`; reconcile fails after five minutes with the operator's message instead of waiting for the full timeout.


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

### Upgrade an ACM-managed spoke operator

For a Subscription explicitly set to `Manual` in an enforcing ACM root Policy, run the following
on the Landing Zone with the **hub** kubeconfig and the session's `bin` directory on `PATH`.
Supply the full CSV resource name, including its version.

```sh
enclave reconcile spoke-operator-upgrade \
  --policy-namespace openshift-acm-policies --policy-name example-operators \
  --subscription-namespace example-operator --subscription-name example-operator \
  --target-csv example-operator.v2.0.0 --timeout 1800
```

Open this window before the new target becomes visible to OLM when possible. Keep the command
running and allow ACM to propagate `Automatic` to the Subscription on every selected spoke
before publishing the updated mirrored catalog through the normal mirror workflow. The catalog
and channel must provide the intended target, its dependencies, and a supported upgrade path
without exposing later versions during the window.

To run the same command as part of `playbooks/upgrade.yaml`, pass an extra-vars mapping such as
`-e @spoke-upgrade.yaml` to `ansible-playbook playbooks/upgrade.yaml -e fresh=false`.
The optional task runs after migrations and before the hub version reconciliation. It is
independent of the hub upgrade flags and is skipped when the mapping is absent.

```yaml
spoke_operator_upgrade:
  policy_namespace: openshift-acm-policies
  policy_name: example-operators
  subscription_namespace: example-operator
  subscription_name: example-operator
  target_csv: example-operator.v2.0.0
  timeout: 1800
```

Use a root Policy with one matching Subscription in a literal ConfigurationPolicy
`object-templates` list and an established placement that targets only spokes. Keep the Policy
and its placement stable during the window. Enclave compares binding decisions with ACM's
per-cluster Policy status and stops if they disagree or the selected set changes. Use
Placement or PlacementRule bindings without restricted subfilters. A binding through a
PolicySet must have no exclusions for the target Policy.

Enclave patches the root Policy and observes each spoke through ACM `ManagedClusterView`
resources in the hub's managed-cluster namespaces. The hub identity needs get and patch on the
root Policy and get, create, and delete on those views. It also needs list on PlacementBindings
in the Policy namespace and ManagedClusters on the hub, get on any referenced PolicySets and
Placement or PlacementRule objects, and list on PlacementDecisions when using Placement.
Each spoke needs a working ACM view controller that can read the Subscription and CSV.

Enclave verifies Manual approval on every spoke before switching the root Policy to Automatic.
It then waits for Automatic approval, the exact installed CSV, and that CSV's `Succeeded` phase
on every spoke. The default time budget for setup and observation is 30 minutes.
An existing Manual InstallPlan can remain in `RequiresApproval` even after switching the
Subscription to Automatic. Enclave leaves InstallPlans untouched. On timeout, it reports the
observed CSV, phase, InstallPlan name, and Subscription conditions for each pending spoke.
Use those details to inspect the specific blocked plan before retrying.

Enclave attempts to restore `Manual` in the root Policy after success, failure, or a handled
interrupt. ACM then propagates that desired setting asynchronously. The command reserves the
root Policy for one invocation at a time and keeps its recovery annotation until view cleanup
succeeds.

After a hard interruption or failed restore, rerun with the same inputs once the original
deadline has passed. If Manual was already restored but view cleanup failed, rerun immediately.
Recovery restores the root Policy and deletes the temporary views, then exits with an error
because the upgrade outcome is unknown. A further invocation starts a new window. A stopped
process cannot restore approval while it is offline.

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
