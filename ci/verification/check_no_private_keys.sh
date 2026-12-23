#!/bin/bash
# Guard against leaking PEM private key material into CI logs/artifacts.
#
# Scans the given files/directories (default: artifacts/) for PEM private key
# blocks ("-----BEGIN ... PRIVATE KEY-----"). Symlinks under the paths are
# removed first (their targets are left alone). Offending files are truncated
# and the script exits non-zero, listing them: 1 = keys found and removed,
# 2 = unsafe (scan incomplete, or a file or symlink could not be removed). When
# GITHUB_OUTPUT is set it records upload_safe, written once at the end, so the
# workflow uploads only fully scanned and sanitized artifacts. Used on
# artifacts/ before upload and on $GITHUB_ENV after generate_ironic_cert.sh,
# so key material never reaches the env block GitHub prints in every later
# step's log. Compressed archives are not inspected.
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

# Names are passed NUL-delimited through temp files (Bash variables can't hold
# NUL), so a newline in a file name can't split it into other paths.
LIST_DIR=$(mktemp -d)
trap 'rm -rf -- "$LIST_DIR"' EXIT

# upload-artifact follows symlinks but grep -r does not, so a link could carry
# an unscanned file into the upload. Remove the links (never their targets).
LINKS_FAILED=false
find -H "$@" -mindepth 1 -type l -print0 > "${LIST_DIR}/links" || LINKS_FAILED=true
while IFS= read -r -d '' link; do
    if rm -f -- "$link" 2>/dev/null && [ ! -L "$link" ]; then
        warning "Removed symlink (not scanned, would bypass the check): ${link}"
    else
        error "Could not remove symlink: ${link}"
        LINKS_FAILED=true
    fi
done < "${LIST_DIR}/links"

# -a scans binary files too (a NUL byte must not hide a key); -l prints only
# file names, never key material. Status 0 = match, 1 = none, >1 = scan error.
SCAN_STATUS=0
LC_ALL=C grep -rlaE --null -- '-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----' "$@" \
    > "${LIST_DIR}/matches" || SCAN_STATUS=$?

# Empty each matching file; a file that cannot be emptied keeps its key.
MATCHES=false
SANITIZE_FAILED=false
while IFS= read -r -d '' file; do
    if [ "$MATCHES" = false ]; then
        error "PEM private key material found in:"
        MATCHES=true
    fi
    if [ -f "$file" ] && : 2>/dev/null > "$file"; then
        error "  ${file} (emptied)"
    else
        error "  ${file} (could NOT be emptied)"
        SANITIZE_FAILED=true
    fi
done < "${LIST_DIR}/matches"
if [ "$MATCHES" = true ]; then
    error "Refusing to continue: private keys must never reach CI logs or artifacts."
fi

UPLOAD_SAFE=true
if [ "$SCAN_STATUS" -gt 1 ] || [ "$SANITIZE_FAILED" = true ] \
    || [ "$LINKS_FAILED" = true ]; then
    UPLOAD_SAFE=false
fi
# Written only after sanitization so the workflow never sees a premature true.
if [ -n "${GITHUB_OUTPUT:-}" ]; then
    echo "upload_safe=${UPLOAD_SAFE}" >> "$GITHUB_OUTPUT"
fi

if [ "$SCAN_STATUS" -gt 1 ]; then
    error "Private key scan incomplete (grep exit ${SCAN_STATUS}); treating as unsafe."
fi
if [ "$UPLOAD_SAFE" = false ]; then
    exit 2
fi

if [ "$MATCHES" = true ]; then
    exit 1
fi

success "No PEM private key material found in: $*"
