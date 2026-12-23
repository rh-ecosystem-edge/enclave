#!/bin/bash
# Guard against leaking PEM private key material into CI logs/artifacts.
#
# Scans the given files/directories (default: artifacts/) for PEM private key
# blocks ("-----BEGIN ... PRIVATE KEY-----"). Offending files are truncated
# (so the key is never published, even if a later step uploads anyway) and the
# script exits non-zero, listing them. Used on artifacts/ before upload and on
# $GITHUB_ENV after generate_ironic_cert.sh, so key material never reaches the
# env block GitHub prints in every later step's log. Compressed archives are
# not inspected.
#
# Usage: ./check_no_private_keys.sh [path ...]

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

source "${ENCLAVE_DIR}/ci/lib/output.sh"

if [ $# -eq 0 ]; then
    set -- artifacts
fi

for path in "$@"; do
    if [ ! -e "$path" ]; then
        error "Path not found: $path"
        exit 2
    fi
done

# -a scans binary files too (a NUL byte must not hide a key); -l prints only
# file names, never key material. Status 0 = match, 1 = none, >1 = scan error.
SCAN_STATUS=0
MATCHES=$(LC_ALL=C grep -rlaE -- '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' "$@") \
    || SCAN_STATUS=$?

if [ -n "$MATCHES" ]; then
    error "PEM private key material found in (truncated):"
    while IFS= read -r file; do
        : > "$file"
        error "  ${file}"
    done <<< "$MATCHES"
    error "Refusing to continue: private keys must never reach CI logs or artifacts."
    exit 1
fi

if [ "$SCAN_STATUS" -gt 1 ]; then
    error "Private key scan incomplete (grep exit ${SCAN_STATUS}); treating as unsafe."
    exit 2
fi

success "No PEM private key material found in: $*"
