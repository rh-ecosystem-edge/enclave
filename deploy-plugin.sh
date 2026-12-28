#!/bin/bash
set -euo pipefail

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
    working_dir=$(python -c '
import sys
import yaml

try:
    with open("config/global.yaml") as config_file:
        config = yaml.safe_load(config_file)
except (OSError, yaml.YAMLError):
    sys.exit("Error: cannot read config/global.yaml; set WORKING_DIR explicitly.")

working_dir = config.get("workingDir") if isinstance(config, dict) else None
if not isinstance(working_dir, str) or not working_dir.strip():
    sys.exit("Error: set workingDir in config/global.yaml or provide WORKING_DIR.")
print(working_dir)
')
fi

log_dir="${working_dir}/logs"
mkdir -p -- "$log_dir"
log_dir=$(cd -- "$log_dir" && pwd -P)
timestamp=$(date +%Y%m%d_%H%M%S)
log="${log_dir}/${timestamp}-deploy-plugin-${plugin_name}"
attempt=0
while ! (umask 077; set -o noclobber; : > "$log") 2>/dev/null; do
    if [[ ! -e "$log" && ! -L "$log" ]]; then
        printf 'Error: cannot create log file: %s\n' "$log" >&2
        exit 1
    fi
    attempt=$((attempt + 1))
    log="${log_dir}/${timestamp}.${attempt}-deploy-plugin-${plugin_name}"
done

date > "$log"
printf 'Plugin deployment log: %s\n' "$log"
export ANSIBLE_LOG_PATH="$log"
exec make deploy-plugin "$@" "WORKING_DIR=$working_dir" "PLUGIN=$plugin_name"
