#!/bin/bash
# Re-read the live trust-manager ConfigMap on every invocation so Ansible
# retries do not compare against a stale bundle snapshot.

set -euo pipefail

: "${OC_BIN:?OC_BIN must be set}"
: "${BUNDLE_NAME:?BUNDLE_NAME must be set}"
: "${BUNDLE_NAMESPACE:?BUNDLE_NAMESPACE must be set}"
: "${BUNDLE_KEY:?BUNDLE_KEY must be set}"
: "${HELPER_PATH:?HELPER_PATH must be set}"
: "${EXPECTED_PATH:?EXPECTED_PATH must be set}"

bundle="$(
  "$OC_BIN" get configmap "$BUNDLE_NAME" \
    --namespace "$BUNDLE_NAMESPACE" \
    -o json \
  | jq -r --arg key "$BUNDLE_KEY" '.data[$key]'
)"

printf '%s' "$bundle" | python3 "$HELPER_PATH" contains "$EXPECTED_PATH"
