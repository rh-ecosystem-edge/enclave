#!/bin/bash

set -x

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

UV_VERSION="0.12.23"
UV_PREFIX="$HOME/.local"

UV_INSTALLER=$(mktemp)
curl -LsSf "https://astral.sh/uv/${UV_VERSION}/install.sh" -o "$UV_INSTALLER"
UV_UNMANAGED_INSTALL="$UV_PREFIX/bin" sh "$UV_INSTALLER"
rm -f "$UV_INSTALLER"

# Constrain the tool environment to the dependency versions recorded in uv.lock
UV_CONSTRAINTS=$(mktemp)
trap 'rm -f "$UV_CONSTRAINTS"' EXIT
"$UV_PREFIX/bin/uv" export --frozen --no-hashes --no-emit-project \
    --no-emit-workspace --no-default-groups -o "$UV_CONSTRAINTS" >/dev/null

"$UV_PREFIX/bin/uv" tool install . \
    --with-executables-from ansible-core \
    --reinstall-package enclave \
    --constraints "$UV_CONSTRAINTS"

# Download Ansible Collections to check the checksum
# Check if the 'collections' directory exists and has files in it
if [ -d "collections" ] && [ "$(ls -A collections)" ] && sha256sum --status -c ansible_collections.sha256; then
    echo "Collections already exist. Skipping download."
elif [[ "${ENCLAVE_CI_GALAXY_FALLBACK:-}" == 1 ]]; then
    UV_TOOL_DIR=$("$UV_PREFIX/bin/uv" tool dir)
    "$UV_TOOL_DIR/enclave/bin/python" src/enclave_ci/enclave_ci/ansible_collections.py --download .
    exit 0
else
    echo "Collections not found or empty. Downloading..."
    ansible-galaxy collection download --download-path collections --requirements-file ansible_collections.txt
fi

# Check if checksum is correct
cat ansible_collections.sha256 | sha256sum -c

# Install downloaded Ansible Collections
cd collections
ansible-galaxy collection install -r requirements.yml --offline
