# GitHub Actions Workflows Guide

This guide explains how to use the GitHub Actions CI/CD workflows for Enclave Lab.

## Overview

Enclave Lab uses GitHub Actions for automated testing and validation with four main workflows:

1. **PR Validation** - Fast code quality checks on every PR
2. **E2E Deployment** - Full cluster deployment testing (connected and disconnected modes)
3. **Cleanup** - Infrastructure maintenance
4. **Operator Upgrade Paths** - Check upgrade paths in filtered disconnected operator catalogs

## Workflow 1: PR Validation

**Purpose**: Fast code quality checks that run on every pull request

**Trigger**: Automatic on PR open, update, or reopen

**Duration**: ~5-10 minutes

**Runs on**: GitHub-hosted runners (no CI machine needed)

### What It Checks

- ✅ Shell script syntax (shellcheck)
- ✅ YAML formatting (yamllint)
- ✅ Ansible playbook syntax (ansible-lint)
- ✅ Makefile syntax

### How to Use

This workflow runs automatically on every PR. No manual action needed.

To test locally before pushing:
```bash
make -f Makefile.ci validate
```

### Viewing Results

1. Go to your PR on GitHub
2. Click "Checks" tab
3. View "Code Quality Checks" results
4. If failed, click to see detailed error messages

### Fixing Failures

Common fixes:
```bash
# Fix shell script issues (same scope as CI: scripts/, ci/, src/)
make -f Makefile.ci validate-shell

# Fix YAML formatting
yamllint .

# Fix Ansible issues
ansible-lint playbooks/

# Fix all at once
make -f Makefile.ci validate
```

---

## Workflow 2: E2E Deployment

**Purpose**: Full end-to-end cluster deployment testing in connected and disconnected modes

Connected and disconnected are two independent workflows — `E2E Connected`
(`e2e-connected.yml`) and `E2E Disconnected` (`e2e-disconnected.yml`) — that both
call the reusable single-mode workflow `e2e-deployment.yml` (`workflow_call` only).
The paths-filter/decision logic lives in the `./.github/actions/check-e2e-needed`
composite action. Running them as separate workflows removes duplication and lets
`e2e-spot-retry.yml` retry each mode independently.

**Trigger**:
- `E2E Disconnected`: automatic on every PR, merge queue, nightly schedule
  (03:00 UTC daily), and manual dispatch
- `E2E Connected`: nightly schedule (03:00 UTC daily) and manual dispatch only —
  it does **not** run per PR or in the merge queue. Disconnected already covers PR
  validation, and running both modes on every PR gains little.

**Duration**: ~90-120 minutes (connected), ~180-360 minutes (disconnected)

**Runs on**: Self-hosted AWS runners — `enclave-large-aws`, one flat pool serving
all non-ODF E2E (PR, merge queue, manual dispatch, OSAC PR, and scheduled/nightly).
ODF disconnected runs stay on the standalone `odf` runners (see ODF_CEPH_CI.md).

### Jobs

Each workflow calls the reusable `e2e-deployment.yml`, which runs:

| Job | Description |
|-----|-------------|
| `check-e2e-needed` | Decides whether to run and which storage plugin to use (via the composite action) |
| `e2e` | The single-mode deployment (connected or disconnected, per `mode` input) |
| `e2e-gate` | Fixed-name job that always reports a conclusion, so E2E can be a required check |

On PRs only disconnected appears as a workflow run/check; connected runs nightly
(and on demand). Both appear as separate workflow runs so you can see which mode
failed and retry them independently.

**Required check.** `E2E Disconnected / E2E disconnected gate` is the required PR
status check (it replaced the retired *Infrastructure Verification* workflow,
whose create-infra → provision-LZ → install-enclave → clean steps E2E already
runs). The `e2e-gate` job exists because the `e2e` deploy job's name varies by
storage plugin (`(lvms)`/`(odf)`) and so cannot be required directly. The gate
passes when the deploy succeeded or was legitimately skipped (no
deployment-relevant files changed), and fails when the deploy failed, was
cancelled, or was spot-killed — so nothing merges without a green E2E gate. A
spot-killed run is re-run automatically by `e2e-spot-retry.yml`; a maintainer can
still force-merge via admin bypass when they know a failure is unrelated.

### What It Does

1. Pre-flight checks
1. Create infrastructure
1. Provision Landing Zone
1. Install Enclave Lab
1. Deploy cluster through all phases (1-7)
1. Verify cluster health (see Cluster Verification)
1. Deploy and verify the SNO managed cluster, when `additional-sno-vm` is set
1. Deploy the day-2 plugins in `enabled-plugins` (each runs its own `post-validate`, if it has one)
1. Verify the installation history (see Installation History Verification)
1. Collect artifacts and diagnostics
1. Cleanup infrastructure
1. Slack notification (nightly/manual)

### How to Use

**Automatic (PR)**:
The `E2E Disconnected` workflow runs automatically on every PR with E2E-relevant file
changes. `E2E Connected` does not run on PRs — it runs nightly and on manual dispatch.

**Manual Dispatch**:

1. Go to Actions tab
2. Select "E2E Connected" or "E2E Disconnected"
3. Click "Run workflow"
4. Configure options:
   - **storage-plugin**: connected supports lvms/vast-csi; disconnected also supports odf (default: lvms)
   - **cert-type** (disconnected only): TLS certificate type for ingress/API/Ironic certs; empty = self-signed,
     `zerossl-ecdsa` = real certificate via ZeroSSL DNS-01 challenge (default: empty)
   - **additional-sno-vm** (disconnected only): Add an SNO managed cluster on an additional VM,
     installed via assisted-service and imported into ACM, with OpenShift AI on it (default:
     false). Runs on the dedicated `enclave-large-sno-openshift-ai-aws` runner and adds about four hours.
   - **skip-cleanup**: Leave infrastructure running (default: false)
   - **send-slack-notification**: Send Slack notification (default: false)

**SNO managed cluster** (`additional-sno-vm`): besides manual dispatch, it is enabled in
the weekly ODF run (`e2e-odf-schedule.yml`) and on disconnected PRs that change the SNO CI
scripts (`ci/deployment/deploy_sno.sh`, `ci/deployment/label_sno.sh`,
`ci/utils/run_parallel.sh`, `ci/verification/verify_sno*.sh`,
`src/enclave_ci/enclave_ci/verify/**`),
`src/enclave_ci/enclave_ci/environment/vm_infra.py`,
`ci/infrastructure/generate_enclave_vars.sh`, discovery (`plugins/node-management/**`,
`playbooks/07-configure-discovery.yaml`), the update service policy
(`operators/cincinnati-operator/**`), the openshift-ai plugin (`plugins/openshift-ai/**`) or
the plugin fleet mirrors (`playbooks/tasks/configure_plugin_fleet_mirrors.yaml`,
`files/plugin-fleet-mirrors/**`). After the bootstrap phases and the hub verification, one
step (`deploy-sno-openshift-ai`, through `ci/utils/run_parallel.sh`) runs in parallel:
- the SNO install on the discovered VM, without the `openshift-samples` capability, and
  its ACM import (`deploy_sno.sh`);
 - the openshift-ai plugin deployment (`./deploy-plugin.sh openshift-ai` on the Landing Zone),
   which mirrors its content into the hub Quay and creates its policies without rolling out
   the hub. It is deployed only here, never through `enabled-plugins`.

The SNO/OpenShift AI job uses the dedicated storage-less runner regardless of whether the storage plugin is LVMS or ODF. The step waits for both and reports each result and duration (step outputs `sno` and
`openshift_ai`). Then: the SNO health (`verify-sno`), the update service patch of its
`ClusterVersion.spec.upstream` (`verify-sno-update-service`), the
`sovcloud.open-cluster-management.io/openshift-ai=true` label on the SNO
(`label-sno-openshift-ai`), and OpenShift AI on it (`verify-sno-openshift-ai`: the
`model-*` and `plugin-mirrors-openshift-ai` policies Compliant, every operator installed,
`default-dsc` Ready with KServe Managed). Each check runs once its prerequisites
succeeded, even if an earlier check, or the openshift-ai deployment, failed. SNO runs get
four more hours of timeout (600 minutes, 840 on a schedule). Diagnostics are under
`managed_sno/` in the artifacts bundle. See
[docs/design/sno-managed-cluster-ci.md](../../docs/design/sno-managed-cluster-ci.md).

**Note on real certificates** (`cert-type` set): The workflow calls `make -f Makefile.ci generate-ironic-cert`
before deployment to obtain a real Ironic TLS certificate via a DNS-01 challenge against
Hetzner DNS. Ingress and API certificates are requested by `generate_enclave_vars.sh` during
environment setup. Disconnected mode always enables Ironic HTTPS (`ENCLAVE_IRONIC_HTTPS=true`).
Real-cert runs require the additional repository secrets listed in the Runner Setup guide:
`HETZNER_API_TOKEN`, `ZEROSSL_EAB_KID`, `ZEROSSL_EAB_HMAC_KEY`, `ACME_EMAIL`, and
`ENCLAVE_BASE_DOMAIN`.

**Slash Commands**:
- `/test e2e-connected` - Dispatch connected mode only
- `/test e2e-disconnected` - Dispatch disconnected mode only

### Cluster Verification

Right after bootstrap, `verify-cluster` (`enclave-ci verify cluster`,
`src/enclave_ci/enclave_ci/verify/`) checks the following once and fails listing
whatever does not hold, each with its condition reason and message (or the registry's
`/health/instance` body, curl's exit code when a registry does not answer or cuts off
its answer, the `oc` error of a failed query, or the SSH error when the Landing Zone
does not answer). A resource without its `Available` (pools: `Updated`)
condition counts as `Unknown`:
- Kubeconfig is accessible
- ClusterVersion is Available, and not Progressing or Failing
- Nodes are Ready
- Cluster operators are Available and not Degraded
- MachineConfigPools are Updated, and not Updating or Degraded
- Hub Quay is Available and its `/health/instance` answers 200
- Landing Zone mirror registry (`quayHostname`, default `mirror.<baseDomain>`) `/health/instance` answers 200 (disconnected mode only)

### Installation History Verification

At the end of the deployment, `verify-history` (`make -f Makefile.ci verify-history`, which
runs `enclave-ci verify history`) checks the installation history the run left on the Landing
Zone (see [Enclave Version and Installation History](../../docs/VERSION_AND_HISTORY.md)). A
mismatch fails the run. The history must hold exactly the operations the run performed:

- One `deploy-plugin` entry for the storage plugin, deployed during bootstrap.
- One `bootstrap` entry, written by the `finalize` bootstrap step.
- One `deploy-plugin` entry per day-2 plugin. In disconnected mode, it is preceded by a
  `mirror-plugin` entry if the plugin has content to mirror (operators, additional images, or
  local Helm charts with `extractImages`).

Every entry must have format version 1 and result `success`, the release line and identity of the
checkout, a completed cluster version on that line, and no `skipped_phases`. Its plugin versions
must match the plugin descriptors: `declared` operator versions, and fresh `mirrored` ranges
(only each operator's `version`). `enclave version show` on the Landing Zone must report the same
line, identity, last operation and plugin state.

The expected identity is the checkout's `.version`, else its `HEAD` commit
(`ci/lib/identity.sh`). The copy on the Landing Zone excludes `.git`, so `install_enclave.sh`
writes that identity to its `.version` when the checkout has no usable one.

The history file and the `enclave version show` JSON are collected under
`landing-zone/installation-history/` in the run artifacts.

### E2E OSAC

`E2E OSAC` (`e2e-osac.yml`) deploys connected-mode OSAC and alternates the chart
release line tested by scheduled runs. The `OSAC_CHART_LINES` workflow
configuration in `e2e-osac.yml` currently contains `0.4,0.5`; the scheduled dispatch selects one by
UTC epoch day, so each line runs every two days. Adding another line is a one-entry
change. Within the selected line, CI picks the newest chart tag in lifecycle order:
`nightly`, then `rc`, then the final release (e.g. `0.4.0`, `0.4.1-rc.1`).

PR runs skip this discovery and use the pinned chart from `plugins/osac/defaults.yaml`.
Manual dispatch can select `auto` (the same UTC-day rotation) or force a line such as
`0.4` or `0.5`.

---

## Workflow 3: Cleanup

**Purpose**: Infrastructure cleanup and maintenance

**Trigger**:
- Manual dispatch (Actions tab)
- Weekly schedule (Sunday 4 AM UTC)

**Duration**: ~5-15 minutes

**Runs on**: Self-hosted runner (CI machine)

### Cleanup Levels

**Standard** (default):
- Runs `make -f Makefile.ci clean`
- Removes Enclave test infrastructure
- Quick and safe

**Deep**:
- Standard cleanup
- Force destroy remaining VMs
- Remove networks
- Clean working directory

**Full**:
- Deep cleanup
- Stop sushy-tools containers
- Remove libvirt pools
- Clean dangling interfaces
- Nuclear option for stuck infrastructure

### How to Use

**Manual Cleanup**:

1. Go to Actions tab
2. Select "Cleanup Infrastructure"
3. Click "Run workflow"
4. Choose cleanup level

**Scheduled Cleanup**:

Runs automatically every Sunday at 4 AM UTC with standard cleanup.

### When to Use Each Level

- **Standard**: Regular cleanup after tests
- **Deep**: Infrastructure is stuck or behaving oddly
- **Full**: Complete reset needed, things are really broken

---

## Workflow 4: Operator Upgrade Paths

**Purpose**: Check that a disconnected upgrade can reach the proposed core and
plugin operator pins using the bundles retained in the filtered catalogs.

**Trigger**: Pull requests from branches in this repository that change any of:

- `defaults/operators.yaml`, `defaults/catalogs.yaml`, or `defaults/control_binaries.yaml`
- `plugins/**/plugin.yaml`, `templates/**`, or `src/**`
- `pyproject.toml`, `uv.lock`, or
  [`.github/workflows/operator-upgrade-paths.yml`](../../.github/workflows/operator-upgrade-paths.yml)

**Runs on**: Self-hosted `pr-validation-aws` runners, using the resolved CI image
in rootless Podman. The workflow uses `PULL_SECRET` to read the upstream catalogs.

### What It Checks

The checker uses the first parent of the PR merge commit as its baseline.
It compares the operator pins and rendered upgrade imagesets and skips unchanged
selections. For each changed selection, it runs the pinned `oc-mirror --v2 --dry-run`
and reads the filtered catalog. This does not copy payload images or deploy a cluster.

In the **Check filtered operator catalogs** job summary:

- **PASS** means the target is present and, where a baseline exists, the catalog
  contains a route from the baseline CSV. A route through `skipRange` shows one
  set of feasible hops; OLM may select different hops on a cluster.
- **FAIL** means the target is missing or the checker found no upgrade path.
- **WARNING** means the checker could not evaluate a `skipRange` and found no
  other route. The warning alone does not fail the job.
- **ERROR** means catalog collection or inspection failed. Registry authentication
  errors are reported here, separately from missing upgrade paths.

### Run Locally

From a Linux checkout with `uv` and the pinned `oc-mirror` runtime libraries
available (install `gpgme` on RHEL), pass the commit whose pins represent the
installed versions and a registry authentication file:

```bash
uv run --locked --no-dev --package enclave-ci enclave-ci operator-upgrade-check \
  --base-sha "$(git merge-base HEAD origin/main)" --authfile "$HOME/pull-secret.json"
```

Use `--base-sha 'HEAD^1'` to reproduce the baseline from a PR merge checkout.
You can pass `--oc-mirror PATH` to reuse a local executable if it matches
the pinned archive.

---

## Common Workflows

### Testing a PR

1. Create PR
2. PR Validation runs automatically
3. If changes are significant, add `test-infra` label
4. If testing cluster deployment, add `test-e2e` label

### Debugging Failed Tests

1. Check workflow logs in Actions tab
2. Download artifacts
3. Look for error messages in logs
4. If infrastructure is stuck, run cleanup workflow

### Nightly Regression Testing

E2E workflow runs automatically every day at 03:00 UTC (both connected and disconnected modes).
Review results the following morning.

### Infrastructure Maintenance

Cleanup workflow runs automatically every Sunday at 4 AM UTC.
Prevents resource accumulation.

---

## Best Practices

### For Developers

✅ **DO**:
- Run `make -f Makefile.ci validate` locally before pushing
- Use `test-infra` label for infrastructure changes
- Use `test-e2e` label sparingly (long running)
- Check workflow results before asking for review

❌ **DON'T**:
- Push without running validation
- Add `test-e2e` to every PR (expensive)
- Leave failed workflows without investigation
- Ignore cleanup failures

### For Reviewers

✅ **DO**:
- Check that PR Validation passed
- Request `test-infra` for infrastructure changes
- Request `test-e2e` for significant changes
- Review workflow artifacts if tests fail

---

## Troubleshooting

See [CI_TROUBLESHOOTING.md](CI_TROUBLESHOOTING.md) for detailed troubleshooting guide.

### Quick Fixes

**Workflow stuck in queue**:
- Check if another workflow is running
- Workflows queue on shared CI machine

**Workflow failed at pre-flight**:
- Check GitHub secrets are configured
- Verify runner is online (Settings → Actions → Runners)

**Infrastructure creation failed**:
- Check CI machine has enough resources
- Run cleanup workflow (deep level)

**Can't access cluster**:
- Download kubeconfig artifact
- Check deployment.log for errors
- SSH to Landing Zone for debugging

---

## Monitoring

### Check Runner Status

Settings → Actions → Runners
- Runner should show "Idle" when not running workflows
- If "Offline", check runner service on CI machine

### Check Workflow History

Actions tab → Select workflow → View runs
- See success/failure trends
- Download artifacts from past runs
- Review timing data

### Resource Usage

Monitor CI machine:
```bash
# Disk space
df -h /opt/clusters

# RAM usage
free -g

# Running VMs
sudo virsh list --all

# Active networks
sudo virsh net-list --all
```

---

## Next Steps

- [CI Runner Setup](CI_RUNNER_SETUP.md) - Set up the self-hosted runner
- [CI Troubleshooting](CI_TROUBLESHOOTING.md) - Fix common issues
- [Deployment Guide](DEPLOYMENT_GUIDE.md) - Full deployment documentation
