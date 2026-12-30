#!/bin/bash
# CI Artifact Collection Script
#
# Collects diagnostics for CI debugging based on collection level
#
# Usage:
#   ./collect_ci_artifacts.sh <level> <output_dir>
#
# Levels:
#   basic        - Essential info only - for all jobs
#   infra        - Infrastructure diagnostics - for infra jobs
#   deployment   - Full deployment diagnostics - for E2E jobs
#   full         - Everything including cluster diagnostics - on failure
#
# Example:
#   ./collect_ci_artifacts.sh infra ./artifacts

set -euo pipefail

# Check arguments
if [ $# -lt 2 ]; then
    echo "Usage: $0 <level> <output_dir>"
    echo "Levels: basic, infra, deployment, full"
    exit 1
fi

LEVEL="$1"
OUTPUT_DIR="$2"
TIMESTAMP=$(date +%Y%m%d-%H%M%S)

# Detect Enclave repository root
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

# Source shared utilities
source "${ENCLAVE_DIR}/ci/lib/output.sh"
source "${ENCLAVE_DIR}/ci/lib/config.sh"
source "${ENCLAVE_DIR}/ci/lib/network.sh"

# Load cluster-env.sh (non-fatal) so ENCLAVE_* facts are available for diagnostics.
try_load_cluster_env || true

# Track collection warnings/errors
COLLECTION_WARNINGS=0
COLLECTION_ERRORS=0

# Custom wrapper functions with [INFO]/[WARN]/[ERROR] prefixes for this script
info() {
    echo -e "${GREEN}[INFO]${NC} $1"
}

warn() {
    echo -e "${YELLOW}[WARN]${NC} $1"
    COLLECTION_WARNINGS=$((COLLECTION_WARNINGS + 1))
    # Emit GitHub annotation if in CI
    if [ -n "${GITHUB_ACTIONS:-}" ]; then
        echo "::warning file=collect_ci_artifacts.sh,title=Collection Warning::$1"
    fi
}

error() {
    echo -e "${RED}[ERROR]${NC} $1"
    COLLECTION_ERRORS=$((COLLECTION_ERRORS + 1))
}

# Create base output directories (landing-zone and cluster created on-demand)
mkdir -p "${OUTPUT_DIR}"/{system,libvirt,network,bmc}

info "Starting artifact collection (level: $LEVEL)"
info "Output directory: $OUTPUT_DIR"

#####################################
# SYSTEM COLLECTION FUNCTIONS
#####################################

collect_system_info() {
    info "Collecting system information..."
    {
        echo "=== System Info ==="
        uname -a
        cat /etc/os-release 2>/dev/null || true
        echo ""
        echo "=== Uptime ==="
        uptime
        echo ""
        echo "=== Memory ==="
        free -h
        echo ""
        echo "=== Disk Usage ==="
        df -h
        echo ""
        echo "=== CPU Info ==="
        lscpu | head -20
    } > "${OUTPUT_DIR}/system/system-info.txt" 2>&1
}

collect_system_processes() {
    info "Collecting process information..."
    ps auxf > "${OUTPUT_DIR}/system/processes.txt" 2>&1 || true
    top -b -n 1 > "${OUTPUT_DIR}/system/top-snapshot.txt" 2>&1 || true
}

collect_system_performance() {
    info "Collecting performance metrics..."
    iostat -x 1 3 > "${OUTPUT_DIR}/system/iostat.txt" 2>&1 || true
    vmstat 1 3 > "${OUTPUT_DIR}/system/vmstat.txt" 2>&1 || true
}

collect_system_logs() {
    info "Collecting system logs..."
    {
        echo "=== Recent Journal Errors ==="
        # Filter out harmless virtqemud "End of file" errors during VM shutdowns
        sudo journalctl -p err -n 100 --no-pager | grep -v "virtqemud.*End of file while reading data" || true
        echo ""
        echo "=== libvirt Logs ==="
        sudo journalctl -u libvirtd -u virtqemud -n 200 --no-pager | grep -v "End of file while reading data" || true
    } > "${OUTPUT_DIR}/system/system-logs.txt" 2>&1
}

#####################################
# LIBVIRT COLLECTION FUNCTIONS
#####################################

collect_libvirt_vms() {
    info "Collecting VM information..."
    {
        echo "=== VM List ==="
        sudo virsh list --all
        echo ""
        echo "=== VM Details ==="
        for vm in $(sudo virsh list --all --name); do
            if [ -n "$vm" ]; then
                echo "--- VM: $vm ---"
                sudo virsh dominfo "$vm" 2>&1 || true
                echo ""
                echo "VM State:"
                sudo virsh domstate "$vm" 2>&1 || true
                echo ""
                echo "VM IP Addresses:"
                sudo virsh domifaddr "$vm" 2>&1 || true
                echo ""
            fi
        done
    } > "${OUTPUT_DIR}/libvirt/vms.txt" 2>&1
}

collect_libvirt_vm_xml() {
    info "Collecting VM XML definitions..."
    # Only collect enclave/eci VMs to avoid clutter
    for vm in $(sudo virsh list --all --name | grep -E 'enclave|eci'); do
        if [ -n "$vm" ]; then
            sudo virsh dumpxml "$vm" 2>&1 | sudo tee "${OUTPUT_DIR}/libvirt/vm-${vm}.xml" >/dev/null || true
        fi
    done
}

collect_libvirt_networks() {
    info "Collecting network information..."
    {
        echo "=== Network List ==="
        sudo virsh net-list --all
        echo ""
        echo "=== Network Details ==="
        for net in $(sudo virsh net-list --all --name); do
            if [ -n "$net" ]; then
                echo "--- Network: $net ---"
                sudo virsh net-info "$net" 2>&1 || true
                echo ""
                echo "DHCP Leases:"
                sudo virsh net-dhcp-leases "$net" 2>&1 || true
                echo ""
            fi
        done
    } > "${OUTPUT_DIR}/libvirt/networks.txt" 2>&1
}

collect_libvirt_network_xml() {
    info "Collecting network XML definitions..."
    # Only collect enclave/eci networks
    for net in $(sudo virsh net-list --all --name | grep -E 'enclave|eci'); do
        if [ -n "$net" ]; then
            sudo virsh net-dumpxml "$net" 2>&1 | sudo tee "${OUTPUT_DIR}/libvirt/network-${net}.xml" >/dev/null || true
        fi
    done
}

collect_libvirt_storage() {
    info "Collecting storage pool information..."
    {
        echo "=== Storage Pools ==="
        sudo virsh pool-list --all
        echo ""
        for pool in $(sudo virsh pool-list --all --name); do
            if [ -n "$pool" ]; then
                echo "--- Pool: $pool ---"
                sudo virsh pool-info "$pool" 2>&1 || true
                echo ""
            fi
        done
    } > "${OUTPUT_DIR}/libvirt/storage.txt" 2>&1
}

#####################################
# NETWORK COLLECTION FUNCTIONS
#####################################

collect_network_interfaces() {
    info "Collecting network interface configuration..."
    {
        echo "=== Network Interfaces ==="
        ip addr show
        echo ""
        echo "=== Link Status ==="
        ip link show
        echo ""
        echo "=== Routes ==="
        ip route show
        echo ""
        echo "=== Routing Tables ==="
        ip route show table all
    } > "${OUTPUT_DIR}/network/interfaces.txt" 2>&1
}

collect_network_bridges() {
    info "Collecting bridge information..."
    {
        echo "=== Bridges ==="
        ip link show type bridge
        echo ""
        echo "=== Bridge Details ==="
        for br in $(ip link show type bridge | grep -o '^[0-9]*: [^:]*' | cut -d: -f2 | tr -d ' '); do
            echo "--- Bridge: $br ---"
            ip addr show "$br" 2>&1 || true
            echo ""
            echo "Bridge Links:"
            bridge link show dev "$br" 2>&1 || true
            echo ""
            echo "Bridge FDB:"
            bridge fdb show dev "$br" 2>&1 || true
            echo ""
        done
    } > "${OUTPUT_DIR}/network/bridges.txt" 2>&1
}

collect_network_firewall() {
    info "Collecting firewall configuration..."
    {
        echo "=== Firewall Status ==="
        sudo systemctl status firewalld --no-pager || echo "firewalld not running"
        echo ""
        echo "=== Firewall Zones ==="
        sudo firewall-cmd --list-all-zones 2>&1 || true
        echo ""
        echo "=== iptables Filter Rules ==="
        sudo iptables -L -n -v 2>&1 || true
        echo ""
        echo "=== iptables NAT Rules ==="
        sudo iptables -t nat -L -n -v 2>&1 || true
    } > "${OUTPUT_DIR}/network/firewall.txt" 2>&1
}

collect_network_dns() {
    info "Collecting DNS configuration..."
    {
        echo "=== /etc/resolv.conf ==="
        cat /etc/resolv.conf
        echo ""
        echo "=== DNS Test (google.com) ==="
        nslookup google.com || dig google.com || echo "DNS tools not available"
        echo ""
        echo "=== dnsmasq Status ==="
        sudo systemctl status dnsmasq --no-pager 2>&1 || echo "dnsmasq not running"
        echo ""
        if sudo systemctl is-active dnsmasq >/dev/null 2>&1; then
            echo "=== dnsmasq Configuration ==="
            sudo cat /etc/dnsmasq.conf 2>/dev/null || true
            echo ""
            echo "=== dnsmasq Logs ==="
            sudo journalctl -u dnsmasq -n 100 --no-pager 2>&1 || true
        else
            echo "NOTE: dnsmasq not running is normal - DNS resolution typically handled by:"
            echo "  - systemd-resolved (127.0.0.1:53)"
            echo "  - NetworkManager dnsmasq plugin"
            echo "  - libvirt dnsmasq (for VM networks)"
        fi
    } > "${OUTPUT_DIR}/network/dns.txt" 2>&1
}

collect_bmc_status() {
    info "Collecting BMC emulation status..."

    # BMC endpoint comes from cluster-env.sh (ENCLAVE_BMC_ENDPOINT), emitted by vm_infra.py.
    local bmc_endpoint="${ENCLAVE_BMC_ENDPOINT:-}"
    if [ -n "$bmc_endpoint" ]; then
        info "BMC endpoint from cluster-env.sh: $bmc_endpoint"
    else
        bmc_endpoint="https://100.64.1.1:8001"
        warn "ENCLAVE_BMC_ENDPOINT not set, using default: $bmc_endpoint"
    fi

    {
        echo "=== Sushy-tools Service Status ==="
        sudo systemctl status sushy-emulator --no-pager 2>&1 || echo "sushy-emulator service not found"
        echo ""
        echo "=== Sushy-tools Containers ==="
        sudo podman ps -a --filter "name=sushy-tools" --format "table {{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}" 2>&1 || echo "No sushy-tools containers found"
        echo ""
        echo "=== Sushy-tools Processes ==="
        ps aux | grep -i sushy | grep -v grep || echo "No sushy processes found"
        echo ""
        echo "=== BMC Endpoint Test ($bmc_endpoint) ==="
        # Try HTTPS first, fallback to HTTP
        if ! curl -k -m 5 "${bmc_endpoint/http:/https:}/redfish/v1/Systems" 2>&1; then
            echo "HTTPS failed, trying HTTP..."
            curl -k -m 5 "${bmc_endpoint}/redfish/v1/Systems" 2>&1 || echo "BMC endpoint not accessible"
        fi
        echo ""
        echo "=== Sushy Service Logs ==="
        sudo journalctl -u sushy-emulator -n 100 --no-pager 2>&1 || echo "No sushy service logs"
        echo ""
        echo "=== Sushy Container Logs ==="
        # Collect logs from all sushy-tools containers (cluster-specific naming)
        for container in $(sudo podman ps -a --filter "name=sushy-tools" --format "{{.Names}}" 2>/dev/null); do
            echo "--- Container: $container ---"
            sudo podman logs "$container" 2>&1 || echo "Could not get logs for $container"
            echo ""
        done
        if ! sudo podman ps -a --filter "name=sushy-tools" --format "{{.Names}}" 2>/dev/null | grep -q .; then
            echo "No sushy-tools containers found"
        fi
    } > "${OUTPUT_DIR}/bmc/bmc-status.txt" 2>&1
}

#####################################
# LANDING ZONE SSH HELPERS
#####################################

# Shared SSH options for every Landing Zone connection. ConnectTimeout only
# bounds connection setup, so the wrappers below add a runner-side execution
# deadline via `timeout` to ensure a stalled remote command or transfer can
# never block collection indefinitely.
LZ_SSH_OPTS=(-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -q)

# ssh_lz <lz_ip> <remote-command...>
# Override the default per-call deadline with LZ_CMD_TIMEOUT (seconds), e.g.
#   LZ_CMD_TIMEOUT=600 ssh_lz "$lz_ip" "..."
# ssh -n keeps calls from consuming the caller's stdin (e.g. a loop reading a
# file list), which would otherwise stop the loop after the first iteration.
ssh_lz() {
    local lz_ip="$1"
    shift
    timeout -k 10 "${LZ_CMD_TIMEOUT:-120}" ssh -n "${LZ_SSH_OPTS[@]}" cloud-user@"$lz_ip" "$@"
}

# scp_lz <scp-args...> -- callers pass cloud-user@<ip>:<remote> and a local dest.
scp_lz() {
    timeout -k 10 "${LZ_CMD_TIMEOUT:-300}" scp "${LZ_SSH_OPTS[@]}" "$@"
}

# ssh_lz_script <lz_ip> <remote-env> -- runs the script read from stdin on the LZ
# (bash -s), with the same deadline as ssh_lz. For multi-line remote scripts that
# would be unreadable as an escaped string.
ssh_lz_script() {
    local lz_ip="$1" remote_env="$2"
    timeout -k 10 "${LZ_CMD_TIMEOUT:-120}" ssh "${LZ_SSH_OPTS[@]}" cloud-user@"$lz_ip" "${remote_env} bash -s"
}

#####################################
# LANDING ZONE COLLECTION FUNCTIONS
#####################################

get_landing_zone_vm_name() {
    # From cluster-env.sh, else the naming convention.
    echo "${ENCLAVE_LZ_VM_NAME:-${ENCLAVE_CLUSTER_NAME:-enclave-test}_landingzone_0}"
}

get_landing_zone_ip() {
    # Authoritative static-lease IP from cluster-env.sh, with a live virsh fallback.
    if [ -n "${ENCLAVE_LZ_CLUSTER_IP:-}" ]; then
        echo "${ENCLAVE_LZ_CLUSTER_IP}"
        return
    fi
    local lz_vm_name cluster_network
    lz_vm_name=$(get_landing_zone_vm_name)
    cluster_network="${ENCLAVE_CLUSTER_NETWORK:-192.168.2.0/24}"
    get_vm_ip_on_network "$lz_vm_name" "$cluster_network"
}

test_lz_ssh() {
    local lz_ip="$1"

    ssh_lz "$lz_ip" "echo connected" >/dev/null 2>&1
}

collect_lz_system_info() {
    local lz_ip="$1"

    mkdir -p "${OUTPUT_DIR}/landing-zone"
    info "Collecting Landing Zone system information..."
    ssh_lz "$lz_ip" "
        echo '=== OS Info ==='
        cat /etc/os-release
        echo ''
        echo '=== Kernel ==='
        uname -a
        echo ''
        echo '=== Hostname ==='
        hostname
        echo ''
        echo '=== Memory ==='
        free -h
        echo ''
        echo '=== Disk ==='
        df -h
        echo ''
        echo '=== Network Interfaces ==='
        ip addr show
        echo ''
        echo '=== Routes ==='
        ip route show
    " > "${OUTPUT_DIR}/landing-zone/system-info.txt" 2>&1 || warn "Could not collect LZ system info"
}

collect_lz_dns_config() {
    local lz_ip="$1"

    info "Collecting Landing Zone DNS configuration..."
    ssh_lz "$lz_ip" "
        echo '=== /etc/resolv.conf ==='
        cat /etc/resolv.conf
        echo ''
        echo '=== DNS Test (google.com) ==='
        nslookup google.com 2>&1 || dig google.com 2>&1 || echo 'DNS tools not available'
        echo ''
        echo '=== DNS Test (quay.io) ==='
        nslookup quay.io 2>&1 || dig quay.io 2>&1 || echo 'DNS tools not available'
    " > "${OUTPUT_DIR}/landing-zone/dns.txt" 2>&1 || warn "Could not collect LZ DNS config"
}

collect_lz_deployment_logs() {
    local lz_ip="$1"

    mkdir -p "${OUTPUT_DIR}/landing-zone"
    info "Collecting deployment logs from Landing Zone..."

    # Tar all deployment logs on remote
    ssh_lz "$lz_ip" "cd /home/cloud-user/enclave && tar czf /tmp/deployment-logs-${TIMESTAMP}.tar.gz deployment_*.log 2>/dev/null" || warn "No deployment logs found"

    # Copy and extract
    if scp_lz cloud-user@"$lz_ip":/tmp/deployment-logs-${TIMESTAMP}.tar.gz "${OUTPUT_DIR}/landing-zone/" 2>/dev/null; then
        (cd "${OUTPUT_DIR}/landing-zone" && tar xzf deployment-logs-${TIMESTAMP}.tar.gz && rm deployment-logs-${TIMESTAMP}.tar.gz) || true
    fi
}

collect_lz_plugin_deployment_logs() {
    local lz_ip="$1"
    local log_dir="${OUTPUT_DIR}/landing-zone/plugin-deployment-logs"

    mkdir -p "$log_dir"
    info "Collecting plugin deployment logs from Landing Zone..."
    if ! ssh_lz "$lz_ip" '
        set -o pipefail
        if [ ! -d ~/sessions/1/logs ]; then
            tar -czf - --files-from=/dev/null
            exit $?
        fi
        cd ~/sessions/1/logs || exit 1
        find . -maxdepth 1 -type f -name "[0-9]*-deploy-plugin-*" -print0 |
            tar -czf - --null --files-from=-
    ' | tar -xzf - -C "$log_dir"; then
        warn "Could not collect plugin deployment logs"
    fi
}

# Installation history and its consumer view, for debugging history verification.
collect_lz_installation_history() {
    local lz_ip="$1"

    mkdir -p "${OUTPUT_DIR}/landing-zone/installation-history"
    info "Collecting installation history from Landing Zone..."

    scp_lz cloud-user@"$lz_ip":/home/cloud-user/sessions/1/history/enclave.jsonl \
        "${OUTPUT_DIR}/landing-zone/installation-history/" 2>/dev/null \
        || warn "No installation history found"
    ssh_lz "$lz_ip" 'cd ~/enclave && PATH="$HOME/.local/bin:$PATH" enclave version show --working-dir ~/sessions/1 --format json' \
        > "${OUTPUT_DIR}/landing-zone/installation-history/version-show.json" 2>/dev/null \
        || warn "enclave version show failed"
}

collect_lz_pipeline_logs() {
    local lz_ip="$1"

    mkdir -p "${OUTPUT_DIR}/landing-zone/pipeline-logs"
    info "Collecting pipeline logs from Landing Zone..."

    local remote_tar="/tmp/pipeline-logs-${TIMESTAMP}.tar.gz"

    if ! ssh_lz "$lz_ip" "
        cd ~ || exit 2
        shopt -s nullglob
        files=(
            sessions/1/logs/oc-mirror*.progress.*.log
            sessions/1/logs/helm-*.*.log
            sessions/1/config/oc-mirror-workspace/working-dir/logs/mirroring_errors_*.txt
        )
        if [ \${#files[@]} -eq 0 ]; then
            exit 2
        fi
        tar czf ${remote_tar} \${files[@]}
    "; then
        warn "No pipeline logs found or SSH failed"
        return
    fi

    if scp_lz cloud-user@"$lz_ip":"${remote_tar}" "${OUTPUT_DIR}/landing-zone/pipeline-logs/"; then
        (
            cd "${OUTPUT_DIR}/landing-zone/pipeline-logs" && \
            tar xzf "pipeline-logs-${TIMESTAMP}.tar.gz" && \
            rm "pipeline-logs-${TIMESTAMP}.tar.gz"
        ) || warn "Failed to extract logs"
    else
        warn "Failed to download pipeline logs"
    fi

    ssh_lz "$lz_ip" "rm -f ${remote_tar}" >/dev/null 2>&1 || true
}

collect_lz_config_files() {
    local lz_ip="$1"

    info "Collecting configuration files from Landing Zone..."

    # NOTE: vars.yaml is NOT collected here due to credential exposure risk
    # It contains pull secrets and Quay admin password in plain text
    # For debugging, check cluster logs or use must-gather script which sanitizes it

    # OpenShift install log
    scp_lz cloud-user@"$lz_ip":/home/cloud-user/sessions/1/ocp-cluster/.openshift_install.log "${OUTPUT_DIR}/landing-zone/" 2>/dev/null || warn "Could not collect .openshift_install.log"

    # agent-based installer log
    scp_lz cloud-user@"$lz_ip":/home/cloud-user/.openshift_install.log "${OUTPUT_DIR}/landing-zone/openshift_install_agent.log" 2>/dev/null || true
}

# Redact sensitive data before collecting, at all nesting levels:
#   - any key matching /password|secret|key|cert|token|credential|auth/i
#   - credentials embedded in URL userinfo (scheme://user:pass@host), which
#     catches connection strings whose key does not match, e.g. osacDatabaseUrl
# String values that are valid JSON are parsed and redacted recursively
# (e.g. odfExternalConfig). Shared by enclave-config and rendered Helm-values
# collection.
REDACT_PY='
import yaml, sys, re, json
PATTERN = re.compile(r"password|secret|key|cert|token|credential|auth", re.IGNORECASE)
URL_CRED = re.compile(r"://[^/@\s]+@")
def redact(obj):
    if isinstance(obj, dict):
        return {k: "REDACTED" if PATTERN.search(k) else redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(i) for i in obj]
    if isinstance(obj, str):
        try:
            return json.dumps(redact(json.loads(obj)))
        except (json.JSONDecodeError, ValueError):
            pass
        return URL_CRED.sub("://REDACTED@", obj)
    return obj
data = yaml.safe_load(open(sys.argv[1]))
print(yaml.dump(redact(data), default_flow_style=False))
'

collect_lz_enclave_config() {
    local lz_ip="$1"
    local config_dir="${OUTPUT_DIR}/landing-zone/config"
    local remote_config_dir="/home/cloud-user/enclave/config"

    mkdir -p "$config_dir"
    info "Collecting enclave configuration files from Landing Zone..."

    # Discover every real YAML config on the LZ, recursing into config/plugins/
    # so any enabled plugin's config (osac, lvms, odf, ...) is picked up without
    # enumerating them here. Example templates ship with the repo and hold no
    # deployment state, so they are skipped.
    local remote_files
    if ! remote_files=$(ssh_lz "$lz_ip" \
        "find ${remote_config_dir} -type f \( -name '*.yaml' -o -name '*.yml' \) ! -name '*.example.*' 2>/dev/null"); then
        warn "Could not list enclave config files on Landing Zone"
        return
    fi

    if [ -z "$remote_files" ]; then
        info "No enclave config files found on Landing Zone"
        return
    fi

    local remote_path remote_path_q cfg out
    while IFS= read -r remote_path; do
        [ -n "$remote_path" ] || continue
        # Path relative to config/ so config/plugins/osac.yaml keeps its subdir.
        cfg="${remote_path#"$remote_config_dir"/}"
        # Shell-quote the discovered path so a filename with metacharacters
        # cannot inject commands into the remote shell.
        remote_path_q=$(printf '%q' "$remote_path")
        out=$(ssh_lz "$lz_ip" "python3 -c '${REDACT_PY}' ${remote_path_q}" 2>/dev/null) \
            && [ -n "$out" ] \
            && mkdir -p "$(dirname "${config_dir}/${cfg}")" \
            && echo "$out" > "${config_dir}/${cfg}" \
            || warn "Could not collect ${cfg}"
    done <<< "$remote_files"
}

collect_lz_helm_values() {
    local lz_ip="$1"
    local values_dir="${OUTPUT_DIR}/landing-zone/helm-values"
    # Rendered plugin values are written to workingDir as helm-values-<plugin>-<release>.yaml
    # (e.g. helm-values-osac-osac.yaml). In CI workingDir is sessions/1.
    local remote_working_dir="/home/cloud-user/sessions/1"

    info "Collecting rendered Helm values from Landing Zone..."

    # Discover every rendered plugin values file so any enabled plugin (osac,
    # lvms, odf, ...) is captured without enumerating releases here.
    local remote_files
    if ! remote_files=$(ssh_lz "$lz_ip" \
        "find ${remote_working_dir} -maxdepth 1 -type f -name 'helm-values-*.yaml' 2>/dev/null"); then
        warn "Could not list rendered Helm values on Landing Zone"
        return
    fi

    if [ -z "$remote_files" ]; then
        info "No rendered Helm values found on Landing Zone"
        return
    fi

    mkdir -p "$values_dir"
    local remote_path remote_path_q name out
    while IFS= read -r remote_path; do
        [ -n "$remote_path" ] || continue
        name=$(basename "$remote_path")
        # Shell-quote the discovered path so a filename with metacharacters
        # cannot inject commands into the remote shell.
        remote_path_q=$(printf '%q' "$remote_path")
        out=$(ssh_lz "$lz_ip" "python3 -c '${REDACT_PY}' ${remote_path_q}" 2>/dev/null) \
            && [ -n "$out" ] \
            && echo "$out" > "${values_dir}/${name}" \
            || warn "Could not collect ${name}"
    done <<< "$remote_files"
}

collect_lz_services() {
    local lz_ip="$1"

    info "Collecting service status from Landing Zone..."
    ssh_lz "$lz_ip" "
        echo '=== Failed Services ==='
        systemctl list-units --type=service --state=failed
        echo ''
        echo '=== httpd Status ==='
        systemctl status httpd --no-pager 2>&1 || echo 'httpd not running'
        echo ''
        echo '=== dnsmasq Status ==='
        systemctl status dnsmasq --no-pager 2>&1 || echo 'dnsmasq not running'
        echo ''
        echo '=== Podman Containers ==='
        podman ps -a
        echo ''
        echo '=== Podman Images ==='
        podman images | head -20
    " > "${OUTPUT_DIR}/landing-zone/services.txt" 2>&1 || warn "Could not collect LZ services"
}

collect_lz_registry() {
    local lz_ip="$1"

    info "Collecting registry information from Landing Zone..."
    ssh_lz "$lz_ip" "
        echo '=== Quay Registry Container ==='
        podman ps -a | grep -i quay || echo 'No Quay containers found'
        echo ''
        echo '=== Registry Logs (last 100 lines) ==='
        podman logs quay-registry 2>&1 | tail -100 || echo 'Registry not running'
        echo ''
        echo '=== Registry Storage ==='
        du -sh /var/lib/containers/storage 2>&1 || true
    " > "${OUTPUT_DIR}/landing-zone/registry.txt" 2>&1 || warn "Could not collect registry info"
}

collect_lz_cloud_init() {
    local lz_ip="$1"

    info "Collecting cloud-init logs from Landing Zone..."
    ssh_lz "$lz_ip" "
        echo '=== cloud-init Status ==='
        cloud-init status --long 2>&1 || echo 'cloud-init not available'
        echo ''
        echo '=== cloud-init Journal Logs ==='
        sudo journalctl -u cloud-init -u cloud-init-local -u cloud-config -u cloud-final --no-pager 2>&1 || echo 'No cloud-init logs'
        echo ''
        echo '=== cloud-init Result ==='
        cat /run/cloud-init/result.json 2>&1 || echo 'No result file'
    " > "${OUTPUT_DIR}/landing-zone/cloud-init.txt" 2>&1 || warn "Could not collect LZ cloud-init logs"
}

collect_lz_rhsm() {
    local lz_ip="$1"

    info "Collecting Landing Zone subscription/repository state..."
    # Basic diagnostics only: registration status (RHEL only — CentOS Stream
    # Landing Zones have no RHSM registration) and enabled repo IDs.
    # rhsm.log and subscription-manager identity are deliberately NOT
    # collected — they can contain account-sensitive data (org, activation
    # keys, certificate material).
    ssh_lz "$lz_ip" "
        echo '=== subscription-manager status ==='
        if grep -qx 'ID=\"rhel\"' /etc/os-release; then
            sudo subscription-manager status 2>&1 || true
        else
            echo 'Not a RHEL Landing Zone — no RHSM registration expected'
        fi
        echo ''
        echo '=== Enabled repositories ==='
        sudo dnf repolist --enabled 2>&1 || true
    " > "${OUTPUT_DIR}/landing-zone/rhsm.txt" 2>&1 || warn "Could not collect LZ RHSM state"
}

#####################################
# CLUSTER COLLECTION FUNCTIONS
#####################################

check_kubeconfig_exists() {
    local lz_ip="$1"

    ssh_lz "$lz_ip" "test -f /home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig" 2>/dev/null
}

collect_cluster_kubeconfig() {
    local lz_ip="$1"

    mkdir -p "${OUTPUT_DIR}/cluster"
    info "Collecting kubeconfig..."
    scp_lz cloud-user@"$lz_ip":/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig "${OUTPUT_DIR}/cluster/" 2>/dev/null || warn "Could not collect kubeconfig"
}

collect_cluster_status() {
    local lz_ip="$1"

    info "Collecting cluster status..."
    ssh_lz "$lz_ip" "
        export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
        export PATH=/home/cloud-user/sessions/1/bin:\$PATH
        oc() { command oc --request-timeout=30s \"\$@\"; }

        echo '=== Cluster Version ==='
        oc get clusterversion -o yaml
        echo ''
        echo '=== Nodes ==='
        oc get nodes -o wide
        echo ''
        echo '=== Node Conditions ==='
        oc get nodes -o json | jq -r '.items[] | \"\\(.metadata.name): \\(.status.conditions[] | select(.status==\\\"True\\\") | .type)\"'
        echo ''
        echo '=== Cluster Operators ==='
        oc get co
        echo ''
        echo '=== Degraded Operators ==='
        oc get co -o json | jq -r '.items[] | select(.status.conditions[] | select(.type==\"Degraded\" and .status==\"True\")) | .metadata.name'
        echo ''
        echo '=== Machine Config Pools ==='
        oc get mcp
    " > "${OUTPUT_DIR}/cluster/cluster-status.txt" 2>&1 || warn "Could not collect cluster status"
}

collect_cluster_events() {
    local lz_ip="$1"

    info "Collecting cluster events..."
    ssh_lz "$lz_ip" "
        export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
        export PATH=/home/cloud-user/sessions/1/bin:\$PATH
        oc() { command oc --request-timeout=30s \"\$@\"; }

        echo '=== Recent Events (last 100) ==='
        oc get events --all-namespaces --sort-by='.lastTimestamp' | tail -100
        echo ''
        echo '=== Warning Events ==='
        oc get events --all-namespaces --field-selector type=Warning --sort-by='.lastTimestamp' | tail -50
    " > "${OUTPUT_DIR}/cluster/events.txt" 2>&1 || warn "Could not collect cluster events"
}

collect_cluster_pods() {
    local lz_ip="$1"

    info "Collecting pod information..."
    ssh_lz "$lz_ip" "
        export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
        export PATH=/home/cloud-user/sessions/1/bin:\$PATH
        oc() { command oc --request-timeout=30s \"\$@\"; }

        echo '=== All Pods ==='
        oc get pods --all-namespaces -o wide
        echo ''
        echo '=== Pods Not Running/Succeeded ==='
        oc get pods --all-namespaces --field-selector status.phase!=Running,status.phase!=Succeeded
        echo ''
        echo '=== Pending Pods ==='
        oc get pods --all-namespaces --field-selector status.phase=Pending
        echo ''
        echo '=== Failed Pods ==='
        oc get pods --all-namespaces --field-selector status.phase=Failed
    " > "${OUTPUT_DIR}/cluster/pods.txt" 2>&1 || warn "Could not collect pod info"
}

collect_cluster_problem_pod_logs() {
    local lz_ip="$1"

    info "Collecting logs from problem pods..."
    LZ_CMD_TIMEOUT=600 ssh_lz "$lz_ip" "
        export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
        export PATH=/home/cloud-user/sessions/1/bin:\$PATH
        oc() { command oc --request-timeout=30s \"\$@\"; }
        mkdir -p /tmp/problem-pods-${TIMESTAMP}

        # Get pods that are not Running/Succeeded
        oc get pods --all-namespaces --field-selector status.phase!=Running,status.phase!=Succeeded -o json | \
        jq -r '.items[] | \"\\(.metadata.namespace)/\\(.metadata.name)\"' | \
        head -20 | \
        while read pod; do
            ns=\${pod%/*}
            name=\${pod#*/}
            echo \"Collecting logs for \$ns/\$name\"
            oc logs -n \$ns \$name --all-containers --prefix --tail=500 > /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}.log 2>&1 || true
            oc describe pod -n \$ns \$name > /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}_describe.txt 2>&1 || true
        done

        # Get CrashLoopBackOff/restarting pods (Running phase but containers failing)
        oc get pods --all-namespaces -o json | \
        jq -r '.items[] | select(.status.phase == \"Running\") | select((.status.containerStatuses // [])[] | (.state.waiting != null) or (.restartCount >= 3)) | \"\\(.metadata.namespace)/\\(.metadata.name)\"' | \
        sort -u | head -20 | \
        while read pod; do
            ns=\${pod%/*}
            name=\${pod#*/}
            # Skip if already collected above
            [ -f /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}.log ] && continue
            echo \"Collecting logs for CrashLoopBackOff pod \$ns/\$name\"
            oc logs -n \$ns \$name --all-containers --prefix --tail=500 > /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}.log 2>&1 || true
            oc logs -n \$ns \$name --all-containers --prefix --tail=500 --previous > /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}_previous.log 2>&1 || true
            oc describe pod -n \$ns \$name > /tmp/problem-pods-${TIMESTAMP}/\${ns}_\${name}_describe.txt 2>&1 || true
        done

        # Tar it up
        cd /tmp && tar czf problem-pods-${TIMESTAMP}.tar.gz problem-pods-${TIMESTAMP}/ 2>/dev/null
    " 2>&1 || warn "Could not collect problem pod logs"

    # Copy and extract
    if scp_lz cloud-user@"$lz_ip":/tmp/problem-pods-${TIMESTAMP}.tar.gz "${OUTPUT_DIR}/cluster/" 2>/dev/null; then
        (cd "${OUTPUT_DIR}/cluster" && tar xzf problem-pods-${TIMESTAMP}.tar.gz && rm problem-pods-${TIMESTAMP}.tar.gz) || true
    fi
}

collect_cluster_quay_diagnostics() {
    local lz_ip="$1"

    # The generic problem-pod capture only grabs non-Running pods at tail=500,
    # so it misses Quay's Postgres/Redis (Running), the QuayRegistry CR status,
    # the config-bundle secret rotation, and the /health/instance body that
    # names the failing subsystem (database vs storage vs redis). This captures
    # the full quay-enterprise picture in one shot. Runs for both lvms and odf.
    # The oc() wrapper adds --request-timeout=30s so a stalled apiserver fails
    # fast instead of consuming the whole SSH budget.
    local kube_env="export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig; export PATH=/home/cloud-user/sessions/1/bin:\$PATH; oc() { command oc --request-timeout=30s \"\$@\"; }"

    # Only a confirmed NotFound means "nothing to collect" -- skip cleanly then.
    # SSH/API/auth/RBAC failures must NOT masquerade as an absent namespace (that
    # would drop Quay diagnostics exactly when they are most needed), so warn and
    # attempt collection anyway; the per-command `|| true` below captures the errors.
    local ns_check
    if ns_check=$(ssh_lz "$lz_ip" "$kube_env; oc get namespace quay-enterprise" 2>&1); then
        : # namespace exists, proceed with collection
    elif printf '%s' "$ns_check" | grep -q 'NotFound'; then
        info "quay-enterprise namespace not present; skipping Quay diagnostics"
        return
    else
        warn "Quay namespace check failed (not a clean NotFound), collecting anyway"
    fi

    info "Collecting Quay diagnostics..."
    LZ_CMD_TIMEOUT=600 ssh_lz "$lz_ip" "
        $kube_env
        ns=quay-enterprise
        out=/tmp/quay-diagnostics-${TIMESTAMP}
        mkdir -p \$out

        # QuayRegistry CR - .status.conditions is the operator's own view of why
        # the registry is not healthy. Spec holds only secret references, not values.
        oc get quayregistry -n \$ns -o yaml > \$out/quayregistry.yaml 2>&1 || true

        {
            echo '=== Pods ==='
            oc get pods -n \$ns -o wide
            echo ''
            echo '=== Deployments ==='
            oc get deployments -n \$ns -o wide
            echo ''
            echo '=== HPA (replica count / scaling) ==='
            oc get hpa -n \$ns -o wide
            echo ''
            echo '=== Events (by time) ==='
            oc get events -n \$ns --sort-by=.lastTimestamp
            echo ''
            echo '=== PVCs (registry/db backend binding) ==='
            oc get pvc -n \$ns
            echo ''
            # Names/types only - never dump secret VALUES. The config-bundle
            # rotation churn (registry-quay-config-secret-*) is visible here.
            echo '=== Secrets (names only) ==='
            oc get secrets -n \$ns
        } > \$out/overview.txt 2>&1 || true

        # Per-pod: describe + current and previous logs, all containers. Larger
        # tail than the generic capture - Quay /health failures and DB errors
        # scroll fast and got truncated to startup noise last time.
        for pod in \$(oc get pods -n \$ns --no-headers -o custom-columns=:.metadata.name 2>/dev/null); do
            oc describe pod -n \$ns \$pod > \$out/\${pod}_describe.txt 2>&1 || true
            oc logs -n \$ns \$pod --all-containers --prefix --tail=2000 > \$out/\${pod}.log 2>&1 || true
            oc logs -n \$ns \$pod --all-containers --prefix --tail=2000 --previous > \$out/\${pod}_previous.log 2>&1 || true
        done

        # /health/instance body names the failing subsystem. Best-effort: works
        # only while a quay-app pod is briefly up between crashloop restarts.
        {
            echo '=== /health/instance ==='
            oc exec -n \$ns deploy/registry-quay-app -c quay-app -- \
                curl -sS -m 10 http://localhost:8080/health/instance 2>&1 \
                || echo '(quay-app not execable - likely crashlooping)'
        } > \$out/health-instance.txt 2>&1 || true

        cd /tmp && tar czf quay-diagnostics-${TIMESTAMP}.tar.gz quay-diagnostics-${TIMESTAMP}/ 2>/dev/null
    " 2>&1 || warn "Could not collect Quay diagnostics"

    if scp_lz cloud-user@"$lz_ip":/tmp/quay-diagnostics-${TIMESTAMP}.tar.gz "${OUTPUT_DIR}/cluster/" 2>/dev/null; then
        # Only remove the remote copies once the transfer succeeded. Cleanup
        # normally destroys the LZ, but skip-cleanup (or a failed cleanup) leaves
        # it running, where repeated full collections would otherwise accumulate
        # the timestamped dir and archive under /tmp.
        ssh_lz "$lz_ip" \
            "rm -rf /tmp/quay-diagnostics-${TIMESTAMP} /tmp/quay-diagnostics-${TIMESTAMP}.tar.gz" 2>/dev/null || true
        (cd "${OUTPUT_DIR}/cluster" && tar xzf quay-diagnostics-${TIMESTAMP}.tar.gz && rm quay-diagnostics-${TIMESTAMP}.tar.gz) \
            || warn "Could not extract Quay diagnostics archive"
    else
        warn "Could not transfer Quay diagnostics archive from LZ"
    fi
}

collect_cluster_updateservice_diagnostics() {
    local lz_ip="$1"

    info "Collecting UpdateService registry trust diagnostics..."
    # Let the remote timeout stop readers before the packaging SSH call starts.
    LZ_CMD_TIMEOUT=620 ssh_lz_script "$lz_ip" \
        "ARTIFACT_TIMESTAMP=${TIMESTAMP} timeout -k 5 600" <<'REMOTE' \
        || warn "Could not collect UpdateService diagnostics"
set -euo pipefail

export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
export PATH=/home/cloud-user/sessions/1/bin:$PATH
oc() { command oc --request-timeout=30s "$@"; }

out="/tmp/updateservice-diagnostics-${ARTIFACT_TIMESTAMP}"
trust_dir="${out}/trust"
mkdir -p "${trust_dir}"

updateservice_available=false
updateservice_raw="${out}/updateservice.raw.json"
if oc get updateservice service -n openshift-update-service -o json \
    > "${updateservice_raw}" 2> "${out}/updateservice-error.txt"; then
    jq '{metadata: {name: .metadata.name, namespace: .metadata.namespace},
         spec: {graphDataImage: .spec.graphDataImage, releases: .spec.releases,
                replicas: .spec.replicas}, status: .status}' \
        "${updateservice_raw}" > "${out}/updateservice.json"
    updateservice_available=true
else
    printf '%s\n' '{"error":"UpdateService object unavailable; see updateservice-error.txt"}' \
        > "${out}/updateservice.json"
fi
rm -f "${updateservice_raw}"

pods_raw="${out}/pods.raw.json"
if oc get pods -n openshift-update-service -o json \
    > "${pods_raw}" 2> "${out}/pods-error.txt"; then
    jq '[.items[] | {name: .metadata.name, phase: .status.phase,
          conditions: .status.conditions,
          containers: [(.status.containerStatuses // [])[] |
            {name, image, ready, restartCount, state}]}]' \
        "${pods_raw}" > "${out}/pods.json"

    # Capture graph-builder logs even when Kubernetes reports the pod as Running;
    # the generic problem-pod collector only selects non-running or restarting pods.
    while IFS= read -r pod_name; do
        [ -n "${pod_name}" ] || continue
        pod_dir="${out}/pods/${pod_name}"
        mkdir -p "${pod_dir}"
        oc describe pod -n openshift-update-service "${pod_name}" \
            > "${pod_dir}/describe.txt" 2>&1 || true
        oc logs -n openshift-update-service "${pod_name}" -c graph-builder \
            --tail=3000 > "${pod_dir}/graph-builder.log" 2>&1 || true
        oc logs -n openshift-update-service "${pod_name}" -c graph-builder \
            --previous --tail=3000 > "${pod_dir}/graph-builder_previous.log" 2>&1 || true

        # These are the exact system trust bundles named by graph-builder's
        # diagnostics. Preserve their bytes so malformed PEM content is visible.
        for ca_file in tls-ca-bundle.pem ca-bundle.trust.crt; do
            oc exec -n openshift-update-service "${pod_name}" -c graph-builder -- \
                cat "/etc/pki/ca-trust/extracted/${ca_file}" \
                > "${pod_dir}/${ca_file}" \
                2> "${pod_dir}/${ca_file}.error.txt" || true
        done
        oc exec -n openshift-update-service "${pod_name}" -c graph-builder -- \
            ls -l /etc/pki/ca-trust/extracted/tls-ca-bundle.pem \
                /etc/pki/ca-trust/extracted/ca-bundle.trust.crt \
            > "${pod_dir}/runtime-ca-files.txt" 2>&1 || true
    done < <(jq -r '.items[].metadata.name' "${pods_raw}")
else
    printf '%s\n' 'UpdateService pods unavailable; see pods-error.txt' \
        > "${out}/pods.json"
fi
rm -f "${pods_raw}"

oc get deployment service -n openshift-update-service -o json \
    2> "${out}/deployment-error.txt" \
    | jq '{replicas: .spec.replicas,
          images: [.spec.template.spec.containers[] | {name, image}],
          status: .status}' > "${out}/deployment.json" || true

oc get pdb -n openshift-update-service -o json 2> "${out}/pdb-error.txt" \
    | jq '[.items[] | {name: .metadata.name, spec: .spec, status: .status}]' \
    > "${out}/pdb.json" || true

oc get events -n openshift-update-service --sort-by=.lastTimestamp \
    > "${out}/events.txt" 2>&1 || true

image_config_raw="${out}/image-config.raw.json"
ca_configmap_name=""
if oc get image.config.openshift.io/cluster -o json \
    > "${image_config_raw}" 2> "${out}/image-config-error.txt"; then
    jq '{additionalTrustedCA: .spec.additionalTrustedCA,
         registrySources: .spec.registrySources}' \
        "${image_config_raw}" > "${out}/image-config.json"
    ca_configmap_name="$(jq -r '.spec.additionalTrustedCA.name // empty' "${image_config_raw}")"
else
    printf '%s\n' '{}' > "${out}/image-config.json"
fi
rm -f "${image_config_raw}"

printf 'Image config additionalTrustedCA ConfigMap: %s\n' \
    "${ca_configmap_name:-<unset>}" > "${trust_dir}/ca-map-summary.txt"

if [ -n "${ca_configmap_name}" ]; then
    ca_configmap_raw="${out}/ca-configmap.raw.json"
    if oc get configmap "${ca_configmap_name}" -n openshift-config -o json \
        > "${ca_configmap_raw}" 2> "${trust_dir}/ca-configmap-error.txt"; then
        jq -j '.data["updateservice-registry"] // empty' "${ca_configmap_raw}" \
            > "${trust_dir}/updateservice-registry.pem"
        route_ca_key="$(oc get route registry-quay -n quay-enterprise \
            -o jsonpath='{.spec.host}' 2>"${trust_dir}/quay-route-error.txt")" || route_ca_key=""
        if [ -n "${route_ca_key}" ] && jq -e --arg ca_key "${route_ca_key}" \
            '(.data // {}) | has($ca_key)' "${ca_configmap_raw}" >/dev/null; then
            printf 'In-cluster route CA key: %s\n' "${route_ca_key}" \
                >> "${trust_dir}/ca-map-summary.txt"
            jq -j --arg ca_key "${route_ca_key}" '.data[$ca_key] // empty' \
                "${ca_configmap_raw}" > "${trust_dir}/openshift-route-ca.pem"
        else
            printf 'Quay route CA key unavailable: %s\n' "${route_ca_key:-<unknown host>}" \
                >> "${trust_dir}/ca-map-summary.txt"
        fi
        printf 'Data keys: %s\n' \
            "$(jq -r '(.data // {}) | keys | join(", ")' "${ca_configmap_raw}")" \
            >> "${trust_dir}/ca-map-summary.txt"
    else
        printf '%s\n' 'Could not read additionalTrustedCA ConfigMap' \
            >> "${trust_dir}/ca-map-summary.txt"
    fi
    rm -f "${ca_configmap_raw}"
fi

# The CI-generated global config sets workingDir to /home/cloud-user/sessions/1;
# quayCAPath defaults to data/quay-rootCA/rootCA.pem under that directory.
source_ca="/home/cloud-user/sessions/1/data/quay-rootCA/rootCA.pem"
if [ -r "${source_ca}" ]; then
    if grep -Eq -- '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' "${source_ca}"; then
        printf '%s\n' 'Source CA omitted: private-key marker detected.' \
            > "${trust_dir}/source-ca-status.txt"
    else
        cp "${source_ca}" "${trust_dir}/quay-rootCA.pem"
        printf 'Captured source CA: %s\n' "${source_ca}" \
            > "${trust_dir}/source-ca-status.txt"
    fi
else
    printf 'Source CA not found: %s\n' "${source_ca}" \
        > "${trust_dir}/source-ca-status.txt"
fi

updateservice_ref="$(jq -r '.spec.releases // .spec.graphDataImage // empty' \
    "${out}/updateservice.json" 2>/dev/null || true)"
registry_endpoint="${updateservice_ref%%/*}"
if [ "${updateservice_available}" = false ]; then
    printf '%s\n' 'Registry endpoint check skipped: UpdateService object unavailable.' \
        > "${trust_dir}/registry-endpoint.txt"
elif [ -n "${registry_endpoint}" ] && [ "${registry_endpoint}" != "${updateservice_ref}" ]; then
    registry_host="${registry_endpoint%:*}"
    registry_port="${registry_endpoint##*:}"
    if [ "${registry_host}" = "${registry_port}" ]; then
        registry_host="${registry_endpoint}"
        registry_port=443
    fi
    printf 'Registry endpoint: %s\n' "${registry_endpoint}" \
        > "${trust_dir}/registry-endpoint.txt"
    timeout 30 openssl s_client -connect "${registry_host}:${registry_port}" \
        -servername "${registry_host}" -showcerts </dev/null \
        > "${trust_dir}/mirror-registry-s_client.txt" 2>&1 || true
    sed -n '/-----BEGIN CERTIFICATE-----/,/-----END CERTIFICATE-----/p' \
        "${trust_dir}/mirror-registry-s_client.txt" \
        > "${trust_dir}/mirror-registry-chain.pem"
    if [ -s "${trust_dir}/updateservice-registry.pem" ]; then
        timeout 30 openssl s_client -connect "${registry_host}:${registry_port}" \
            -servername "${registry_host}" -showcerts -verify 5 \
            -verify_return_error -verify_hostname "${registry_host}" \
            -CAfile "${trust_dir}/updateservice-registry.pem" </dev/null \
            > "${trust_dir}/certificate-verification.txt" 2>&1 || true
    else
        printf '%s\n' 'Configured updateservice-registry bundle is missing or empty.' \
            > "${trust_dir}/certificate-verification.txt"
    fi
else
    printf '%s\n' 'No registry endpoint found in UpdateService spec.' \
        > "${trust_dir}/registry-endpoint.txt"
fi

REMOTE

    if ! ssh_lz_script "$lz_ip" "ARTIFACT_TIMESTAMP=${TIMESTAMP}" <<'REMOTE'
set -euo pipefail

out="/tmp/updateservice-diagnostics-${ARTIFACT_TIMESTAMP}"
trust_dir="${out}/trust"
validation_report="${trust_dir}/certificate-validation.txt"
[ -d "${trust_dir}" ] || exit 1

# Never upload a key if a CA path, ConfigMap value, or pod bundle is unexpectedly
# malformed. Certificate and trust bundles are the only PEM/CRT data collected.
while IFS= read -r -d '' ca_file; do
    if grep -Eq -- '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' "${ca_file}"; then
        printf 'Omitted: private-key marker detected in %s\n' "$(basename "${ca_file}")" \
            > "${ca_file}"
    fi
done < <(find "${out}" -type f \( -name '*.pem' -o -name '*.crt' \) -print0)

validate_pem() {
    local pem_file="$1" label="$2" block_dir block_count cert_file
    printf '\n=== %s ===\n' "${label}" >> "${validation_report}"
    if [ ! -s "${pem_file}" ]; then
        printf '%s\n' 'No PEM content captured.' >> "${validation_report}"
        return
    fi
    if grep -q '^Omitted: private-key marker detected in ' "${pem_file}"; then
        printf '%s\n' 'Full bundle parse: skipped (private-key marker detected).' \
            >> "${validation_report}"
        return
    fi
    if ! grep -Eq -- '-----BEGIN (TRUSTED )?CERTIFICATE-----' "${pem_file}"; then
        printf '%s\n' 'Full bundle parse: skipped (no certificates found).' \
            >> "${validation_report}"
        return
    fi
    printf 'Full bundle parse: ' >> "${validation_report}"
    if openssl crl2pkcs7 -nocrl -certfile "${pem_file}" -out /dev/null \
        >> "${validation_report}" 2>&1; then
        printf '%s\n' 'OK' >> "${validation_report}"
    else
        printf '%s\n' 'FAILED (see OpenSSL output above)' >> "${validation_report}"
    fi
    block_dir="${trust_dir}/certificate-blocks/${label}"
    mkdir -p "${block_dir}"
    awk -v prefix="${block_dir}/cert" '
        /-----BEGIN CERTIFICATE-----/ {
            count++
            file=sprintf("%s-%03d.pem", prefix, count)
            inside=1
        }
        inside { print > file }
        /-----END CERTIFICATE-----/ && inside { close(file); inside=0 }
    ' "${pem_file}"
    block_count="$(find "${block_dir}" -type f -name 'cert-*.pem' | wc -l)"
    printf 'Certificate blocks: %s\n' "${block_count}" >> "${validation_report}"
    for cert_file in "${block_dir}"/cert-*.pem; do
        [ -f "${cert_file}" ] || continue
        printf '\n--- %s ---\n' "$(basename "${cert_file}")" \
            >> "${validation_report}"
        openssl x509 -in "${cert_file}" -noout -subject -issuer -dates \
            -fingerprint -sha256 >> "${validation_report}" 2>&1 \
            || printf '%s\n' 'OpenSSL certificate parse failed.' >> "${validation_report}"
    done
}

while IFS= read -r -d '' pem_file; do
    pem_label="${pem_file#${trust_dir}/}"
    pem_label="${pem_label//\//_}"
    pem_label="${pem_label//./_}"
    validate_pem "${pem_file}" "${pem_label}"
done < <(find "${trust_dir}" -type f \( -name '*.pem' -o -name '*.crt' \) \
    ! -path "${trust_dir}/certificate-blocks/*" -print0)

cd /tmp
# Collection may have stopped before it redacted and removed an API response.
tar --exclude='*.raw.json' -czf "updateservice-diagnostics-${ARTIFACT_TIMESTAMP}.tar.gz" \
    "updateservice-diagnostics-${ARTIFACT_TIMESTAMP}"
REMOTE
    then
        warn "Could not package UpdateService diagnostics on LZ"
        return 0
    fi

    if scp_lz cloud-user@"$lz_ip":/tmp/updateservice-diagnostics-${TIMESTAMP}.tar.gz \
        "${OUTPUT_DIR}/cluster/" 2>/dev/null; then
        if (cd "${OUTPUT_DIR}/cluster" \
            && tar xzf "updateservice-diagnostics-${TIMESTAMP}.tar.gz"); then
            ssh_lz "$lz_ip" \
                "rm -rf /tmp/updateservice-diagnostics-${TIMESTAMP} /tmp/updateservice-diagnostics-${TIMESTAMP}.tar.gz" \
                >/dev/null 2>&1 || true
            rm -f "${OUTPUT_DIR}/cluster/updateservice-diagnostics-${TIMESTAMP}.tar.gz"
        else
            warn "Could not extract UpdateService diagnostics archive"
        fi
    else
        warn "Could not transfer UpdateService diagnostics archive from LZ"
    fi
}

# Collect namespace-scoped state for enabled plugins and for the selected
# storage plugin, so failures such as unbound ODF PVCs are diagnosable.
collect_cluster_plugin_diagnostics() {
    local lz_ip="$1"

    # Map plugins to their namespaces (deduplicated)
    local namespaces=()
    # STORAGE_PLUGIN selects ODF independently of ENABLED_PLUGINS.
    if [ "${STORAGE_PLUGIN:-}" = "odf" ]; then
        namespaces+=("openshift-storage")
    fi
    if [ -n "${ENABLED_PLUGINS:-}" ]; then
        local plugins=()
        IFS=',' read -ra plugins <<< "$ENABLED_PLUGINS"
        for plugin in "${plugins[@]}"; do
            plugin="${plugin// /}"
            case "$plugin" in
                osac) namespaces+=("osac" "osac-kafka") ;;
                aap) namespaces+=("osac") ;;
                rhbk) namespaces+=("keycloak") ;;
                trust-manager) namespaces+=("cert-manager") ;;
                cnv) namespaces+=("openshift-cnv") ;;
                odf) namespaces+=("openshift-storage") ;;
            esac
        done
    fi

    # Deduplicate
    if [ ${#namespaces[@]} -eq 0 ]; then
        return
    fi
    info "Collecting plugin namespace diagnostics..."
    mkdir -p "${OUTPUT_DIR}/cluster/plugin-diagnostics"
    local unique_ns
    unique_ns=$(printf '%s\n' "${namespaces[@]}" | sort -u)

    for ns in $unique_ns; do
        info "Collecting diagnostics for namespace: $ns"
        LZ_CMD_TIMEOUT=600 ssh_lz "$lz_ip" "
            export KUBECONFIG=/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig
            export PATH=/home/cloud-user/sessions/1/bin:\$PATH
            oc() { command oc --request-timeout=30s \"\$@\"; }

            # Node names are redacted from free-form output (events, logs) so
            # internal hostnames do not land in uploaded CI artifacts.
            nodes=\$(oc get nodes -o jsonpath='{range .items[*]}{.metadata.name}{\"\\n\"}{end}' 2>/dev/null | paste -sd'|' -)
            redact_nodes() {
                if [ -n \"\$nodes\" ]; then
                    sed -E \"s/(\$nodes)/<node>/g\"
                else
                    cat
                fi
            }

            # Avoid -o wide / describe here: node hostnames must not land in
            # uploaded CI artifacts. Conditions carry the useful ODF state.
            echo '=== Deployments ==='
            oc get deployments -n $ns 2>&1
            echo ''
            echo '=== Pods ==='
            oc get pods -n $ns 2>&1
            echo ''
            echo '=== Events ==='
            oc get events -n $ns --sort-by='.lastTimestamp' 2>&1 | redact_nodes
            echo ''
            echo '=== StorageClusters ==='
            oc get storageclusters -n $ns 2>&1
            echo ''
            echo '=== StorageCluster Conditions ==='
            oc get storageclusters -n $ns -o jsonpath='{range .items[*]}{\"Name: \"}{.metadata.name}{\"\\n\"}{range .status.conditions[*]}{\"  \"}{.type}{\"=\"}{.status}{\" \"}{.reason}{\": \"}{.message}{\"\\n\"}{end}{end}' 2>&1
            echo ''
            echo '=== Secret Names (no data) ==='
            oc get secrets -n $ns 2>&1

            if [ \"$ns\" = openshift-storage ]; then
                echo ''
                echo '=== CephClusters ==='
                oc get cephclusters -n $ns 2>&1
                echo ''
                echo '=== CephCluster State/Message/Conditions ==='
                oc get cephclusters -n $ns -o jsonpath='{range .items[*]}{\"Name: \"}{.metadata.name}{\"\\n\"}{\"  State: \"}{.status.state}{\"\\n\"}{\"  Phase: \"}{.status.phase}{\"\\n\"}{\"  Message: \"}{.status.message}{\"\\n\"}{range .status.conditions[*]}{\"  \"}{.type}{\"=\"}{.status}{\" \"}{.reason}{\": \"}{.message}{\"\\n\"}{end}{end}' 2>&1
                echo ''
                echo '=== Ceph CSI CRs ==='
                oc get cephconnections.csi.ceph.io -n $ns 2>&1
                oc get clientprofiles.csi.ceph.io -n $ns 2>&1
                echo ''
                echo '=== ClientProfile Phase/Message ==='
                oc get clientprofiles.csi.ceph.io -n $ns -o jsonpath='{range .items[*]}{\"Name: \"}{.metadata.name}{\"\\n\"}{\"  Phase: \"}{.status.phase}{\"\\n\"}{\"  Message: \"}{.status.message}{\"\\n\"}{end}' 2>&1
                echo ''
                echo '=== NooBaa CRs ==='
                oc get noobaas.noobaa.io -n $ns 2>&1
                echo ''
                echo '=== NooBaa Phase/Conditions ==='
                oc get noobaas.noobaa.io -n $ns -o jsonpath='{range .items[*]}{\"Name: \"}{.metadata.name}{\"\\n\"}{\"  Phase: \"}{.status.phase}{\"\\n\"}{range .status.conditions[*]}{\"  \"}{.type}{\"=\"}{.status}{\" \"}{.reason}{\": \"}{.message}{\"\\n\"}{end}{end}' 2>&1
                echo ''
                echo '=== BackingStores ==='
                oc get backingstores.noobaa.io -n $ns 2>&1
                echo ''
                echo '=== PVCs ==='
                oc get pvc -n $ns 2>&1
                echo ''
                echo '=== noobaa-operator logs (tail 100) ==='
                oc logs -n $ns deploy/noobaa-operator --tail=100 2>&1 | redact_nodes
                echo ''
                echo '=== ConfigMaps ==='
                oc get configmaps -n $ns 2>&1
                echo ''
                echo '=== ceph-csi-config keys ==='
                oc get configmap ceph-csi-config -n $ns -o json 2>&1 | jq -r '.data | keys[]' 2>&1
                echo ''
                echo '=== ceph-csi-config key sizes ==='
                oc get configmap ceph-csi-config -n $ns -o json 2>&1 | jq -r '.data | to_entries[] | .key + \": \" + (.value | length | tostring) + \" bytes\"' 2>&1
                echo ''
                echo '=== ctrlplugin configmap volumes/mounts ==='
                oc get deploy openshift-storage.rbd.csi.ceph.com-ctrlplugin -n $ns -o json 2>&1 | jq -r '.spec.template.spec.volumes[] | select(.configMap) | .name + \" -> configmap/\" + .configMap.name' 2>&1
                oc get deploy openshift-storage.rbd.csi.ceph.com-ctrlplugin -n $ns -o json 2>&1 | jq -r '.spec.template.spec.containers[] | .name + \": \" + ([.volumeMounts[]? | select(.name==\"ceph-csi-config\") | .mountPath] | join(\",\"))' 2>&1
                echo ''
                echo '=== rook-ceph-operator logs (tail 200) ==='
                oc logs -n $ns deploy/rook-ceph-operator --tail=200 2>&1 | redact_nodes
                echo ''
                echo '=== ceph-csi-controller-manager logs (tail 200) ==='
                oc logs -n $ns deploy/ceph-csi-controller-manager --tail=200 2>&1 | redact_nodes
                echo ''
                echo '=== csi-rbdplugin logs (tail 100) ==='
                oc logs -n $ns deploy/openshift-storage.rbd.csi.ceph.com-ctrlplugin -c csi-rbdplugin --tail=100 2>&1 | redact_nodes
                echo ''
                echo '=== ocs-operator logs (tail 100) ==='
                oc logs -n $ns deploy/ocs-operator --tail=100 2>&1 | redact_nodes
            fi
        " > "${OUTPUT_DIR}/cluster/plugin-diagnostics/${ns}.txt" 2>&1 || warn "Could not collect diagnostics for namespace $ns"
    done
}

#####################################
# MANAGED SNO COLLECTION FUNCTIONS
#####################################
# Diagnostics for the SNO managed cluster on the additional SNO VM, under
# managed_sno/. State is collected on every run so green and red runs can be
# compared; logs and deeper detail only on failure. The SNO admin kubeconfig is
# used on the LZ only and never copied into the bundle.

managed_sno_enabled() {
    [ "${ENCLAVE_SNO_VM_ENABLED:-false}" = "true" ] && [ -n "${ENCLAVE_SNO_VM_CLUSTER_NAME:-}" ]
}

# fetch_managed_sno_dir <lz_ip> <remote_dir_name> <local_subdir>
# The remote collection archives its output last, so if it timed out, archive whatever
# it collected first (a separate, bounded call). The remote copy is removed only after
# a successful download and extraction, so a failed fetch leaves it for recovery.
fetch_managed_sno_dir() {
    local lz_ip="$1" name="$2" dest="${OUTPUT_DIR}/managed_sno/$3"
    mkdir -p "$dest"
    LZ_CMD_TIMEOUT=120 ssh_lz "$lz_ip" \
        "test -f /tmp/${name}.tar.gz || { test -d /tmp/${name} && tar czf /tmp/${name}.tar.gz.part -C /tmp ${name} && mv -f /tmp/${name}.tar.gz.part /tmp/${name}.tar.gz; }" \
        >/dev/null 2>&1 || true
    if ! scp_lz cloud-user@"$lz_ip":"/tmp/${name}.tar.gz" "$dest/" 2>/dev/null; then
        warn "Could not download ${name}; left on the Landing Zone as /tmp/${name}"
        return
    fi
    if ! (cd "$dest" && tar xzf "${name}.tar.gz" --strip-components=1 && rm "${name}.tar.gz"); then
        warn "Failed to extract ${name}; left on the Landing Zone as /tmp/${name}"
        return
    fi
    ssh_lz "$lz_ip" "rm -rf /tmp/${name} /tmp/${name}.tar.gz /tmp/${name}.tar.gz.part" >/dev/null 2>&1 || true
}

collect_managed_sno_logs() {
    # Step logs written by the SNO CI scripts in the runner workspace.
    mkdir -p "${OUTPUT_DIR}/managed_sno/logs"
    shopt -s nullglob
    local f
    # parallel_*.log: the SNO install and openshift-ai deployment tasks (their durations
    # are in the step summary and outputs).
    for f in deploy_sno_*.log verify_sno_*.log parallel_*.log; do
        cp "$f" "${OUTPUT_DIR}/managed_sno/logs/" || true
    done
    shopt -u nullglob
}

collect_managed_sno_state() {
    local lz_ip="$1"
    local name="managed-sno-state-${TIMESTAMP}"

    info "Collecting managed SNO state (hub and SNO)..."
    LZ_CMD_TIMEOUT=600 ssh_lz_script "$lz_ip" "SNO=${ENCLAVE_SNO_VM_CLUSTER_NAME} OUT=/tmp/${name}" <<'REMOTE' \
        || warn "Could not collect managed SNO state"
set -uo pipefail
export PATH="/home/cloud-user/sessions/1/bin:${PATH}"
HUB="/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig"
SNO_KC="/home/cloud-user/sessions/1/${SNO}-kubeconfig"
hub() { oc --kubeconfig "$HUB" --request-timeout=30s "$@"; }
sno() { oc --kubeconfig "$SNO_KC" --request-timeout=30s "$@"; }
# Assisted-service signed URLs (install events/logs, ISO, initrd, discovery
# ignition) carry access tokens; replace them in the dumps.
hubj() { hub "$@" -o json | jq 'walk(if type == "string" and test("api_key=|/byapikey/") then "REDACTED-signed-url" else . end)'; }
mkdir -p "$OUT/hub" "$OUT/sno"

# Hub: every resource involved in discovery, install and import, with status.
hubj -n "$SNO" get agentclusterinstall "$SNO" > "$OUT/hub/agentclusterinstall.json" 2>&1
hubj -n "$SNO" get clusterdeployment "$SNO" > "$OUT/hub/clusterdeployment.json" 2>&1
hubj -n infraenv get agent > "$OUT/hub/agents.json" 2>&1
hubj -n infraenv get bmh > "$OUT/hub/baremetalhosts.json" 2>&1
hubj -n infraenv get infraenv > "$OUT/hub/infraenvs.json" 2>&1
hubj get managedcluster "$SNO" > "$OUT/hub/managedcluster.json" 2>&1
hubj -n "$SNO" get managedclusteraddons > "$OUT/hub/managedclusteraddons.json" 2>&1
hubj -n "$SNO" get klusterletaddonconfig "$SNO" > "$OUT/hub/klusterletaddonconfig.json" 2>&1
{
    echo "=== Policies replicated to ${SNO} ==="
    hub -n "$SNO" get policy -o wide
    echo ""
    echo "=== Per-template compliance ==="
    hub -n "$SNO" get policy -o json | jq -r '.items[] | .metadata.name as $p
        | (.status.details // [])[] | "\($p) / \(.templateMeta.name): \(.compliant // "?") - \(.history[0].message // "")"'
} > "$OUT/hub/policy-compliance.txt" 2>&1

# SNO: cluster state, only once the install has produced a kubeconfig.
if [ -f "$SNO_KC" ]; then
    sno get clusterversion version --show-managed-fields -o yaml > "$OUT/sno/clusterversion.yaml" 2>&1
    sno get clusteroperators -o yaml > "$OUT/sno/clusteroperators.yaml" 2>&1
    {
        echo "=== Cluster operators ==="; sno get clusteroperators
        echo ""; echo "=== Nodes ==="; sno get nodes -o wide
        echo ""; echo "=== Pods ==="; sno get pods -A -o wide
    } > "$OUT/sno/status.txt" 2>&1
else
    echo "SNO kubeconfig not found (install did not complete)" > "$OUT/sno/README.txt"
fi

# Publish the archive only once complete, so a timeout never leaves a partial one.
tar czf "${OUT}.tar.gz.part" -C /tmp "$(basename "$OUT")" && mv -f "${OUT}.tar.gz.part" "${OUT}.tar.gz"
REMOTE
    fetch_managed_sno_dir "$lz_ip" "$name" "state"
}

# Runner only (no Landing Zone access needed): what the SNO VM shows on its screen
# (e.g. a boot stuck before the agent).
collect_managed_sno_vm() {
    local vm_dir="${OUTPUT_DIR}/managed_sno/failure/vm"
    mkdir -p "$vm_dir"
    if [ -n "${ENCLAVE_SNO_VM_NAME:-}" ]; then
        timeout 30 sudo -n virsh domstate "$ENCLAVE_SNO_VM_NAME" --reason > "$vm_dir/domstate.txt" 2>&1 || true
        if timeout 30 sudo -n virsh screenshot "$ENCLAVE_SNO_VM_NAME" "$vm_dir/screenshot.ppm" >/dev/null 2>&1; then
            sudo -n chown "$(id -u):$(id -g)" "$vm_dir/screenshot.ppm" 2>/dev/null || true
        else
            warn "Could not take a screenshot of ${ENCLAVE_SNO_VM_NAME}"
        fi
    fi
}

collect_managed_sno_failure() {
    local lz_ip="$1"
    local name="managed-sno-failure-${TIMESTAMP}"

    info "Collecting managed SNO failure diagnostics..."
    LZ_CMD_TIMEOUT=900 ssh_lz_script "$lz_ip" "SNO=${ENCLAVE_SNO_VM_CLUSTER_NAME} SNO_IP=${ENCLAVE_SNO_VM_CLUSTER_IP:-} OUT=/tmp/${name}" <<'REMOTE' \
        || warn "Could not collect managed SNO failure diagnostics"
set -uo pipefail
export PATH="/home/cloud-user/sessions/1/bin:${PATH}"
HUB="/home/cloud-user/sessions/1/ocp-cluster/auth/kubeconfig"
SNO_KC="/home/cloud-user/sessions/1/${SNO}-kubeconfig"
hub() { oc --kubeconfig "$HUB" --request-timeout=30s "$@"; }
sno() { oc --kubeconfig "$SNO_KC" --request-timeout=30s "$@"; }
mkdir -p "$OUT/hub/logs" "$OUT/sno/problem-pods" "$OUT/lz" "$OUT/sno-host"

# Hub: assisted-service install events and logs bundle (served by assisted-service).
EVENTS_URL=$(hub -n "$SNO" get agentclusterinstall "$SNO" -o jsonpath='{.status.debugInfo.eventsURL}' 2>/dev/null)
LOGS_URL=$(hub -n "$SNO" get agentclusterinstall "$SNO" -o jsonpath='{.status.debugInfo.logsURL}' 2>/dev/null)
[ -n "$EVENTS_URL" ] && curl -sk --max-time 60 "$EVENTS_URL" \
    | jq -r '.[] | "\(.event_time) \(.severity) \(.message)"' > "$OUT/hub/install-events.txt" 2>&1
[ -n "$LOGS_URL" ] && curl -sk --max-time 300 -o "$OUT/hub/install-logs.tar" "$LOGS_URL"

# Hub: Agent validations and events in both namespaces.
hub -n infraenv get agent -o json | jq -r '.items[] | .metadata.name as $a
    | (.status.validationsInfo // {} | to_entries[] | .value[] | "\($a) \(.id): \(.status) - \(.message)")' \
    > "$OUT/hub/agent-validations.txt" 2>&1
for ns in infraenv "$SNO"; do
    hub -n "$ns" get events --sort-by=.lastTimestamp > "$OUT/hub/events-${ns}.txt" 2>&1
done

# Hub: controllers involved in install, import and policy delivery.
hub -n multicluster-engine logs deploy/assisted-service --all-containers --tail=3000 > "$OUT/hub/logs/assisted-service.log" 2>&1
hub -n multicluster-engine logs deploy/managedcluster-import-controller-v2 --tail=2000 > "$OUT/hub/logs/import-controller.log" 2>&1
hub -n open-cluster-management logs deploy/grc-policy-propagator --all-containers --tail=2000 > "$OUT/hub/logs/policy-propagator.log" 2>&1
hub -n multicluster-engine logs statefulset/assisted-image-service --all-containers --tail=3000 > "$OUT/hub/logs/assisted-image-service.log" 2>&1

# SNO host over SSH (the InfraEnv/install key): works from discovery onwards, before
# any kubeconfig exists, so a host that never registers still shows why.
if [ -n "$SNO_IP" ]; then
    # -n: this script itself arrives on stdin (bash -s); the host SSH must not read it.
    HOST_SSH=(ssh -n -i /home/cloud-user/sessions/1/.ssh/id_rsa -o StrictHostKeyChecking=no
        -o UserKnownHostsFile=/dev/null -o ConnectTimeout=10 -o BatchMode=yes "core@${SNO_IP}")
    # Assisted-service URLs and the agent token carry credentials; scrub them as the
    # output is written, so no unscrubbed copy ever exists (even for a timeout archive).
    scrub() {
        sed -E 's#(api_key=)[^&"[:space:]]+#\1REDACTED#g; s#(/byapikey/)[^/"[:space:]]+#\1REDACTED#g;
            s#(PULL_SECRET_TOKEN=)[^"[:space:]]+#\1REDACTED#g; s#([Bb]earer )[^"[:space:]]+#\1REDACTED#g'
    }
    timeout 60 "${HOST_SSH[@]}" 'set -x; cat /proc/cmdline; uptime; systemctl --failed --no-pager;
        sudo podman ps -a; ip -br addr; cat /etc/resolv.conf; cat /etc/containers/registries.conf' \
        2>&1 | scrub > "$OUT/sno-host/status.txt"
    timeout 120 "${HOST_SSH[@]}" 'sudo journalctl -b --no-pager -u agent.service' \
        2>&1 | scrub > "$OUT/sno-host/agent.log"
    timeout 120 "${HOST_SSH[@]}" 'sudo journalctl -b --no-pager | tail -5000' \
        2>&1 | scrub > "$OUT/sno-host/journal.log"
fi

# Landing Zone: Ironic and the BareMetal Operator run as quadlet containers.
for c in ironic baremetal-operator; do
    sudo podman logs --tail 3000 "$c" > "$OUT/lz/${c}.log" 2>&1
done

# SNO: problem pods (describe + logs incl. --previous), events, ACM agents.
if [ -f "$SNO_KC" ]; then
    sno get pods -A -o json | jq -r '.items[]
        | select(.status.phase != "Running" and .status.phase != "Succeeded"
                 or any((.status.containerStatuses // [])[]; .state.waiting != null or .restartCount >= 3))
        | "\(.metadata.namespace)/\(.metadata.name)"' | head -40 | while read -r pod; do
        ns=${pod%/*}; n=${pod#*/}
        sno -n "$ns" describe pod "$n" > "$OUT/sno/problem-pods/${ns}_${n}_describe.txt" 2>&1
        sno -n "$ns" logs "$n" --all-containers --prefix --tail=1000 > "$OUT/sno/problem-pods/${ns}_${n}.log" 2>&1
        sno -n "$ns" logs "$n" --all-containers --prefix --tail=1000 --previous > "$OUT/sno/problem-pods/${ns}_${n}_previous.log" 2>&1
    done
    sno get events -A --sort-by=.lastTimestamp > "$OUT/sno/events.txt" 2>&1
    for ns in open-cluster-management-agent open-cluster-management-agent-addon; do
        mkdir -p "$OUT/sno/$ns"
        sno -n "$ns" get pods -o wide > "$OUT/sno/$ns/pods.txt" 2>&1
        for p in $(sno -n "$ns" get pods -o name 2>/dev/null); do
            sno -n "$ns" logs "$p" --all-containers --prefix --tail=2000 > "$OUT/sno/$ns/${p#pod/}.log" 2>&1
        done
    done
    sno get configurationpolicy -A -o yaml > "$OUT/sno/configurationpolicies.yaml" 2>&1
    # OpenShift AI on the SNO (installed by the openshift-ai policies once labeled).
    mkdir -p "$OUT/sno/openshift-ai"
    for r in subscriptions.operators.coreos.com clusterserviceversions.operators.coreos.com \
             installplans.operators.coreos.com catalogsources.operators.coreos.com; do
        sno get "$r" -A -o wide > "$OUT/sno/openshift-ai/${r%%.*}.txt" 2>&1
    done
    sno get datasciencecluster -o yaml > "$OUT/sno/openshift-ai/datascienceclusters.yaml" 2>&1
    sno get dscinitialization -o yaml > "$OUT/sno/openshift-ai/dscinitializations.yaml" 2>&1
    sno get imagedigestmirrorsets,imagetagmirrorsets -o yaml > "$OUT/sno/openshift-ai/mirror-sets.yaml" 2>&1
fi

# Publish the archive only once complete, so a timeout never leaves a partial one.
tar czf "${OUT}.tar.gz.part" -C /tmp "$(basename "$OUT")" && mv -f "${OUT}.tar.gz.part" "${OUT}.tar.gz"
REMOTE
    fetch_managed_sno_dir "$lz_ip" "$name" "failure"
}

#####################################
# COLLECTION LEVEL ORCHESTRATION
#####################################

collect_basic() {
    info "=== BASIC COLLECTION ==="
    collect_system_info
    collect_system_processes
    info "✓ Basic collection complete"
}

collect_infra() {
    info "=== INFRASTRUCTURE COLLECTION ==="
    collect_system_performance
    collect_system_logs
    collect_libvirt_vms
    collect_libvirt_vm_xml
    collect_libvirt_networks
    collect_libvirt_network_xml
    collect_libvirt_storage
    collect_network_interfaces
    collect_network_bridges
    collect_network_firewall
    collect_network_dns
    collect_bmc_status
    info "✓ Infrastructure collection complete"
}

collect_lz_fallback_logs() {
    mkdir -p "${OUTPUT_DIR}/landing-zone"
    info "Collecting Landing Zone logs without SSH (fallback)..."

    local lz_vm_name
    lz_vm_name=$(get_landing_zone_vm_name)
    info "Using VM name: $lz_vm_name"

    # Collect serial console log (contains boot messages, cloud-init output)
    local console_log="/var/log/libvirt/qemu/${lz_vm_name}-console.log"
    if sudo test -f "$console_log"; then
        info "Collecting serial console log: $console_log"
        # shellcheck disable=SC2024  # Redirect as user intentional - output file must be user-owned for artifact upload
        sudo cat "$console_log" > "${OUTPUT_DIR}/landing-zone/serial-console.log" 2>&1 || warn "Could not collect serial console log"
    else
        warn "Serial console log not found: $console_log"
    fi

    # Collect qemu domain log (contains qemu command line, not console output)
    local domain_log="/var/log/libvirt/qemu/${lz_vm_name}.log"
    if sudo test -f "$domain_log"; then
        # shellcheck disable=SC2024  # Redirect as user intentional - output file must be user-owned for artifact upload
        sudo cat "$domain_log" > "${OUTPUT_DIR}/landing-zone/qemu-domain.log" 2>&1 || true
    fi

    # Collect VM state for debugging
    {
        echo "=== VM State ==="
        sudo virsh domstate "$lz_vm_name" 2>&1 || echo "Could not get VM state"
        echo ""
        echo "=== VM Info ==="
        sudo virsh dominfo "$lz_vm_name" 2>&1 || echo "Could not get VM info"
    } > "${OUTPUT_DIR}/landing-zone/vm-state.txt" 2>&1 || true
}

collect_deployment() {
    info "=== DEPLOYMENT COLLECTION ==="

    # Runner-side SNO step logs don't need the Landing Zone; collect them first.
    if managed_sno_enabled; then
        collect_managed_sno_logs
    fi

    local lz_ip
    lz_ip=$(get_landing_zone_ip)

    if [ -z "$lz_ip" ]; then
        warn "Landing Zone IP not found, attempting fallback collection"
        collect_lz_fallback_logs
        return
    fi

    info "Landing Zone IP: $lz_ip"

    if ! test_lz_ssh "$lz_ip"; then
        warn "Cannot SSH to Landing Zone, attempting fallback collection"
        collect_lz_fallback_logs
        return
    fi

    collect_lz_system_info "$lz_ip"
    collect_lz_dns_config "$lz_ip"
    collect_lz_cloud_init "$lz_ip"
    collect_lz_rhsm "$lz_ip"
    collect_lz_deployment_logs "$lz_ip"
    collect_lz_plugin_deployment_logs "$lz_ip"
    collect_lz_pipeline_logs "$lz_ip"
    collect_lz_installation_history "$lz_ip"
    collect_lz_config_files "$lz_ip"
    collect_lz_enclave_config "$lz_ip"
    collect_lz_helm_values "$lz_ip"
    collect_lz_services "$lz_ip"
    collect_lz_registry "$lz_ip"

    if managed_sno_enabled; then
        collect_managed_sno_state "$lz_ip"
    fi

    info "✓ Deployment collection complete"
}

collect_full() {
    info "=== FULL COLLECTION (includes cluster) ==="

    # Runner-side SNO VM capture doesn't need the Landing Zone; collect it first.
    if managed_sno_enabled; then
        collect_managed_sno_vm
    fi

    local lz_ip
    lz_ip=$(get_landing_zone_ip)

    if [ -z "$lz_ip" ]; then
        warn "Landing Zone IP not found, skipping cluster collection"
        return
    fi

    if ! test_lz_ssh "$lz_ip"; then
        warn "Cannot SSH to Landing Zone, skipping cluster collection"
        return
    fi

    if ! check_kubeconfig_exists "$lz_ip"; then
        warn "Kubeconfig not found, skipping cluster collection"
        return
    fi

    collect_cluster_kubeconfig "$lz_ip"
    collect_cluster_status "$lz_ip"
    collect_cluster_events "$lz_ip"
    collect_cluster_pods "$lz_ip"
    collect_cluster_problem_pod_logs "$lz_ip"
    collect_cluster_updateservice_diagnostics "$lz_ip"
    collect_cluster_quay_diagnostics "$lz_ip"
    collect_cluster_plugin_diagnostics "$lz_ip"

    if managed_sno_enabled; then
        collect_managed_sno_failure "$lz_ip"
    fi

    info "✓ Full collection complete"
}

#####################################
# MAIN EXECUTION
#####################################

case "$LEVEL" in
    basic)
        collect_basic
        ;;
    infra)
        collect_basic
        collect_infra
        ;;
    deployment)
        collect_basic
        collect_infra
        collect_deployment
        ;;
    full)
        collect_basic
        collect_infra
        collect_deployment
        collect_full
        ;;
    *)
        error "Invalid level: $LEVEL"
        echo "Valid levels: basic, infra, deployment, full"
        exit 1
        ;;
esac

# Create summary
{
    echo "=== Artifact Collection Summary ==="
    echo "Timestamp: $TIMESTAMP"
    echo "Level: $LEVEL"
    echo "Output Directory: $OUTPUT_DIR"
    echo ""
    echo "=== Collection Status ==="
    if [ "$COLLECTION_ERRORS" -eq 0 ] && [ "$COLLECTION_WARNINGS" -eq 0 ]; then
        echo "✓ All collections successful"
    else
        [ "$COLLECTION_WARNINGS" -gt 0 ] && echo "⚠️  Warnings: $COLLECTION_WARNINGS"
        [ "$COLLECTION_ERRORS" -gt 0 ] && echo "❌ Errors: $COLLECTION_ERRORS"
    fi
    echo ""
    echo "=== Collected Files ==="
    find "$OUTPUT_DIR" -type f -exec ls -lh {} \; | awk '{print $9, $5}' | sort
    echo ""
    echo "=== Total Size ==="
    du -sh "$OUTPUT_DIR"
    echo ""
    echo "=== Directory Structure ==="
    tree -L 2 "$OUTPUT_DIR" 2>/dev/null || find "$OUTPUT_DIR" -type d | sort
} > "${OUTPUT_DIR}/collection-summary.txt"

info "✓ Artifact collection complete"
if [ "$COLLECTION_WARNINGS" -gt 0 ]; then
    # Use info instead of warn to avoid incrementing counter again
    echo -e "${YELLOW}[INFO]${NC} Collection completed with $COLLECTION_WARNINGS warning(s)"
    if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
        echo "" >> "$GITHUB_STEP_SUMMARY"
        echo "## ⚠️ Collection Warnings ($COLLECTION_WARNINGS)" >> "$GITHUB_STEP_SUMMARY"
        echo "" >> "$GITHUB_STEP_SUMMARY"
        echo "Artifact collection completed with warnings (non-fatal):" >> "$GITHUB_STEP_SUMMARY"
        echo "" >> "$GITHUB_STEP_SUMMARY"
        echo "> Check annotations above for details." >> "$GITHUB_STEP_SUMMARY"
    fi
fi
if [ "$COLLECTION_ERRORS" -gt 0 ]; then
    error "Collection completed with $COLLECTION_ERRORS error(s)"
fi
info "Summary: ${OUTPUT_DIR}/collection-summary.txt"

# Print summary to stdout
cat "${OUTPUT_DIR}/collection-summary.txt"

# Note: Exit 0 even with warnings/errors - artifact collection is best-effort
# The actual CI job should fail based on test results, not artifact collection
exit 0
