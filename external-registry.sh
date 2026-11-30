#!/bin/bash
# Maintain the external registry used by an enclave installation in external registry mode.
#
#   external-registry.sh build --push-authfile FILE [--plugin NAME]
#       Mirror every unit the configuration requires (or only one plugin's units) into the
#       external registry and publish their metadata. FILE holds push credentials for the
#       registry; they are never stored in the enclave config.
#   external-registry.sh verify [--plugin NAME]
#       Check, without changing anything, that the external registry holds every unit the
#       configuration requires.
#
# Runs on any host with the enclave content and the installation config (config/global.yaml
# with externalRegistry set).
set -euo pipefail

global_vars=config/global.yaml

usage() {
    sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
    exit "${1:-0}"
}

getValue() {
    python3 -c 'import sys, yaml, json; json.dump(yaml.safe_load(sys.stdin), sys.stdout)' < "${global_vars}" | jq -r "$1"
}

[[ $# -ge 1 ]] || usage 1
command=$1
shift
case "${command}" in
    build|verify) ;;
    -h|--help) usage ;;
    *) echo "Error: unknown command ${command}"; usage 1 ;;
esac

plugin=""
push_authfile="${EXTERNAL_REGISTRY_PUSH_AUTHFILE:-}"
while [[ $# -gt 0 ]]; do
    case $1 in
        --plugin) plugin=${2:?--plugin needs a name}; shift 2 ;;
        --push-authfile) push_authfile=${2:?--push-authfile needs a file}; shift 2 ;;
        -h|--help) usage ;;
        *) echo "Error: unknown option $1"; usage 1 ;;
    esac
done

if [[ ! -f "${global_vars}" ]]; then
    echo "Error: ${global_vars} not found"
    exit 1
fi
if [[ "${command}" == build && ! -f "${push_authfile}" ]]; then
    echo "Error: build needs --push-authfile FILE (or EXTERNAL_REGISTRY_PUSH_AUTHFILE)"
    exit 1
fi

workingDir=$(getValue .workingDir)
log="${workingDir}/logs/$(date +%Y%m%d_%H%M%S)-external-registry-${command}"
mkdir -p "$(dirname "${log}")"
date > "${log}"

extra_vars=$(jq -cn --arg plugin "${plugin}" --arg authfile "${push_authfile}" \
    '{fresh: false, external_registry_plugin: $plugin}
     + (if $authfile != "" then {external_registry_push_authfile: $authfile} else {} end)')

echo "External registry ${command} ${plugin:+(plugin ${plugin}) }.. " | tee -a "${log}"
ANSIBLE_LOG_PATH=${log} ansible-playbook "playbooks/external-registry-${command}.yaml" \
    --extra-vars "${extra_vars}"
echo " Done... $(date)" | tee -a "${log}"
