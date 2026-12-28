#!/bin/bash
set -euo pipefail
export TZ=UTC0

# Upgrade script for Red Hat Sovereign Enclave
# Run sync.sh BEFORE running this script to ensure content is synchronized

global_vars=config/global.yaml

getValue(){
    python -c 'import sys, yaml, json; print(json.dumps(yaml.safe_load(sys.stdin)))' < "$global_vars" \
        | jq -r "$1"
}

step_done(){
    echo -e "\e[38;5;10m Done...\033[0m" | tee -a "${log}"
    date | tee -a "${log}"
}

workingDir=$(getValue .workingDir)
DSTAMP=$(date +%Y%m%d_%H%M%S)
logdir=${workingDir}/logs
log="$logdir/${DSTAMP}-upgrade"

mkdir -p "$(dirname "$log")"
date > "$log"

enclave version show --working-dir "${workingDir}" 2>&1 | tee -a "${log}" || true

# SKIP_VERSION_CHECK=true turns an upgrade-path rejection into a warning.
upgrade_args=(-e fresh=false)
if [ "${SKIP_VERSION_CHECK:-false}" = "true" ]; then
    upgrade_args+=(-e enclave_skip_version_check=true)
fi

echo "Running Enclave upgrade migrations .. " | tee -a "${log}"
    ANSIBLE_LOG_PATH="${log}" ansible-playbook playbooks/upgrade.yaml "${upgrade_args[@]}"
step_done
