#!/bin/bash
# Run the external registry integration tests against a throwaway registry.
#
# Starts a distribution registry container with TLS from a test CA on localhost, then runs
# src/tests/test_external_registry_integration.py with the registry, its CA and an unrelated CA
# in the environment. Needs podman or docker, openssl, skopeo and uv. Every test image is built
# locally; only the registry image itself is pulled.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

source "${ENCLAVE_DIR}/ci/lib/output.sh"

REGISTRY_IMAGE="${REGISTRY_IMAGE:-docker.io/library/registry:2}"
REGISTRY_PORT="${REGISTRY_PORT:-5443}"
CONTAINER_NAME="enclave-external-registry-test-$$"

if command -v podman >/dev/null 2>&1; then
    engine=podman
elif command -v docker >/dev/null 2>&1; then
    engine=docker
else
    error "podman or docker is required"
    exit 1
fi

work_dir="$(mktemp -d)"
cleanup() {
    "${engine}" rm -f -v "${CONTAINER_NAME}" >/dev/null 2>&1 || true
    rm -rf "${work_dir}"
}
trap cleanup EXIT

make_ca() {
    local dir=$1
    mkdir -p "${dir}"
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj "/CN=enclave-test-ca" \
        -keyout "${dir}/ca.key" -out "${dir}/ca.crt" 2>/dev/null
}

info "External registry integration tests"

make_ca "${work_dir}/ca"
make_ca "${work_dir}/bad-ca"
openssl req -newkey rsa:2048 -nodes -subj "/CN=localhost" \
    -keyout "${work_dir}/server.key" -out "${work_dir}/server.csr" 2>/dev/null
openssl x509 -req -in "${work_dir}/server.csr" -days 1 \
    -CA "${work_dir}/ca/ca.crt" -CAkey "${work_dir}/ca/ca.key" -CAcreateserial \
    -extfile <(printf "subjectAltName=DNS:localhost,IP:127.0.0.1") \
    -out "${work_dir}/server.crt" 2>/dev/null
chmod 0644 "${work_dir}/server.key"

"${engine}" run -d --name "${CONTAINER_NAME}" -p "127.0.0.1:${REGISTRY_PORT}:5000" \
    -v "${work_dir}:/certs:ro,Z" \
    -e REGISTRY_HTTP_TLS_CERTIFICATE=/certs/server.crt \
    -e REGISTRY_HTTP_TLS_KEY=/certs/server.key \
    "${REGISTRY_IMAGE}" >/dev/null

for _ in $(seq 1 30); do
    if curl -sf --cacert "${work_dir}/ca/ca.crt" "https://localhost:${REGISTRY_PORT}/v2/" >/dev/null; then
        break
    fi
    sleep 1
done

cd "${ENCLAVE_DIR}"
ENCLAVE_TEST_REGISTRY="localhost:${REGISTRY_PORT}" \
ENCLAVE_TEST_REGISTRY_CERT_DIR="${work_dir}/ca" \
ENCLAVE_TEST_REGISTRY_BAD_CERT_DIR="${work_dir}/bad-ca" \
    uv run --all-packages pytest -v -p no:cacheprovider src/tests/test_external_registry_integration.py

success "External registry integration tests passed"
