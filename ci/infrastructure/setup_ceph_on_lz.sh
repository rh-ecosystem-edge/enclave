#!/bin/bash
# Set up a Ceph cluster on the Landing Zone VM for ODF CI testing
#
# This script SSHs to the Landing Zone and runs setup_ceph.sh remotely.
# The LZ is on the same libvirt network as the OpenShift nodes, so
# Ceph is directly reachable without firewall or routing workarounds.
#
# After setup, config files are written to ~/ceph-config/ on the LZ and merged
# into config/global.yaml (RGW config) and config/plugins/odf.yaml (ODF config).
#
# Usage: ./setup_ceph_on_lz.sh
# Environment:
#   OSD_SIZE_GB            - Size per OSD in GB (default: ENCLAVE_CEPH_OSD_SIZE_GB
#                            from cluster-env.sh — 300 plain ODF, 700 ODF+SNO)
#   ENCLAVE_CLUSTER_NAME   - Cluster name (default: enclave-test)

set -euo pipefail

# Detect Enclave repository root
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

# Source shared utilities
source "${ENCLAVE_DIR}/ci/lib/output.sh"
source "${ENCLAVE_DIR}/ci/lib/validation.sh"
source "${ENCLAVE_DIR}/ci/lib/config.sh"
source "${ENCLAVE_DIR}/ci/lib/network.sh"
source "${ENCLAVE_DIR}/ci/lib/ssh.sh"
source "${ENCLAVE_DIR}/ci/lib/common.sh"

# Validate required environment variables

# Determine cluster name for dynamic config file
ENCLAVE_CLUSTER_NAME="${ENCLAVE_CLUSTER_NAME:-enclave-test}"

# Source cluster environment
load_cluster_env

# Configuration
CLUSTER_NAME="${ENCLAVE_CLUSTER_NAME:-enclave-test}"
LZ_VM_NAME="${CLUSTER_NAME}_landingzone_0"

# Landing Zone IP (static DHCP lease, from cluster-env.sh)
CLUSTER_IP="${ENCLAVE_LZ_CLUSTER_IP:-}"

if [ -z "$CLUSTER_IP" ]; then
    error "Could not determine Landing Zone IP address"
    exit 1
fi

# Setup SSH configuration
setup_ssh_config "$CLUSTER_IP"

# 3 loopback OSDs of this size back the LZ Ceph (RadosGW object store + RBD).
# vm_infra.py emits ENCLAVE_CEPH_OSD_SIZE_GB in cluster-env.sh and owns the
# sizing with the LZ disk: 300GB for plain ODF, 700GB for ODF+SNO.
OSD_SIZE_GB="${OSD_SIZE_GB:-${ENCLAVE_CEPH_OSD_SIZE_GB:-300}}"

info "========================================="
info "Ceph Setup on Landing Zone"
info "========================================="
info ""
info "Landing Zone VM: $LZ_VM_NAME"
info "Landing Zone IP: $CLUSTER_IP"
info "OSD size: ${OSD_SIZE_GB}GB"
info ""

# Step 1: Verify SSH connectivity
info "Step 1: Verifying Landing Zone connectivity..."
if ! ssh_test_connection; then
    error "Cannot connect to Landing Zone at $CLUSTER_IP"
    exit 1
fi
success "Landing Zone accessible"

# Resolve actual home directory on LZ (handles root, non-standard homes)
resolve_lz_home

# Step 2: Ensure lvm2 is installed on LZ (required for OSD creation)
info "Step 2: Ensuring lvm2 is installed on Landing Zone..."
# shellcheck disable=SC2086
ssh $SSH_OPTS "$LZ_SSH" "rpm -q lvm2 &>/dev/null || sudo dnf install -y lvm2"
success "lvm2 available"

# Step 3: Run setup_ceph.sh on the Landing Zone
info "Step 3: Running Ceph setup on Landing Zone..."
info "  This will bootstrap a single-node Ceph cluster with 3 loopback OSDs"
info ""

CEPH_CONFIG_DIR="${LZ_HOME}/ceph-config"

# shellcheck disable=SC2086
ssh -t $SSH_OPTS "$LZ_SSH" "sudo CEPH_HOST_IP=${CLUSTER_IP} \
    LOOP_DIR=/var/lib/ceph-loops \
    OSD_SIZE_GB=${OSD_SIZE_GB} \
    SKIP_LOOPBACK_SERVICE=true \
    SKIP_FIREWALL=true \
    CEPH_CONFIG_DIR=${CEPH_CONFIG_DIR} \
    bash ${LZ_ENCLAVE_DIR}/ci/infrastructure/setup_ceph.sh"

# Step 4: Verify config files were created
info ""
info "Step 4: Verifying config files on Landing Zone..."

if ! ssh_file_exists "${CEPH_CONFIG_DIR}/odf_external_config.json"; then
    error "ODF external config not found at ${CEPH_CONFIG_DIR}/odf_external_config.json"
    exit 1
fi

if ! ssh_file_exists "${CEPH_CONFIG_DIR}/quay_backend_rgw_config.yaml"; then
    error "Quay RGW config not found at ${CEPH_CONFIG_DIR}/quay_backend_rgw_config.yaml"
    exit 1
fi

success "Config files verified on Landing Zone"

# Step 5: Write Ceph configs into their respective Enclave config files
# RGW config appended to config/global.yaml; ODF plugin config written to config/plugins/odf.yaml
info ""
info "Step 5: Writing Ceph/ODF configuration to config files..."
GLOBAL_VARS="${LZ_ENCLAVE_DIR}/config/global.yaml"
ODF_VARS="${LZ_ENCLAVE_DIR}/config/plugins/odf.yaml"

# shellcheck disable=SC2086
ssh $SSH_OPTS "$LZ_SSH" bash -s -- "${GLOBAL_VARS}" "${CEPH_CONFIG_DIR}" "${ODF_VARS}" <<'REMOTE_SCRIPT'
set -euo pipefail
GLOBAL_VARS="$1"
CEPH_CONFIG_DIR="$2"
ODF_VARS="$3"
RGW_CONFIG=$(cat "${CEPH_CONFIG_DIR}/quay_backend_rgw_config.yaml")
ODF_CONFIG=$(cat "${CEPH_CONFIG_DIR}/odf_external_config.json")
[[ -n "${RGW_CONFIG}" ]] || { echo "ERROR: quay_backend_rgw_config.yaml is empty" >&2; exit 1; }
[[ -n "${ODF_CONFIG}" ]] || { echo "ERROR: odf_external_config.json is empty" >&2; exit 1; }
printf '\nquayBackendRGWConfiguration: %s\n' "${RGW_CONFIG}" >> "${GLOBAL_VARS}"
mkdir -p "$(dirname "${ODF_VARS}")"
{
  printf 'odfExternalConfig: |-\n'
  jq -ce 'map(select(.name != "rook-csi-rbd-node" and
                     .name != "rook-csi-rbd-provisioner"))' \
    "${CEPH_CONFIG_DIR}/odf_external_config.json" | sed 's/^/  /'
} > "${ODF_VARS}"
chmod 600 "${ODF_VARS}"
REMOTE_SCRIPT
success "global.yaml updated with quayBackendRGWConfiguration"
success "config/plugins/odf.yaml written with odfExternalConfig"

info ""
info "========================================="
info "Ceph Setup Complete"
info "========================================="
info ""
info "Ceph cluster running on Landing Zone at $CLUSTER_IP"
info "Config files: ${CEPH_CONFIG_DIR}/"
info "  - odf_external_config.json"
info "  - quay_backend_rgw_config.yaml"
info ""
