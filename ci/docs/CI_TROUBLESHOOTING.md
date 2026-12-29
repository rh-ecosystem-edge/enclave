# CI Troubleshooting Guide

How to debug failed GitHub Actions runs for this repository from the command line, and
how to read the diagnostics bundle that every e2e run uploads.

Prefer the [`gh`](https://cli.github.com/) CLI over the web UI — it is headless,
scriptable, and gives an agent the raw text it needs instead of screenshots.

## 1. Find and inspect the failing run

```bash
# Checks for a PR, with pass/fail state and the run URL for each
gh pr checks <pr>

# Recent runs for a workflow (find a run id)
gh run list --workflow "E2E Connected" --limit 10
gh run list --workflow "E2E Disconnected" --limit 10

# Overview of a run: which jobs failed
gh run view <run-id>

# Jump straight to the log lines of the failed steps (usually where you start)
gh run view <run-id> --log-failed

# Full log for one job (get <job-id> from `gh run view <run-id>`)
gh run view --job <job-id> --log

# Follow a run until it settles
gh pr checks <pr> --watch --interval 60
```

The step log tells you *which task failed* (for e2e, often an Ansible task such as
`Wait for quay-app Deployment rolling update to complete`). It rarely tells you *why*.
For that, download the diagnostics bundle.

## 2. Download the diagnostics bundle

Every E2E job collects deployment artifacts and uploads them with a 7-day
retention period. Failed runs also collect full diagnostics.

- `e2e-connected-<cluster>-<run_id>`
- `e2e-disconnected-<cluster>-<run_id>`

```bash
# List artifacts attached to a run
gh api repos/{owner}/{repo}/actions/runs/<run-id>/artifacts \
  --jq '.artifacts[] | "\(.name)\t\(.size_in_bytes)"'

# Download one artifact by name into ./artifacts
gh run download <run-id> -n e2e-disconnected-<cluster>-<run_id> -D ./artifacts
```

Always pull the bundle before reasoning about a deploy failure. The single most common
mistake is reading only the step log and guessing; the bundle usually contains the exact
`Event` or pod condition that explains the failure.

## 3. Collection levels

`collect_ci_artifacts.sh <level> <output_dir>` supports increasing depth. E2E jobs
use `deployment` on every run and `full` on failures. Lighter jobs use `basic` or `infra`.

| Level | Adds |
| --- | --- |
| `basic` | System info and process list of the runner. |
| `infra` | Runner performance/logs, libvirt VMs/networks/storage, host network, BMC. |
| `deployment` | Landing Zone: system info, DNS, cloud-init, RHSM subscription state, deployment, plugin and pipeline logs, services, mirror registry, redacted enclave config files, redacted rendered plugin Helm values. |
| `full` | Cluster diagnostics via the kubeconfig (see the map below). Runs on failure. |

## 4. Artifact map

```
artifacts/
├── system/                     Runner host: system-info, processes, top, iostat, vmstat, journal
├── libvirt/                    VM list/details/XML, networks, storage pools
├── network/                    Host interfaces, bridges, firewall, DNS resolution
├── bmc/                        sushy-tools / Redfish BMC status
├── landing-zone/               Landing Zone (LZ) VM
│   ├── .openshift_install.log            OpenShift/agent installer log
│   ├── openshift_install_agent.log
│   ├── serial-console.log / qemu-domain.log   (SSH-less fallback only)
│   ├── rhsm.txt                 Subscription state: registration status, enabled repo IDs (rhsm.log and identity are intentionally not collected)
│   ├── config/                 Redacted enclave config: every *.yaml/*.yml under config/ (recurses into config/plugins/), examples excluded
│   ├── helm-values/            Redacted rendered plugin Helm values (helm-values-<plugin>-<release>.yaml)
│   ├── plugin-deployment-logs/ Ansible logs from deploy-plugin.sh (<timestamp>-deploy-plugin-<name>)
│   └── pipeline-logs/          oc-mirror progress, helm logs, mirroring_errors_*
└── cluster/                    Only present when the cluster came up (level: full)
    ├── cluster-status.txt      clusterversion, nodes, ClusterOperators, MCPs, degraded COs
    ├── events.txt              All events + Warning-only events (FailedScheduling, etc.)
    ├── pods.txt                All pods + Pending/Failed/not-Running selectors
    ├── <ns>_<pod>.log          Problem-pod logs (all containers, --previous, describe)
    ├── updateservice-diagnostics-*/ UpdateService spec/status, pod readiness, PDBs,
    │                               graph-builder logs and mounted runtime trust bundles,
    │                               configured CA bundle, source mirror CA, registry chain
    ├── plugin-diagnostics/     Per-plugin namespace state (events w/ node names redacted; ODF: StorageCluster/CephCluster state/phase/message/conditions, CSI CRs (ClientProfile phase/message), NooBaa phase/conditions + backingstores + PVCs, configmaps + ceph-csi-config keys/sizes, ctrlplugin configmap mounts, operator + csi-rbdplugin + noobaa-operator logs, secret names)
    └── quay-diagnostics-*/     Quay (see below)
        ├── quayregistry.yaml   QuayRegistry CR — .status.conditions is the operator's own diagnosis
        ├── overview.txt        pods, deployments, HPA, events, PVCs, secret NAMES (never values)
        ├── <pod>_describe.txt  Per-pod describe
        ├── <pod>.log           Per-pod logs, all containers, 2000-line tail (+ _previous.log)
        └── health-instance.txt /health/instance body naming the failing subsystem
└── managed_sno/                Only when the SNO managed cluster is enabled (additional-sno-vm)
    ├── logs/                   deploy_sno / verify_sno* step logs, and parallel_sno.log /
    │                           parallel_openshift_ai.log (the parallel deploy step's tasks)
    ├── state/                  Every run (level: deployment)
    │   ├── hub/                AgentClusterInstall, ClusterDeployment, Agents, BareMetalHosts,
    │   │                       InfraEnv, ManagedCluster, add-ons (JSON with status;
    │   │                       assisted-service signed URLs replaced),
    │   │                       policy-compliance.txt (policies replicated to the SNO)
    │   └── sno/                ClusterVersion and ClusterOperators (YAML), nodes, pods
    └── failure/                On failure only (level: full)
        ├── hub/                install-events.txt and install-logs.tar (assisted-service),
        │                       agent-validations.txt, events, logs/ (assisted-service,
        │                       assisted-image-service, import controller, policy propagator)
        ├── lz/                 ironic / baremetal-operator container logs
        ├── vm/                 SNO VM domstate and screenshot.ppm (its screen at collection)
        ├── sno-host/           Over SSH to core@<SNO IP>: status.txt (cmdline, failed units,
        │                       containers, network, registries.conf), agent.log, journal.log
        │                       (assisted-service tokens and signed URLs scrubbed)
        └── sno/                problem-pods/ (describe, logs, --previous), events, klusterlet
                                and add-on pod logs, ConfigurationPolicies; openshift-ai/
                                (Subscriptions, CSVs, InstallPlans, CatalogSources,
                                DataScienceCluster, DSCInitialization, IDMS/ITMS)
```

The in-flight sampler also writes `inflight/managed-sno.log` (SNO VM state and SNO API
latency) on SNO runs, once infrastructure is created.

Security note: `vars.yaml` (pull secrets, Quay admin password) is intentionally **not**
collected. Secrets appear by name only. The `config/` and `helm-values/` files are passed
through a redactor before upload — values under secret-like keys (password, secret, key,
token, credential, auth, cert) are replaced with `REDACTED`, and credentials embedded in
URLs are stripped — but treat them as best-effort: do not add raw secret dumps to the bundle.

## 5. Reading the bundle by failure signature

| Symptom in the step log | Look first at |
| --- | --- |
| `ProgressDeadlineExceeded`, rollout never completes | When `wait_mcp` fails, its message includes the MCPs, redacted node/pod details, PodDisruptionBudgets and the last warning events (a PDB with `ALLOWED DISRUPTIONS 0` plus a node in `SchedulingDisabled` means a blocked drain; a pending replacement pod is the usual reason a drain stays blocked). For the full history: `cluster/events.txt` (`FailedScheduling`, `Insufficient memory/cpu`), `cluster/pods.txt` (Pending pod), the Pending pod's `*_describe.txt` |
| Quay unhealthy / crashloop | After a mirror rollout, the "hub Quay app … has no ready replica" failure already names the not-running pods and why (all storage backends). Then `cluster/quay-diagnostics-*/quayregistry.yaml` (`.status.conditions`), `overview.txt`, per-pod `*.log` and `*_previous.log`, `health-instance.txt` |
| UpdateService cannot scrape mirrored releases / TLS verification fails | `cluster/updateservice-diagnostics-*/pods/*/graph-builder*.log`, the pod's `tls-ca-bundle.pem` and `ca-bundle.trust.crt` (exact runtime trust files), `trust/updateservice-registry.pem` (configured bundle), `trust/quay-rootCA.pem` (source CA), `trust/mirror-registry-chain.pem`, `trust/certificate-verification.txt` and `trust/certificate-validation.txt`, then `updateservice.json`, `deployment.json`, `pdb.json`, and `events.txt` |
| Operator/ClusterOperator degraded | `cluster/cluster-status.txt` (degraded CO list), then the operator pod logs under `cluster/` |
| PVC unbound / storage | `cluster/events.txt` (ProvisioningFailed), `cluster/plugin-diagnostics/openshift-storage.txt` (events with node names redacted, StorageCluster/CephCluster state/phase/message/conditions, CSI CRs (ClientProfile phase/message), NooBaa phase/conditions, backingstores, PVCs, ceph-csi-config keys/sizes, ctrlplugin configmap volumes/mounts, rook/ceph-csi/ocs-operator/csi-rbdplugin/noobaa-operator logs, secret names), `cluster/quay-diagnostics-*/overview.txt` (PVCs), `libvirt/` storage |
| Mirroring / disconnected image pull | `landing-zone/pipeline-logs/` (`oc-mirror*`, `mirroring_errors_*`) |
| Landing Zone dnf fails with `Unable to read consumer identity` / `no enabled repositories` (`install-enclave`, step 4) | `landing-zone/rhsm.txt` (registration status, enabled repos), `landing-zone/cloud-init.txt` (`cc_rh_subscription.py` warnings). For the remote error detail, SSH to the LZ and check `/var/log/rhsm/rhsm.log` manually — it is not collected because it may contain account-sensitive data (org, activation keys, certificate material) |
| Install never reaches a cluster (no `cluster/` dir) | `landing-zone/.openshift_install.log`, `landing-zone/pipeline-logs/`, `landing-zone/serial-console.log` |
| SNO agent never discovered (`not discovered, even after a reboot`) | `managed_sno/failure/vm/screenshot.ppm` (where the boot stopped), `managed_sno/failure/sno-host/agent.log` and `journal.log`, `failure/hub/logs/assisted-image-service.log`, `failure/lz/ironic.log` (virtual media insert / power on) |
| SNO deploy fails with `hub not ready for the SNO install` | the `mcp-busy=… registry=… assisted-service=…` line in `managed_sno/logs/deploy_sno_*.log` shows which part was not ready (a pool still rolling out, the mirror registry not answering `/v2/`, assisted-service down), followed by `oc get mcp`, nodes, Quay pods and assisted-service |
| SNO managed cluster never installs / never joins ACM | `managed_sno/logs/deploy_sno_*.log`, then `managed_sno/failure/hub/install-events.txt`, `agent-validations.txt`, `managed_sno/state/hub/managedcluster.json` (conditions) and `failure/hub/logs/import-controller.log` |
| Update service patch missing on the SNO | `managed_sno/state/hub/policy-compliance.txt`, `managed_sno/state/sno/clusterversion.yaml` (`spec.upstream`; its `managedFields` entries name the field managers that own it), `managed_sno/failure/sno/configurationpolicies.yaml` |
| OpenShift AI not ready on the SNO (`verify-sno-openshift-ai`) | `managed_sno/logs/verify_sno_openshift_ai_*.log` (which policies, CSVs or DSC condition failed), `managed_sno/logs/parallel_openshift_ai.log` (the plugin deploy), `managed_sno/failure/sno/openshift-ai/` (Subscriptions, CSVs, InstallPlans, DataScienceCluster, IDMS/ITMS: no `plugin-mirrors-openshift-ai` IDMS means the mirrors policy hasn't reached the SNO), and the config-policy-controller log under `managed_sno/failure/sno/open-cluster-management-agent-addon/` |
| Plugin deploys wrong values / misconfiguration (e.g. a service enabled/disabled unexpectedly, bad hostname) | `landing-zone/config/` (input config, incl. `config/plugins/<plugin>.yaml`), `landing-zone/helm-values/` (what was actually rendered and applied) |

Worked example: an LVMS Quay rollout hang (OSAC-4957) showed only
`ProgressDeadlineExceeded` in the step log. `cluster/events.txt` had
`FailedScheduling … Insufficient memory` and `cluster/pods.txt` showed the surge pod
`Pending` — the node-local RWO PV pins Quay to one node, so a rolling-update surge pod
could not fit a second memory request there. That is invisible in the step log but obvious
in the bundle.

## Temporary Ansible Galaxy outage fallback

The CI image build and the GitHub E2E **Install Enclave Lab** step try Galaxy
first. If discovery of the default public Galaxy API returns HTTP 503, they can
install the collections offline from the immutable Quay artifact published by
[Enclave main run 51913660366](https://github.com/rh-ecosystem-edge/enclave/actions/runs/51913660366).
That run downloaded the seven direct collections and
`community.library_inventory_filtering_v1:1.1.5`, the dependency of
`community.general:13.5.0`. The CI helper checks the seven existing hashes plus
the fallback-only hash for that dependency before asking Ansible to install the
set. A change to the direct collection pins can make the snapshot unsuitable.

Packaged offline installs still use their bundled collections and requirements.
The **Build and Push Tarball** workflow still contacts Galaxy for its own
collection download on non-PR runs. Its PR runs skip that download. The
fallback reads an already published digest and does not wait for this workflow
to publish another tarball.

To disable the E2E workaround, remove `ENCLAVE_CI_GALAXY_FALLBACK` from the
GitHub **Install Enclave Lab** step. Once Galaxy is stable, revert the workaround
commit to restore the direct CI image install and remove the CI helper and pin.

## 6. Reproducing validation checks locally

The non-e2e checks map to Makefile targets you can run before pushing:

```bash
make -f Makefile.ci validate             # aggregate infrastructure checks
make -f Makefile.ci validate-shell       # shellcheck
make -f Makefile.ci validate-yaml        # yamllint
make -f Makefile.ci validate-ansible     # ansible-lint
make -f Makefile.ci validate-plugins     # plugin descriptors
make -f Makefile.ci validate-json-schema # config/defaults vs schemas
make -f Makefile.ci validate-osac-values # OSAC values overlay against the pinned chart schema
make python-unit-test                    # pytest
```

Run `validate-osac-values` separately; the aggregate `validate` target does not run it.

## Related docs

- [CI_WORKFLOWS.md](CI_WORKFLOWS.md) — what each workflow runs and how to trigger it
- [CI_RUNNER_SETUP.md](CI_RUNNER_SETUP.md) / [CI_RUNNER_MAINTENANCE.md](CI_RUNNER_MAINTENANCE.md) — runner host
- [ODF_CEPH_CI.md](ODF_CEPH_CI.md) — ODF/Ceph e2e specifics

