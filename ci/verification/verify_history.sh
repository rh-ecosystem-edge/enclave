#!/bin/bash
# Verify the installation history an e2e run left on the Landing Zone.
#
# Runs `enclave-ci verify history` (src/enclave_ci/enclave_ci/verify/history.py),
# which checks <workingDir>/history/enclave.jsonl and `enclave version show` against
# what the run deployed:
#   - mode:              ENCLAVE_DEPLOYMENT_MODE (default: disconnected)
#   - bootstrap plugins: STORAGE_PLUGIN (default: lvms)
#   - day-2 plugins:     ENABLED_PLUGINS without the storage plugins (lvms, odf),
#                        plus openshift-ai when ENCLAVE_SNO_VM_ENABLED=true
#   - identity:          this checkout's identity (checkout_identity)
#
# Usage: ./verify_history.sh

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

source "${ENCLAVE_DIR}/ci/lib/output.sh"
source "${ENCLAVE_DIR}/ci/lib/config.sh"
source "${ENCLAVE_DIR}/ci/lib/ssh.sh"
source "${ENCLAVE_DIR}/ci/lib/identity.sh"

load_cluster_env

LZ_IP="${ENCLAVE_LZ_CLUSTER_IP:-}"
if [ -z "$LZ_IP" ]; then
    error "Cannot find Landing Zone IP"
    exit 1
fi
setup_ssh_config "$LZ_IP"

MODE="${ENCLAVE_DEPLOYMENT_MODE:-disconnected}"
BOOTSTRAP_PLUGINS="${STORAGE_PLUGIN:-lvms}"

DAY2_PLUGINS=()
IFS=',' read -ra _enabled <<< "${ENABLED_PLUGINS:-}"
for _plugin in "${_enabled[@]}"; do
    _plugin=$(trim_plugin_token "$_plugin")
    case "$_plugin" in
        ""|lvms|odf) ;;
        *) DAY2_PLUGINS+=("$_plugin") ;;
    esac
done
if [ "${ENCLAVE_SNO_VM_ENABLED:-false}" = "true" ]; then
    DAY2_PLUGINS+=("openshift-ai")
fi
DAY2_CSV="$(IFS=','; echo "${DAY2_PLUGINS[*]}")"

IDENTITY="$(checkout_identity "$ENCLAVE_DIR")"

info "Verifying installation history on $LZ_IP (mode: $MODE, identity: $IDENTITY)"
info "  bootstrap plugins: $BOOTSTRAP_PLUGINS"
info "  day-2 plugins: ${DAY2_CSV:-none}"

cd "$ENCLAVE_DIR"
uv run --quiet --frozen --package enclave-ci enclave-ci verify history \
    --lz-ip "$LZ_IP" --lz-user "$LZ_USER" \
    --session-dir "${LZ_HOME}/sessions/1" --enclave-dir "$LZ_ENCLAVE_DIR" \
    --mode "$MODE" --identity "$IDENTITY" \
    --bootstrap-plugins "$BOOTSTRAP_PLUGINS" --day2-plugins "$DAY2_CSV" \
    --checkout "$ENCLAVE_DIR"
success "Installation history verified"
