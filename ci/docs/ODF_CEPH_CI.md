# ODF External Ceph Architecture for CI

This document describes the containerized Ceph cluster used to provide external storage for ODF (OpenShift Data Foundation) E2E testing in CI.

## Overview

ODF in external mode connects to a pre-existing Ceph cluster rather than deploying its own. For CI, we run a single-node Ceph cluster on the Landing Zone VM using cephadm. All Ceph daemons run as podman containers on the LZ, which shares the same libvirt network as the OpenShift nodes.

```text
CI Runner Machine (runs: [self-hosted, odf])
├── libvirt VMs
│   ├── Landing Zone VM (192.168.X.2)
│   │   ├── Ceph cluster (cephadm, podman containers)
│   │   │   ├── MON  – port 3300/6789
│   │   │   ├── MGR  – prometheus metrics port 9283
│   │   │   ├── OSDs – 3x 300GB loopback files (/var/lib/ceph-loops/osd-{0,1,2}.img)
│   │   │   └── RGW  – S3-compatible, port 7480
│   │   ├── Enclave Lab (Ansible playbooks)
│   │   └── ~/ceph-config/  (generated config files)
│   │
│   └── Master nodes (192.168.X.10+)
│       └── reach Ceph directly via cluster network (192.168.X.2)
│
└── sushy-tools container (existing)
```

**Key advantage**: All VMs share the same libvirt cluster network. No firewall rules needed. OpenShift pods reach Ceph at `192.168.X.2:9283/7480` directly -- no SDN routing issues.

## Storage Architecture

### Loopback OSDs with LVM

Cephadm filters out raw loop devices, so each OSD uses an LVM stack:

```text
Sparse file (300GB)         Loop device          LVM
osd-0.img  ──────────>  /dev/loop0  ──────>  ceph-vg0/ceph-lv0  ──> OSD.0
osd-1.img  ──────────>  /dev/loop1  ──────>  ceph-vg1/ceph-lv1  ──> OSD.1
osd-2.img  ──────────>  /dev/loop2  ──────>  ceph-vg2/ceph-lv2  ──> OSD.2
```

- Files are **sparse** (`truncate -s 300G`) -- only consume disk as data is written
- LZ is ephemeral (destroyed after each CI run), so no systemd loopback service is needed
- Single-node replication: `osd_pool_default_size=1` (no redundancy, CI-only)
- CI uses **300GB** OSDs (set by `setup_ceph_on_lz.sh`); the `setup_ceph.sh`
  standalone default is 50GB. See [Capacity and sizing](#capacity-and-sizing)
  for why 300GB.

### Ceph Services

| Service | Port | Purpose |
|---------|------|---------|
| MON | 3300, 6789 | Cluster state, consensus |
| MGR | 9283 | Prometheus metrics (required by ODF StorageCluster) |
| OSDs | 6800-7300 | Data storage daemons |
| RGW | 7480 | S3-compatible object gateway (Quay backend) |

### Pools

| Pool | Purpose |
|------|---------|
| `ceph-rbd` | RBD block storage for ODF StorageCluster (backs all cluster PVCs, incl. Quay/Clair Postgres) |
| `default.rgw.buckets.data` | RGW object data -- holds the mirrored image blobs; **fills first** and drives OSD sizing |
| Default pools | Internal Ceph pools (`.mgr`, `.rgw.root`, `default.rgw.*` metadata, etc.) |

### S3 / RGW

- User: `quay-ci` (system user with full access)
- Bucket: `quay-storage` (pre-created for Quay mirror registry)
- Used as Quay's `RadosGWStorage` backend instead of `LocalStorage`

## Capacity and sizing

The single biggest operational failure mode of this setup is **Ceph running out
of disk**. Sizing exists to keep the OSDs comfortably below the `full_ratio`
wall throughout a disconnected mirror.

### OSD sizing

`vm_infra.py` emits `ENCLAVE_CEPH_OSD_SIZE_GB` in `cluster-env.sh` and owns the
sizing together with the LZ disk; `setup_ceph_on_lz.sh` consumes it (an explicit
`OSD_SIZE_GB` env still wins). Plain ODF runs **3 x 300GB** loopback OSDs =
900GB raw, ~855GB usable at `osd_pool_default_size=1`; ODF+SNO runs
**3 x 700GB** = 2100GB raw, on a **3000 GiB** LZ disk. `setup_ceph.sh` also
tunes `mon_data_avail_warn` from the default 30% down to 20%: the mon's disk
warning would otherwise fire on the LZ's space-constrained single disk before
the OSD `full_ratio` — the real constraint — does.

Why 300GB for plain ODF: a disconnected mirror pushes **~512GB** of image blobs
into RadosGW's `default.rgw.buckets.data`. The earlier 200GB OSDs (600GB raw)
overflowed -- one OSD crossed `full_ratio` and froze the whole cluster (see
below). 300GB keeps the hottest OSD near ~63% for the current imageset, leaving
headroom for imageset growth.

Why 700GB for ODF+SNO: the combined ODF+SNO+openshift-ai workload writes ~1.3 TiB
into Ceph. At 3x500GB the CRUSH variance (hottest OSD ~1.09x) put OSD 0 at 95%
(full_ratio) with the average at only 87%; 3x700GB keeps the hottest OSD near 68%.
The OSD backing files are sparse — the LZ disk usage (~2.4T of 3000 GiB) depends on
the actual data volume, not the provisioned OSD size.

### The full-ratio failure mode (read this before touching sizing)

Ceph enforces three usage thresholds:

| Threshold | Default | Effect |
|-----------|---------|--------|
| `nearfull_ratio` | 0.85 | HEALTH_WARN, still writable |
| `backfillfull_ratio` | 0.90 | blocks backfill/rebalance |
| `full_ratio` | 0.95 | **blocks ALL writes cluster-wide** |

When *any single* OSD crosses `full_ratio`, Ceph enters `HEALTH_ERR` and stops
accepting writes across the **entire** cluster (all pools report full). Because
every cluster PVC -- including Quay's and Clair's Postgres -- lives on
`ceph-rbd`, their commits hang indefinitely.

The observed symptom is misleading: Quay's `boot.py` runs synchronously before
the web server starts, blocks on its first Postgres **commit** (an RBD write),
never binds `:8080`, and is then killed by its startup/liveness probes -- a
permanent crashloop that looks like a Quay/app bug. Reads still work
(`select 1` returns in milliseconds); only **writes** freeze. If ODF Quay is
crashlooping during the operators/mirror phase, check Ceph health first. The
hub Quay wait after the mirror rollout (`wait_hub_quay_after_rollout.yaml`)
fails fast in this case, naming the not-running `quay-app` pods, so follow that
failure straight to Ceph health instead of waiting for a downstream 503.

### ODF 4.21 requires `HEALTH_OK`

ODF 4.21's ocs-operator maps any external Ceph health other than `HEALTH_OK` to an
`Upgradeable=False` condition, and that negative condition prevents the StorageCluster
from ever reaching `Available` (the wait then times out even though NooBaa is ready).
Single-node CI Ceph runs replica-less pools on purpose (`osd_pool_default_size=1`),
which would report `POOL_NO_REDUNDANCY`/`HEALTH_WARN`. `setup_ceph.sh` therefore
disables `mon_warn_on_pool_no_redundancy` so the external cluster reports `HEALTH_OK`;
do not re-enable it for the single-node CI cluster. As a guard for any other warning
(monitor disk, recent crash, ...), the script's final check polls for `HEALTH_OK` for up
to 5 minutes and prints `ceph health detail` if it never arrives, so the run fails fast
with the real cause instead of waiting for the StorageCluster timeout. The poll matters:
transient warnings such as `PG_AVAILABILITY` right after the RBD pool/RGW creation clear
on their own.

Warnings that only appear later (e.g. `MON_DISK_LOW` as the mirror fills the Landing
Zone) cannot be caught at setup time. They surface in the ODF diagnostics
(`StorageCluster` Upgradeable message and `CephCluster` health) and in the ODF plugin
failure message, which queries the CephCluster and prints its state, health and health
details.

### Landing Zone disk sizing

The LZ disk is sized by `vm_infra.py` (via `LANDINGZONE_DISK`), which creates the LZ
volume; `provision_landing_zone.sh` writes the cloud image into it and resizes to that
size. For disconnected+odf it is **1500GB**; the ODF + SNO/OpenShift AI job uses
**3000GB**.

It must be that large because the content lands on the LZ **twice**:

- the LZ registry mirror (core + ODF + SNO + openshift-ai, ~600-700 GiB), and
- the Ceph loopback OSD files under `/var/lib/ceph-loops` (~1.3 TiB actual for the
  hub Quay's RadosGW data plus the SNO's RBD PVCs)

plus the OS, Ceph mon and per-run session data. The OSD backing files are sparse:
the LZ disk usage depends on the actual data volume, not the provisioned OSD size.
See the `LANDINGZONE_DISK` row in [`vm-infra.md`](vm-infra.md) for the
connected / disconnected / disconnected+odf values.

### Why grow rather than shrink the mirror

ODF runs solo on its runner (~251 GiB RAM, nvme with multiple TiB free), so
there is ample room to grow the OSDs and LZ disk. Trimming the imageset would
also relieve pressure but cuts operator coverage (e.g. cnv/aap), so growing
capacity is preferred while the host has headroom.

## Networking

Ceph runs on the Landing Zone VM, which is on the same libvirt cluster network as the OpenShift master nodes. All communication is direct:

```text
Master node (192.168.X.10) -> Landing Zone (192.168.X.2:9283/7480) -- same L2 network
```

No firewall configuration is needed. No gateway routing. No SDN workarounds.

## How ODF Config Flows to the Cluster

```text
setup_ceph.sh runs on LZ (via SSH from CI runner)
  ↓ writes files to ~/ceph-config/
  ├── odf_external_config.json
  └── quay_backend_rgw_config.yaml

setup_ceph_on_lz.sh (Step 5)
  ├── appends quayBackendRGWConfiguration → config/global.yaml
  └── writes odfExternalConfig           → config/plugins/odf.yaml

Ansible loads config/global.yaml + config/plugins/odf.yaml (auto-loaded by load-vars.yaml)
  ↓
plugins/odf/tasks/deploy.yaml reads odfExternalConfig variable
  ↓
Creates Secret: rook-ceph-external-cluster-details (base64-encoded JSON)
Creates StorageCluster CR with externalStorage.enable: true
```

No GitHub secrets needed. Config is generated and consumed within the same CI run.

### External-mode CSI credentials

ODF creates the external CephCluster with `spec.csi.skipUserCreation: true`, so Rook
does **not** create the `rook-csi-rbd-*` Secrets (or their cephx users) for it;
ocs-operator creates those Secrets from the entries in `odfExternalConfig` instead.
The generated JSON must therefore contain:

- `rook-csi-rbd-provisioner` — `{userID: csi-rbd-provisioner, userKey: ...}`
- `rook-csi-rbd-node` — `{userID: csi-rbd-node, userKey: ...}`

`setup_ceph.sh` creates the matching `client.csi-rbd-*` cephx users and, when the
official `ceph-external-cluster-details-exporter.py` is unavailable, includes both
entries in the manually generated JSON.

If they are missing, every PVC on `ocs-external-storagecluster-ceph-rbd` stays
Pending with `failed to provision volume ... error getting secret
"rook-csi-rbd-provisioner" in namespace openshift-storage: secrets
"rook-csi-rbd-provisioner" not found`, and the StorageCluster never reaches
`Available`, which fails "Bootstrap: Operators" after the 10-minute
`Wait for StorageCluster to be available` timeout.

## CI Workflow Integration

### Runner Labels

ODF runs use the runner labels `[self-hosted, odf]`. The `odf` label ensures ODF jobs are routed to runners with sufficient disk space for Ceph loopback OSDs. Unlike the other E2E jobs (which run on the `enclave-large-aws` AWS pool), ODF stays on the dedicated `odf` servers, since it needs a Ceph-capable instance type.

### Ceph Setup Step

After installing Enclave Lab on the LZ, the workflow runs `make -f Makefile.ci setup-ceph` which:

1. SSHs to the Landing Zone
2. Installs lvm2 if needed
3. Runs `setup_ceph.sh` with LZ-appropriate settings (small OSDs, no systemd service, no firewall)
4. Verifies config files were created

This step is conditional on `STORAGE_PLUGIN == 'odf'` and is skipped for LVMS runs.

### Slash Commands

| Command | Description |
|---------|-------------|
| `/test e2e-disconnected-odf` | Disconnected mode E2E with ODF storage |

## Setup

### CI Setup (Automatic)

Ceph is set up automatically during each ODF CI run. No manual setup or GitHub secrets are needed.

The `setup_ceph_on_lz.sh` script handles everything:

```bash
# This is called automatically by: make -f Makefile.ci setup-ceph
# You don't need to run it manually
./ci/infrastructure/setup_ceph_on_lz.sh
```

### Manual Setup (Standalone)

For running `setup_ceph.sh` directly on a machine (not via CI):

```bash
sudo ./ci/infrastructure/setup_ceph.sh
```

The script is idempotent. Environment variables for customization:

| Variable | Default | Description |
|----------|---------|-------------|
| `CEPH_HOST_IP` | auto-detected | Host IP for Ceph to bind to |
| `CEPH_RELEASE` | `reef` | Ceph release to install |
| `OSD_COUNT` | `3` | Number of loopback OSDs |
| `OSD_SIZE_GB` | `50` | Size per OSD (sparse). CI uses **300** (plain ODF) or **700** (ODF+SNO) from `cluster-env.sh`'s `ENCLAVE_CEPH_OSD_SIZE_GB` — see [Capacity and sizing](#capacity-and-sizing) |
| `RGW_PORT` | `7480` | RadosGW port |
| `LOOP_DIR` | `/var/lib/ceph-loops` | Directory for loopback image files |
| `SKIP_LOOPBACK_SERVICE` | `false` | Skip systemd loopback service |
| `SKIP_FIREWALL` | `false` | Skip firewall configuration |
| `CEPH_CONFIG_DIR` | unset | Write config files for CI consumption |

### Verification

```bash
# Cluster health
sudo cephadm shell -- ceph health        # expect HEALTH_OK
sudo cephadm shell -- ceph osd tree      # expect 3 OSDs up

# Disk pressure (see "Capacity and sizing" -- a full OSD freezes all writes)
sudo cephadm shell -- ceph -s            # watch for HEALTH_ERR / "full osd(s)" / "pool(s) full"
sudo cephadm shell -- ceph df            # raw vs per-pool usage; watch default.rgw.buckets.data
sudo cephadm shell -- ceph osd df        # per-OSD %USE vs the 0.95 full_ratio wall

# RGW / S3
curl http://localhost:7480/
sudo cephadm shell -- radosgw-admin bucket stats --bucket=quay-storage

# Containers
sudo podman ps --format 'table {{.Names}}\t{{.Status}}' | grep ceph
```

### Teardown

For standalone installations (CI runs clean up automatically via `make -f Makefile.ci clean`):

```bash
FSID=$(sudo cephadm shell -- ceph fsid)
sudo cephadm rm-cluster --force --zap-osds --fsid $FSID
sudo losetup -D
sudo rm -rf /var/lib/ceph-loops
for i in 0 1 2; do
    sudo lvremove -f ceph-vg${i}/ceph-lv${i} 2>/dev/null
    sudo vgremove -f ceph-vg${i} 2>/dev/null
done
sudo systemctl disable ceph-loopback.service 2>/dev/null
sudo rm -f /etc/systemd/system/ceph-loopback.service
```

## Files

| File | Purpose |
|------|---------|
| `ci/infrastructure/setup_ceph.sh` | Ceph cluster setup (runs on LZ or standalone) |
| `ci/infrastructure/setup_ceph_on_lz.sh` | SSH wrapper; writes `config/plugins/odf.yaml` and appends RGW config to `config/global.yaml` |
| `ci/infrastructure/ceph-attach-loops.sh` | Boot-time loop device re-attachment helper |
| `ci/deployment/deploy_phase.sh` | Runs an Ansible playbook phase on the Landing Zone |
| `ci/deployment/deploy_plugin.sh` | Runs `./deploy-plugin.sh <name>` on the Landing Zone |
| `ci/infrastructure/generate_enclave_vars.sh` | Overrides `storage_plugin` and `quayBackend` when ODF |
| `.github/workflows/e2e-deployment.yml` | Adds setup-ceph step (conditional on ODF) |
| `.github/workflows/slash-command.yml` | Adds `/test e2e-*-odf` commands |
