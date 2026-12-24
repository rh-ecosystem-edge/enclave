# Release Line and Installation History

## Release line and identity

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
  If you skip either and run the reconcile commands by hand (see the [Upgrade Guide](UPGRADE.md)),
  run `upgrade.sh` again with both enabled once you're done, so that the history records a
  complete upgrade. The reconciles are idempotent.
- `deploy-plugin`: `plugin` and `type`. A run whose Ansible tags select only some of the phases
  that change the cluster (`operators`, `post-operators`, `helm`, `deploy`) is recorded too, if a
  phase that applies to the plugin ran. `skipped_phases` then lists the phases that apply to the
  plugin but were excluded. It describes the tag selection only, not what the cluster runs.
- `mirror-plugin`: `plugin`.

## Plugin versions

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

## Reading the history

The history is a log of what happened, not the current state. For example, the enabled plugins
are still defined by `enabled_plugins` in `config/global.yaml`. Don't edit the file by hand.
Tools that read it ignore unknown fields and entries whose `result` isn't `success`.
