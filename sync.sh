#!/bin/bash
set -euo pipefail
export TZ=UTC0

# Config file paths — single source of truth is load-vars.yaml inside playbooks.
# These are only used for shell-level checks and getValue before Ansible runs.
global_vars=config/global.yaml
certs_vars=config/certificates.yaml

getValue(){
    python -c 'import sys, yaml, json; print(json.dumps(yaml.safe_load(sys.stdin)))' < $global_vars \
        | jq -r $1
}

step_done(){
    echo -e "\e[38;5;10m Done...\033[0m" | tee -a ${log}
    date | tee -a ${log}
}

workingDir=$(getValue .workingDir)
lck=~/.lck-rh-lz
DSTAMP=$(date +%Y%m%d_%H%M%S)
logdir=${workingDir}/logs
log="$logdir/${DSTAMP}-sync"

_cleanup(){
    rm -fr "${lck}"
}

# Fail fast on an invalid/expired kubeconfig, before the long mirror step.
check_cluster_session(){
    local kubeconfig="${workingDir}/ocp-cluster/auth/kubeconfig"
    local oc_bin="${workingDir}/bin/oc"

    if [ ! -x "${oc_bin}" ]; then
        echo "ERROR: oc binary not found or not executable at ${oc_bin}." | tee -a ${log}
        echo "       Ensure the cluster is installed before running sync.sh." | tee -a ${log}
        exit 1
    fi
    if [ ! -f "${kubeconfig}" ]; then
        echo "ERROR: kubeconfig not found at ${kubeconfig}." | tee -a ${log}
        echo "       Ensure the cluster is installed before running sync.sh." | tee -a ${log}
        exit 1
    fi
    if ! KUBECONFIG="${kubeconfig}" "${oc_bin}" whoami --request-timeout=10s >/dev/null 2>&1; then
        echo "ERROR: Cannot authenticate to the cluster using ${kubeconfig}." | tee -a ${log}
        echo "       The session is likely expired or invalid, or the API is" | tee -a ${log}
        echo "       unreachable. Re-authenticate against that kubeconfig" | tee -a ${log}
        echo "       (KUBECONFIG=${kubeconfig} oc login ...) or refresh it, then" | tee -a ${log}
        echo "       re-run sync.sh." | tee -a ${log}
        exit 1
    fi
}

echo " "
echo " ██████╗░███████╗██████╗░  ██╗░░██╗░█████╗░████████╗"
echo " ██╔══██╗██╔════╝██╔══██╗  ██║░░██║██╔══██╗╚══██╔══╝"
echo " ██████╔╝█████╗░░██║░░██║  ███████║███████║░░░██║░░░"
echo " ██╔══██╗██╔══╝░░██║░░██║  ██╔══██║██╔══██║░░░██║░░░"
echo " ██║░░██║███████╗██████╔╝  ██║░░██║██║░░██║░░░██║░░░"
echo " ╚═╝░░╚═╝╚══════╝╚═════╝░  ╚═╝░░╚═╝╚═╝░░╚═╝░░░╚═╝░░░"
echo " "
echo "This script is designed to be re-run on demand "
echo "NOTE: Some functions will reuse local caches   "

if [ -e ${lck} ]; then
    echo "Existing lock ${lck} found, exiting"
    exit 1
fi
touch ${lck}

trap _cleanup EXIT

echo 'Runtime Host:'
cat /etc/redhat-release
echo ' - '
if ! [[ $(</etc/os-release) =~ CPE_NAME=\"cpe:/o:redhat:enterprise_linux:10(\.?.*)?\" ]]; then
    echo "RHEL 10 Check Failed"
    exit 1
fi

# Print the identity of this bundle without the enclave CLI, which may not be
# installed yet: the .version file, else the git HEAD sha when this directory
# is the top level of its repository. Best effort: prints "unknown" instead of
# failing.
print_bundle_identity() {
    local identity=""
    if [ -s .version ]; then
        identity=$(head -n 1 .version 2>/dev/null) || identity=""
    fi
    if [ -z "${identity}" ]; then
        identity=$(
            unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CONFIG \
                GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_DIR GIT_GRAFT_FILE \
                GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE GIT_NO_REPLACE_OBJECTS \
                GIT_OBJECT_DIRECTORY GIT_PREFIX GIT_REPLACE_REF_BASE \
                GIT_SHALLOW_FILE GIT_WORK_TREE
            [ "$(git rev-parse --show-toplevel 2>/dev/null)" = "$(pwd -P)" ] || exit 1
            git rev-parse HEAD 2>/dev/null
        ) || identity=""
    fi
    echo "Enclave identity: ${identity:-unknown}" | tee -a "${log}" || true
}

mkdir -p "$(dirname $log)"
date > "$log"
print_bundle_identity

echo "Check Config .. " | tee -a ${log}
FList="ansible.cfg  bootstrap.sh  playbooks/main.yaml  playbooks/  \
        setup_ansible.sh  setup_env.sh $global_vars $certs_vars"
for x in $FList; do
    if [ -e $x ]; then
        echo "file check passed ..." $x   | tee -a ${log}
    else
        echo "Config missing : " $x  | tee -a ${log}
    fi
done

step_done

echo "Checking cluster session .. " | tee -a ${log}
    check_cluster_session
step_done

echo "Configuring environment .. "  | tee -a ${log}
    sudo bash -e ./setup_env.sh 2>&1 | tee -a ${log}
    bash -e ./setup_ansible.sh 2>&1 | tee -a ${log}
step_done

enclave version show --working-dir "${workingDir}" 2>&1 | tee -a "${log}" || true

# Reject the sync before it changes anything unless this release accepts the
# installation. SKIP_VERSION_CHECK=true turns a rejection into a warning.
echo "Checking upgrade path .. " | tee -a "${log}"
    check_upgrade_args=(--working-dir "${workingDir}" --operation sync)
    record_args=()
    if [ "${SKIP_VERSION_CHECK:-false}" = "true" ]; then
        check_upgrade_args+=(--skip-version-check)
        record_args=(-e '{"enclave_operation_details": {"skip_version_check": true}}')
    fi
    PATH="${workingDir}/bin:${PATH}" \
        KUBECONFIG="${workingDir}/ocp-cluster/auth/kubeconfig" \
        enclave version check-upgrade "${check_upgrade_args[@]}" 2>&1 | tee -a "${log}"
step_done

echo "Validating Config .. " | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/validation/validate-schema.yaml -e fresh=false --tags validate-config
    bash ./validations.sh --skip-check-leftovers 2>&1 | tee -a "${log}"
step_done

echo "Restoring recorded fleet operator approvals .. " | tee -a "${log}"
    PATH="${workingDir}/bin:${HOME}/.local/bin:${PATH}" \
        KUBECONFIG="${workingDir}/ocp-cluster/auth/kubeconfig" \
        enclave reconcile toggle-install-plan-approval manual 2>&1 | tee -a "${log}"
step_done

echo "Refreshing control binaries .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/01-prepare.yaml -e fresh=false --tags download-control-binaries
step_done

echo "Configure MultiClusterHub .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/06-day2.yaml -e fresh=false --tags acm-mch
step_done

echo "Building local cache .. " | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/02-mirror.yaml -e fresh=false --tags mirror-registry
step_done

echo "Quay disconnected .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/06-day2.yaml -e fresh=false --tags quay-disconnected
step_done

echo "Checking release signatures .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/06-day2.yaml -e fresh=false --tags release-signatures
step_done

echo "MCE AgentServiceConfig .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/01-prepare.yaml -e fresh=false --tags download-content
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/06-day2.yaml -e fresh=false --tags mce-asc
step_done

echo "ACM ClusterImageSets .." | tee -a ${log}
    ANSIBLE_LOG_PATH=${log} ansible-playbook playbooks/06-day2.yaml -e fresh=false --tags acm-cis
step_done

echo "Recording sync in the installation history .." | tee -a "${log}"
    ANSIBLE_LOG_PATH="${log}" ansible-playbook playbooks/record-operation.yaml -e fresh=false -e enclave_operation=sync "${record_args[@]}"
step_done
