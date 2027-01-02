#!/bin/bash
set -euo pipefail

if [[ "${CLAIR_IMPORT_DISPATCH:-false}" == true ]]; then
    plugins=${CLAIR_IMPORT_PLUGINS:-}
    if [[ "$plugins" == *$'\n'* || "$plugins" == *$'\r'* ]]; then
        echo 'The enabled-plugins input must be a single comma-separated line.' >&2
        exit 1
    fi
    required=false
    if [[ "$plugins" =~ (^|,)[[:blank:]]*clair-import[[:blank:]]*(,|$) ]]; then
        required=true
    fi
    printf 'required=%s\n' "$required" >> "$GITHUB_OUTPUT"
    exit 0
fi

if [[ ! "$CLAIR_IMPORT_BASE_SHA" =~ ^[0-9a-f]{40}$ ]]; then
    echo 'Missing or invalid Clair import comparison base SHA.' >&2
    exit 1
fi

# The normal checkout remains shallow. Fetch just the event's base tree.
if ! git cat-file -e "${CLAIR_IMPORT_BASE_SHA}^{commit}" 2>/dev/null; then
    git fetch --no-tags --depth=1 origin "$CLAIR_IMPORT_BASE_SHA"
fi

plugin_changes=$(git diff --name-only "$CLAIR_IMPORT_BASE_SHA" HEAD -- plugins/clair-import/)
operator_defaults_change=$(git diff --name-only "$CLAIR_IMPORT_BASE_SHA" HEAD -- defaults/operators.yaml)
required=false
if [[ -n "$plugin_changes" ]]; then
    required=true
elif [[ -n "$operator_defaults_change" ]]; then
    compare_dir=$(mktemp -d)
    trap 'rm -r -- "$compare_dir"' EXIT
    git show "$CLAIR_IMPORT_BASE_SHA:defaults/operators.yaml" > "$compare_dir/before"
    git show HEAD:defaults/operators.yaml > "$compare_dir/after"

    # Use the existing CI image for its PyYAML dependency. Pass only the
    # public defaults through stdin, with no checkout or credentials mounted.
    jq -n --rawfile before "$compare_dir/before" --rawfile after "$compare_dir/after" \
        '{before: $before, after: $after}' > "$compare_dir/versions.json"
    required=$(podman run --rm --network=none -i quay.io/edge-infrastructure/enclave-lab-ci:latest \
        python -c "$(<src/enclave_ci/enclave_ci/compare_quay_version.py)" < "$compare_dir/versions.json")
fi

if [[ "$required" != true && "$required" != false ]]; then
    echo 'Invalid Clair import decision.' >&2
    exit 1
fi
printf 'required=%s\n' "$required" >> "$GITHUB_OUTPUT"
