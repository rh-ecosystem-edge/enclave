# Enclave Version and Installation History

## Enclave version

The version of an Enclave installation has three dimensions:

- the **release line** of the code;
- the **identity** of the code;
- the **plugin versions** recorded for the installation.

The release line and identity describe the code that runs. The plugin versions describe the
installation: they come from its installation history.

### Release line

Each Enclave release belongs to a **release line**: the management cluster OpenShift minor version
it installs and upgrades to (e.g. `4.21`). It is read from the `default: true` entry of
`openshift_versions` in the shipped `defaults/platforms.yaml`. Overrides in `config/platforms.yaml`
don't change it.

### Identity

The **identity** names the exact code. It's the content of the `.version` file in release
tarballs (a tag for tagged releases, a commit sha otherwise). In a git checkout without
`.version` it's the `HEAD` commit sha, with a `-dirty` suffix if tracked files have local changes.
Git is only used when the Enclave directory is the top level of its repository.

### Plugin versions

For each plugin, the **plugin versions** are the latest operator version range mirrored for it
(`mirrored`) and the latest operator versions set for it (`declared`), as recorded in the
installation history. See [Plugin versions in the history](#plugin-versions-in-the-history) for
what each part means and which operations record it.

### Showing the version

`bootstrap.sh`, `sync.sh` and `upgrade.sh` print the release line and identity, together with the
last operation recorded for the installation. `bootstrap.sh` and `sync.sh` print it once the
`enclave` command is installed by their setup step, and print just the identity
(`Enclave identity: ...`) when they start:

```
Enclave release line 4.21 | identity 0.1.4 | last operation: sync at 2026-12-21T16:00:00Z (line 4.21, identity 0.1.4)
```

Print it at any time from the Enclave directory with:

```sh
enclave version show                  # one-line header
enclave version show --format json
```

The JSON format also reports the last operation (`last_operation`, the full history entry) and the
plugin versions (`plugins`). Each plugin has its `type` and `target`, its latest `mirrored` and
`declared` parts, and when each part was recorded (`mirrored_ts`, `declared_ts`):

```json
{
  "line": "4.21",
  "identity": "0.1.4",
  "last_operation": {"op": "deploy-cluster", "...": "..."},
  "plugins": {
    "lvms": {
      "type": "foundation",
      "target": "management",
      "mirrored": {"lvms-operator": {"channel": "stable-4.21", "min": "4.21.2", "max": "4.21.2"}},
      "mirrored_ts": "2026-12-28T12:09:58Z",
      "declared": {"operators": {"lvms-operator": "4.21.2"}},
      "declared_ts": "2026-12-28T12:09:58Z"
    }
  }
}
```

The installation history is read from the `workingDir` set in `config/global.yaml`. Pass
`--working-dir <workingDir>` to read another one. Without a usable `workingDir`, only the release
line and identity are printed.

## Installation history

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
| `mirror-plugin` | `make mirror-plugin` and `./deploy-plugin.sh <name>`, which mirrors before deploying; only when the run mirrored content (disconnected mode, plugin with operators or additional images) |
| `deploy-plugin` | `./deploy-plugin.sh <name>`, and each plugin deployed by bootstrap or `deploy-cluster` |

The file is in [JSON Lines](https://jsonlines.org/) format, one JSON object per line:

```json
{"v": 1, "ts": "2026-12-21T16:00:00Z", "op": "deploy-plugin", "result": "success", "line": "4.21", "identity": "0.1.4", "cluster_version": "4.21.32", "user": "cloud-user", "log": "/home/cloud-user/logs/20261221_160000-deploy-plugin-openshift-ai", "details": {"plugin": "openshift-ai", "type": "addon"}, "plugins": {"openshift-ai": {"type": "addon", "target": "managed", "declared": {"operators": {"rhods-operator": "3.5.6"}}}}}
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
  If you skip either and run the reconcile commands by hand (see the [Upgrade Guide](UPGRADE.md)),
  run `upgrade.sh` again with both enabled once you're done, so that the history records a
  complete upgrade. The reconciles are idempotent. `skip_version_check: true` is added when
  the run was started with the [upgrade-path check](#upgrade-paths) skipped.
- `sync`: `skip_version_check: true` when the run was started with the upgrade-path check
  skipped.
- `deploy-plugin`: `plugin` and `type`. A run whose Ansible tags select only some of the phases
  that change the cluster (`operators`, `post-operators`, `helm`, `deploy`) is recorded too, if a
  phase that applies to the plugin ran. `skipped_phases` then lists the phases that apply to the
  plugin but were excluded. It describes the tag selection only, not what the cluster runs.
- `mirror-plugin`: `plugin`.

## Plugin versions in the history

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

The latest recorded parts of each plugin make up the plugin versions of the installation (see
[Showing the version](#showing-the-version)).

## Upgrade paths

`sync.sh` and `upgrade.sh` check that the release accepts the installation before they change
the management cluster or the mirror registry. `sync.sh` checks right after it sets up the Landing
Zone and installs the Enclave tools, and `upgrade.sh` right after it loads the configuration,
before the migrations. The accepted installations are listed in the shipped `defaults/upgrade_paths.yaml`:

```yaml
rules:
- dimension: line
  from:
  - line: "4.21"
    cluster_version: ">=4.21.32"
  missing: reject
  message: >-
    Complete the installation with a history-enabled 4.21 Enclave bundle
    first so it records a completed 4.21 installation. Ensure the management
    cluster has completed OpenShift 4.21.32 or later before retrying.
```

The check compares the installed line with the release line of the running code:

- The installed line is the lowest of two values: the line the history last completed, and the
  minor of the newest completed OpenShift version of the management cluster.
- A fresh install completes a line: a `bootstrap` or `deploy-cluster` entry. So does an `upgrade`
  entry with both `mgmt_cluster` and `operators` true. The entry's `cluster_version` must also be
  on that line: a run with an OpenShift version override for another minor, or whose cluster
  version couldn't be read, doesn't complete it. Syncs, plugin operations and upgrades with a
  step disabled never do, and neither does a manual OpenShift update.
- The 4.22 policy uses `missing: reject`. Without a completed line in the history, the
  check rejects the operation even when the management cluster meets the OpenShift minimum.
  Sites upgrading to 4.22 must first complete and record their installation using a
  history-enabled 4.21 Enclave bundle.

The check passes when one of these holds:

- The installed line is the release line.
- A `from` entry names the installed line, and the cluster's OpenShift version is at least its
  `cluster_version`. For the 4.22 upgrade this is a minimum of `4.21.32`, which includes
  later 4.21 z-streams. A prerelease such as `4.21.32-rc.0` is below the minimum.

The check compares completed OpenShift versions. During an OpenShift update to the release line,
it sees the version the cluster is updating from, so you can rerun `sync.sh` or `upgrade.sh`
before the update finishes. A rerun of `upgrade.sh` after a failed or interrupted upgrade passes too: the cluster
version only moves forward, and the history only records a completed line once the upgrade
succeeds.

It rejects a cluster that runs, or is updating to, a newer OpenShift minor than the release line.
Downgrades are not supported. It also fails when it can't decide:

- the management cluster API can't be reached;
- the history has an invalid line, an entry format it doesn't support, or an entry whose fields
  have the wrong type (the error names the file and line).

The check runs before any change to the management cluster or the mirror registry. A rejection
shows the installed line, the release line, the cluster version and the rule's message. To run
anyway, set `SKIP_VERSION_CHECK=true` for `sync.sh` or `upgrade.sh`, or pass
`-e enclave_skip_version_check=true` to `playbooks/upgrade.yaml`. The check then prints a warning,
and the history entry of the run records `skip_version_check: true`, whether or not the check
would have passed. To run the check by itself:

```sh
enclave version check-upgrade --working-dir <workingDir> --operation upgrade
```

## Reading the history

The history is a log of what happened, not the current state. For example, the enabled plugins
are still defined by `enabled_plugins` in `config/global.yaml`. Don't edit the file by hand.
Tools that read it ignore unknown fields and entries whose `result` isn't `success`.
