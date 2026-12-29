#!/usr/bin/env bash
# Cleanup script for Enclave Lab infrastructure

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

source "${ENCLAVE_DIR}/ci/lib/output.sh"
source "${ENCLAVE_DIR}/ci/lib/validation.sh"
source "${ENCLAVE_DIR}/ci/lib/common.sh"
source "${ENCLAVE_DIR}/ci/lib/config.sh"

CLUSTER_NAME="${ENCLAVE_CLUSTER_NAME:-enclave-test}"

info "=========================================="
info "Cleaning up infrastructure for: ${CLUSTER_NAME}"
info "=========================================="

# Reconstruct WORKING_DIR if not set
if [ -z "${WORKING_DIR:-}" ]; then
    if [ -n "${BASE_WORKING_DIR:-}" ]; then
        export WORKING_DIR="${BASE_WORKING_DIR}/${CLUSTER_NAME}"
        info "Reconstructed WORKING_DIR: ${WORKING_DIR}"
    else
        error "Neither WORKING_DIR nor BASE_WORKING_DIR is set"
        exit 1
    fi
fi

# Load the cluster's own network settings (subnet, bridges) from cluster-env.sh,
# written by vm_infra.py at create time. Non-fatal: the file may be gone already.
try_load_cluster_env "${CLUSTER_NAME}" || true

# ─── VM infrastructure teardown via vm_infra.py ───────────────────────────────
info "Destroying VM infrastructure (VMs, networks, pool)..."
_DESTROY_OK=false
if ENCLAVE_CI="$(enclave_ci_environment_bin)"; then
    # Pass env explicitly via `sudo env`: inline VAR=... prefixes are dropped by
    # sudo's env_reset, and `sudo -E` only preserves them when sudoers allows it.
    # destroy selects no subnet, so it needs only the cluster name and working dir.
    if sudo env \
       ENCLAVE_CLUSTER_NAME="${CLUSTER_NAME}" \
       ENCLAVE_DEPLOYMENT_MODE="${ENCLAVE_DEPLOYMENT_MODE:-disconnected}" \
       ENCLAVE_NUM_MASTERS="${ENCLAVE_NUM_MASTERS:-3}" \
       WORKING_DIR="${WORKING_DIR}" \
         "${ENCLAVE_CI}" environment destroy; then
        _DESTROY_OK=true
    else
        warning "vm_infra.py destroy reported errors — running manual virsh fallback"
    fi
else
    warning "Cannot set up the enclave-ci environment venv — falling back to manual virsh teardown"
fi

if [ "${_DESTROY_OK}" = "false" ]; then
    # Force-destroy any leftover VMs
    for dom in $(sudo virsh list --all --name 2>/dev/null | grep "^${CLUSTER_NAME}_" || true); do
        [ -z "$dom" ] && continue
        info "  Destroying: $dom"
        sudo virsh destroy "$dom" 2>/dev/null || true
        sudo virsh undefine "$dom" --nvram --remove-all-storage 2>/dev/null \
            || sudo virsh undefine "$dom" --remove-all-storage 2>/dev/null \
            || warning "  Failed to undefine $dom"
    done
    # Destroy leftover networks
    for net in $(sudo virsh net-list --all --name 2>/dev/null | grep "^${CLUSTER_NAME}-" || true); do
        [ -z "$net" ] && continue
        sudo virsh net-destroy "$net" 2>/dev/null || true
        sudo virsh net-undefine "$net" 2>/dev/null || true
        info "  Removed network: $net"
    done
fi

# ─── sushy-tools container ────────────────────────────────────────────────────
SUSHY_CONTAINER="sushy-tools-${CLUSTER_NAME}"
if sudo podman ps -a --format '{{.Names}}' | grep -q "^${SUSHY_CONTAINER}$"; then
    info "Stopping sushy-tools container: ${SUSHY_CONTAINER}"
    sudo podman stop "$SUSHY_CONTAINER" 2>/dev/null || warning "Failed to stop $SUSHY_CONTAINER"
    sudo podman rm "$SUSHY_CONTAINER" 2>/dev/null || warning "Failed to remove $SUSHY_CONTAINER"
else
    info "No sushy-tools container for cluster ${CLUSTER_NAME}"
fi

# ─── Firewall rules ───────────────────────────────────────────────────────────
if sudo firewall-cmd --state >/dev/null 2>&1; then
    if [ -n "${ENCLAVE_BMC_NETWORK:-}" ]; then
        SUBNET_ID=$(echo "$ENCLAVE_BMC_NETWORK" | awk -F. '{print $3}')
        BMC_PORT="$((8000 + SUBNET_ID))"
        info "Removing firewall port ${BMC_PORT}/tcp"
        for zone in $(sudo firewall-cmd --get-active-zones | grep -v "^\s" | grep -v "^$"); do
            sudo firewall-cmd --zone="$zone" --remove-port="${BMC_PORT}/tcp" 2>/dev/null || true
            sudo firewall-cmd --zone="$zone" --remove-port="${BMC_PORT}/tcp" --permanent 2>/dev/null || true
        done
    fi
fi

# ─── Orphaned bridge interfaces ───────────────────────────────────────────────
info "Cleaning up orphaned bridge interfaces for: ${CLUSTER_NAME}..."
for bridge in $(ip link show type bridge 2>/dev/null | grep -oE "${CLUSTER_NAME}-[a-z]" || true); do
    info "  Removing bridge: $bridge"
    if nmcli con show 2>/dev/null | grep -q "$bridge"; then
        sudo nmcli con delete "$bridge" 2>/dev/null || true
    fi
    sudo ip link set "$bridge" down 2>/dev/null || true
    sudo ip link delete "$bridge" 2>/dev/null || true
done

# ─── Ironic TLS material ───────────────────────────────────────────────────
# generate_ironic_cert.sh writes these under WORKING_DIR (mode 0600); the
# working-directory removal below deletes them, but remove them explicitly so
# the private key is gone even if a later cleanup step fails early.
if [ -n "${WORKING_DIR:-}" ]; then
    rm -f "${WORKING_DIR}/ironic-tls.key" "${WORKING_DIR}/ironic-tls.crt" || true
fi

# ─── Working directory cleanup ────────────────────────────────────────────────
# Validate the directory before rm -rf: canonicalize it and require a non-root path
# that ends in the cluster name, so a misconfigured CLUSTER_NAME / WORKING_DIR can never
# delete a parent (e.g. all of BASE_WORKING_DIR).
CLUSTER_DIR_TO_REMOVE=""
if [ -n "${CLUSTER_NAME}" ]; then
    for candidate in "${WORKING_DIR:-}" "${BASE_WORKING_DIR:+${BASE_WORKING_DIR}/${CLUSTER_NAME}}"; do
        [ -n "$candidate" ] && [ -d "$candidate" ] || continue
        real="$(readlink -f -- "$candidate" 2>/dev/null)" || continue
        [ -n "$real" ] || continue
        case "$real" in
            */"${CLUSTER_NAME}") ;;                      # must end in the cluster name
            *) continue ;;
        esac
        [ "$(dirname -- "$real")" != "/" ] || continue   # never a root-level directory
        CLUSTER_DIR_TO_REMOVE="$real"
        break
    done
fi

if [ -n "$CLUSTER_DIR_TO_REMOVE" ]; then
    info "Removing cluster working directory: $CLUSTER_DIR_TO_REMOVE"
    sudo rm -rf "$CLUSTER_DIR_TO_REMOVE" || warning "Failed to remove cluster directory"
fi

# ─── Landing-zone directory ───────────────────────────────────────────────────
BASE_DIR="${BASE_WORKING_DIR:-${WORKING_DIR%/${CLUSTER_NAME}}}"
LZ_DIR="${BASE_DIR}/landing-zone/${CLUSTER_NAME}"
if [ -d "$LZ_DIR" ]; then
    info "Removing landing-zone directory: $LZ_DIR"
    sudo rm -rf "$LZ_DIR" || warning "Failed to remove landing-zone directory"
fi

# ─── Orphaned private-mirror files ───────────────────────────────────────────
if [ -n "${HOME:-}" ]; then
    PRIVATE_MIRROR_HOME="${HOME}/private-mirror-${CLUSTER_NAME}.json"
    if [ -f "$PRIVATE_MIRROR_HOME" ]; then
        info "Removing private-mirror file: $PRIVATE_MIRROR_HOME"
        rm -f "$PRIVATE_MIRROR_HOME"
    fi
    # Remove orphaned private-mirror files from clusters with no active VMs
    if VIRSH_ALL=$(sudo virsh list --all 2>/dev/null); then
        while IFS= read -r mirror_file; do
            [ -z "$mirror_file" ] || [ ! -f "$mirror_file" ] && continue
            ORPHAN_CLUSTER=$(basename "$mirror_file" | sed 's/private-mirror-\(eci-[^.]*\)\.json/\1/')
            echo "${VIRSH_ALL}" | grep -qF "$ORPHAN_CLUSTER" && continue
            info "  Removing orphaned: $(basename "$mirror_file")"
            rm -f "$mirror_file"
        done < <(find "${HOME}" -maxdepth 1 -name "private-mirror-eci-*.json" 2>/dev/null || true)
    else
        warning "Could not query libvirt — skipping orphaned mirror file cleanup"
    fi
fi

# Subnets are no longer tracked in a ledger — vm_infra.py selects them from
# libvirt at create time, so there is nothing to release here. Removing the
# networks above (via vm_infra.py destroy) frees the subnet for reuse.

success "=========================================="
success "Cleanup complete for cluster: ${CLUSTER_NAME}"
success "=========================================="

# ─── Verification ─────────────────────────────────────────────────────────────
info ""
info "Verifying cleanup..."

LEFTOVER_VMS=$(sudo virsh list --all --name 2>/dev/null | grep -E "^${CLUSTER_NAME}_" || true)
if [ -n "$LEFTOVER_VMS" ]; then
    warning "Found leftover VMs after cleanup:"
    echo "$LEFTOVER_VMS"
else
    success "No leftover VMs"
fi

LEFTOVER_NETS=$(sudo virsh net-list --all 2>/dev/null | grep -E "${CLUSTER_NAME}" || true)
if [ -n "$LEFTOVER_NETS" ]; then
    warning "Found leftover networks:"
    echo "$LEFTOVER_NETS"
else
    success "No leftover networks"
fi

if [ -n "${BASE_WORKING_DIR:-}" ] && [ -d "${BASE_WORKING_DIR}/${CLUSTER_NAME}" ]; then
    warning "Leftover cluster working directory: ${BASE_WORKING_DIR}/${CLUSTER_NAME}"
else
    success "No leftover cluster working directory"
fi
