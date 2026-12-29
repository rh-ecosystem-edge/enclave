#!/bin/bash
set -euo pipefail
export TZ=UTC0

global_vars=config/global.yaml

getValue(){
    python -c 'import sys, yaml, json; print(json.dumps(yaml.safe_load(sys.stdin)))' < "$global_vars" \
        | jq -er "$1"
}

usage() {
    printf 'Usage: %s <plugin-name> [MAKE_VAR=value ...]\n' "$0"
}

case "${1:-}" in
    -h|--help) usage; exit 0 ;;
    "") usage >&2; exit 1 ;;
esac

plugin_name="$1"
shift
if [[ ! "$plugin_name" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    printf 'Error: invalid plugin name: %s\n' "$plugin_name" >&2
    exit 1
fi

working_dir="${WORKING_DIR:-}"
for arg in "$@"; do
    if [[ "$arg" == WORKING_DIR=* ]]; then
        working_dir="${arg#WORKING_DIR=}"
    fi
done
if [[ -z "$working_dir" ]]; then
    if ! working_dir=$(getValue '.workingDir | strings | select(test("\\S"))' 2>/dev/null); then
        printf 'Error: set workingDir in %s or provide WORKING_DIR.\n' "$global_vars" >&2
        exit 1
    fi
fi

lck="$HOME/.lck-rh-lz-deploy-plugin-${plugin_name}"
if ! (set -o noclobber; : > "$lck") 2>/dev/null; then
    if [[ -e "$lck" || -L "$lck" ]]; then
        printf 'Existing lock %s found, exiting\n' "$lck" >&2
    else
        printf 'Error: cannot create lock file: %s\n' "$lck" >&2
    fi
    exit 1
fi
trap 'rm -f -- "$lck"' EXIT

log_dir="${working_dir}/logs"
mkdir -p -- "$log_dir"
log_dir=$(cd -- "$log_dir" && pwd -P)
timestamp=$(date +%Y%m%d_%H%M%S)
log="${log_dir}/${timestamp}-deploy-plugin-${plugin_name}"
if ! (umask 077; set -o noclobber; date > "$log"); then
    printf 'Error: cannot create log file: %s\n' "$log" >&2
    exit 1
fi

printf 'Plugin deployment log: %s\n' "$log"
export ANSIBLE_LOG_PATH="$log"
make deploy-plugin "$@" "WORKING_DIR=$working_dir" "PLUGIN=$plugin_name"
