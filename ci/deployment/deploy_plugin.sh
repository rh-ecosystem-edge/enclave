#!/bin/bash
# Deploy a plugin to the OpenShift cluster
#
# This script connects to the Landing Zone VM and runs
# deploy-plugin.sh for the specified plugin.
#
# Usage: ./deploy_plugin.sh <plugin-name> [ansible-playbook extra args]
# Example: ./deploy_plugin.sh openshift-ai
#
# To mirror a plugin's content without deploying it, use mirror-plugin.yaml
# (e.g. make mirror-plugin PLUGIN=openshift-ai), not a --tags filter: tag
# filtering does not propagate into the playbook's include_tasks.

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

# Check arguments
if [ $# -lt 1 ]; then
    error "Usage: $0 <plugin-name> [ansible-playbook extra args]"
    error "Example: $0 openshift-ai"
    exit 1
fi

PLUGIN_NAME="$1"
shift

# Validate plugin name format (prevent path traversal)
if [[ ! "$PLUGIN_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    error "Invalid plugin name: '$PLUGIN_NAME'"
    error "Plugin name must match: ^[A-Za-z0-9][A-Za-z0-9._-]*$"
    exit 1
fi

# Validate plugin exists locally
if [ ! -f "${ENCLAVE_DIR}/plugins/${PLUGIN_NAME}/plugin.yaml" ]; then
    error "Plugin not found: plugins/${PLUGIN_NAME}/plugin.yaml"
    exit 1
fi

# Validate required environment variables

# Determine cluster name for dynamic config file
ENCLAVE_CLUSTER_NAME="${ENCLAVE_CLUSTER_NAME:-enclave-test}"

# Source cluster environment
load_cluster_env

# Landing Zone IP (static DHCP lease, from cluster-env.sh)
CLUSTER_IP="${ENCLAVE_LZ_CLUSTER_IP:-}"

if [ -z "$CLUSTER_IP" ]; then
    error "Could not determine Landing Zone IP address"
    exit 1
fi

# Setup SSH configuration
setup_ssh_config "$CLUSTER_IP"

# Deployment mode: connected or disconnected (default: disconnected)
DEPLOYMENT_MODE="${ENCLAVE_DEPLOYMENT_MODE:-disconnected}"

check_clair_import=false
if [[ "${CLAIR_IMPORT_CHECK:-false}" == true ]]; then
    if [[ "$PLUGIN_NAME" != clair-import || "$DEPLOYMENT_MODE" != disconnected || "$#" -ne 0 ]]; then
        error "The Clair import check requires the full disconnected clair-import playbook"
        exit 1
    fi
    check_clair_import=true
fi

info "Deploying plugin: $PLUGIN_NAME"
info "Landing Zone: $CLUSTER_IP"
info "Deployment mode: $DEPLOYMENT_MODE"
info ""

# Verify SSH connectivity
if ! ssh_test_connection; then
    error "Cannot connect to Landing Zone at $CLUSTER_IP"
    exit 1
fi

# Verify Enclave Lab is installed
if ! ssh_file_exists "$LZ_ENCLAVE_DIR/plugins/${PLUGIN_NAME}/plugin.yaml"; then
    error "Plugin not found on Landing Zone: $LZ_ENCLAVE_DIR/plugins/${PLUGIN_NAME}/plugin.yaml"
    exit 1
fi

if ! ssh_file_exists "$LZ_ENCLAVE_DIR/config/global.yaml"; then
    error "config/global.yaml not found at $LZ_ENCLAVE_DIR"
    error "Run 'make -f Makefile.ci install-enclave' first"
    exit 1
fi

LZ_WORKING_DIR="/home/${LZ_USER}/sessions/1"
EXTRA_VARS_CONTENT="workingDir: ${LZ_WORKING_DIR}
"

# Set disconnected mode based on DEPLOYMENT_MODE
if [ "$DEPLOYMENT_MODE" = "connected" ]; then
    EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}disconnected: false
"
else
    EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}disconnected: true
"
fi

# Set storage plugin from STORAGE_PLUGIN env var (overrides default in config)
if [ -n "${STORAGE_PLUGIN:-}" ]; then
    EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}storage_plugin: ${STORAGE_PLUGIN}
"
    info "Storage plugin: $STORAGE_PLUGIN"
fi

# Set enabled plugins from ENABLED_PLUGINS env var (comma-separated)
if [ -n "${ENABLED_PLUGINS:-}" ]; then
    EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}enabled_plugins:
"
    IFS=',' read -ra _plugins <<< "$ENABLED_PLUGINS"
    for _plugin in "${_plugins[@]}"; do
        _plugin="${_plugin// /}"  # trim whitespace
        EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}  - ${_plugin}
"
    done
    info "Enabled plugins: $ENABLED_PLUGINS"
fi

# Copy AAP license file to Landing Zone if AAP_LICENSE_FILE is set
if [ -n "${AAP_LICENSE_FILE:-}" ] && { [ "$PLUGIN_NAME" = "aap" ] || [ "$PLUGIN_NAME" = "osac" ]; }; then
    if [ ! -f "$AAP_LICENSE_FILE" ]; then
        error "AAP license file not found: $AAP_LICENSE_FILE"
        exit 1
    fi
    LZ_AAP_LICENSE="${LZ_HOME}/aap-license.zip"
    info "Copying AAP license file to Landing Zone: $LZ_AAP_LICENSE"
    # shellcheck disable=SC2086  # SSH_OPTS needs word splitting
    scp $SSH_OPTS "$AAP_LICENSE_FILE" "${LZ_SSH}:${LZ_AAP_LICENSE}"
    # shellcheck disable=SC2086  # SSH_OPTS needs word splitting
    ssh $SSH_OPTS "$LZ_SSH" "chmod 600 '$LZ_AAP_LICENSE'"
    EXTRA_VARS_CONTENT="${EXTRA_VARS_CONTENT}osacAapLicenseFile: ${LZ_AAP_LICENSE}
"
    # Generate OSAC plugin config on LZ if it doesn't exist (CI environments)
    # shellcheck disable=SC2086  # SSH_OPTS needs word splitting
    if ! ssh $SSH_OPTS "$LZ_SSH" "test -f $LZ_ENCLAVE_DIR/config/plugins/osac.yaml"; then
        info "Generating config/plugins/osac.yaml on Landing Zone"
        if [ -n "${OSAC_CHART_VERSION:-}" ]; then
            if [[ ! "$OSAC_CHART_VERSION" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
                error "Invalid OSAC_CHART_VERSION: '$OSAC_CHART_VERSION'"
                error "Version must match: ^[A-Za-z0-9][A-Za-z0-9._-]*$"
                exit 1
            fi
        fi
        # shellcheck disable=SC2086,SC2087  # SSH_OPTS needs word splitting, we want client-side expansion
        ssh $SSH_OPTS "$LZ_SSH" "mkdir -p $LZ_ENCLAVE_DIR/config/plugins && cat > $LZ_ENCLAVE_DIR/config/plugins/osac.yaml" <<OSAC_EOF
---
osacAapLicenseFile: "${LZ_AAP_LICENSE}"
${OSAC_CHART_VERSION:+osacChartVersion: "${OSAC_CHART_VERSION}"}
osacTestUsers: true
# Connected CI installs the exporter and the lag alert (it is inert without a
# Prometheus to evaluate it).
osacMetering:
  kafkaExporter:
    enabled: true
    lagAlert:
      enabled: true
OSAC_EOF
    fi
fi

# Generate RHBK plugin config on LZ if absent: mint a throwaway self-signed CA
# so the tenant OIDC IdP CA path is exercised end to end.
if [ "$PLUGIN_NAME" = "rhbk" ]; then
    # shellcheck disable=SC2086  # SSH_OPTS needs word splitting
    if ! ssh $SSH_OPTS "$LZ_SSH" "test -f $LZ_ENCLAVE_DIR/config/plugins/rhbk.yaml"; then
        info "Generating config/plugins/rhbk.yaml on Landing Zone with a self-signed tenant IdP CA"
        CERT_DIR=$(mktemp -d)
        # shellcheck disable=SC2064  # expand CERT_DIR now for the trap
        trap "rm -rf '$CERT_DIR'" EXIT
        openssl req -x509 -newkey rsa:2048 -keyout "$CERT_DIR/ca.key" -out "$CERT_DIR/ca.crt" \
            -days 3650 -nodes -subj "/CN=Enclave E2E OIDC IdP CA" \
            -addext "basicConstraints=critical,CA:TRUE" 2>/dev/null
        # shellcheck disable=SC2086,SC2087  # SSH_OPTS needs word splitting, we want client-side expansion
        ssh $SSH_OPTS "$LZ_SSH" "mkdir -p $LZ_ENCLAVE_DIR/config/plugins && cat > $LZ_ENCLAVE_DIR/config/plugins/rhbk.yaml" <<RHBK_EOF
---
rhbk_oidc_idp_ca_pem: |
$(sed 's/^/  /' "$CERT_DIR/ca.crt")
RHBK_EOF
        rm -rf "$CERT_DIR"
        trap - EXIT
    fi
fi

# Quote each extra argument for the recipe shell and escape dollars for Make.
extra_args=""
if [ "$#" -gt 0 ]; then
    printf -v extra_args ' %q' "$@"
    extra_args="${extra_args//\$/\$\$}"
fi
printf -v extra_args_q '%q' "$extra_args"
printf -v enclave_dir_q '%q' "$LZ_ENCLAVE_DIR"

info "Running deploy-plugin.sh for $PLUGIN_NAME..."
# shellcheck disable=SC2086  # SSH_OPTS needs word splitting
if ssh $SSH_OPTS "$LZ_SSH" "
    set -e
    cd $enclave_dir_q
    export PATH='$LZ_WORKING_DIR/bin':\"\$PATH\"
    export KUBECONFIG='$LZ_WORKING_DIR/ocp-cluster/auth/kubeconfig'
    # Keep potentially sensitive task warnings out of shared logs.
    export ANSIBLE_ACTION_WARNINGS=false ANSIBLE_DEPRECATION_WARNINGS=false
    vars_file=\$(mktemp /tmp/enclave-plugin-vars.XXXXXXXX)
    trap 'rm -f -- \"\$vars_file\"' EXIT
    cat > \"\$vars_file\"
    if $check_clair_import; then
        bash ci/deployment/check_clair_import.sh '$LZ_WORKING_DIR' \"\$vars_file\"
        exit
    fi
    extra_args=$extra_args_q
    ./deploy-plugin.sh '$PLUGIN_NAME' 'WORKING_DIR=$LZ_WORKING_DIR' \
        \"AP_FLAGS=-e @\$vars_file\$extra_args\"
" <<< "$EXTRA_VARS_CONTENT"; then
    success "Plugin deployed successfully: $PLUGIN_NAME"
else
    PLUGIN_EXIT_CODE=$?
    error "Plugin deployment failed: $PLUGIN_NAME (exit code: $PLUGIN_EXIT_CODE)"
    exit "$PLUGIN_EXIT_CODE"
fi
