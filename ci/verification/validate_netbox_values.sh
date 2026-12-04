#!/bin/bash
# Validate NetBox Helm overlays against the pinned chart.
#
# Checks: vendored chart-values.schema.json matches the pulled chart schema;
# helm template with files/values.yaml then defaults netboxChartValues succeeds.
#
# Requires: helm, python3 (PyYAML). Network egress to the chart repo required.

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

# shellcheck source=ci/lib/output.sh
source "${ENCLAVE_DIR}/ci/lib/output.sh"

cd "${ENCLAVE_DIR}"

PLUGIN_YAML="plugins/netbox/plugin.yaml"
DEFAULTS_YAML="plugins/netbox/defaults.yaml"
VALUES_FILE="plugins/netbox/files/values.yaml"
VENDORED_SCHEMA="plugins/netbox/schemas/chart-values.schema.json"

for tool in helm python3; do
    if ! command -v "${tool}" >/dev/null 2>&1; then
        error "Required tool not found on PATH: ${tool}"
        exit 1
    fi
done

read_yaml_path() {
    python3 -c "import yaml; d=yaml.safe_load(open('$1')); print($2)"
}

CHART_NAME="$(read_yaml_path "${PLUGIN_YAML}" "d['helm'][0]['chart']")"
CHART_REPO="$(read_yaml_path "${PLUGIN_YAML}" "d['helm'][0]['repo']")"
CHART_VERSION="$(read_yaml_path "${PLUGIN_YAML}" "d['helm'][0]['version']")"
RELEASE_NAME="$(read_yaml_path "${PLUGIN_YAML}" "d['helm'][0]['release']")"

if [ -z "${CHART_NAME}" ] || [ -z "${CHART_REPO}" ] || [ -z "${CHART_VERSION}" ]; then
    error "Could not resolve chart from ${PLUGIN_YAML}"
    exit 1
fi

info "Chart:   ${CHART_NAME}"
info "Repo:    ${CHART_REPO}"
info "Version: ${CHART_VERSION}"

if [ ! -f "${VENDORED_SCHEMA}" ]; then
    error "Missing vendored schema: ${VENDORED_SCHEMA}"
    exit 1
fi

if [ ! -f "${VALUES_FILE}" ]; then
    error "Missing values file: ${VALUES_FILE}"
    exit 1
fi

WORK_DIR="$(mktemp -d)"
cleanup() { rm -rf "${WORK_DIR}"; }
trap cleanup EXIT

info "Pulling chart to ${WORK_DIR} ..."
if ! helm pull "${CHART_NAME}" \
    --repo "${CHART_REPO}" \
    --version "${CHART_VERSION}" \
    --destination "${WORK_DIR}" \
    --untar; then
    error "Failed to pull chart ${CHART_NAME} version ${CHART_VERSION}"
    exit 1
fi

CHART_DIR="${WORK_DIR}/${CHART_NAME}"
if [ ! -f "${CHART_DIR}/Chart.yaml" ]; then
    error "Pulled chart not found at ${CHART_DIR}"
    exit 1
fi

if [ ! -f "${CHART_DIR}/values.schema.json" ]; then
    error "Chart ${CHART_NAME} ${CHART_VERSION} has no values.schema.json — nothing to validate against"
    exit 1
fi

info "Comparing vendored schema to chart ${CHART_VERSION} values.schema.json ..."
if ! python3 - "${VENDORED_SCHEMA}" "${CHART_DIR}/values.schema.json" <<'PY'
import json, sys

vendored = json.load(open(sys.argv[1]))
upstream = json.load(open(sys.argv[2]))
if vendored != upstream:
    raise SystemExit(
        "Vendored schemas/chart-values.schema.json does not match the "
        "pulled chart values.schema.json — re-vendor when bumping the pin"
    )
print("vendored schema matches chart")
PY
then
    error "Vendored schema drift detected"
    exit 1
fi
success "Vendored schema matches chart ${CHART_VERSION}"

OVERLAY_B="${WORK_DIR}/netbox-chart-values.yaml"
if ! python3 - "${DEFAULTS_YAML}" "${OVERLAY_B}" <<'PY'
import sys, yaml

defaults = yaml.safe_load(open(sys.argv[1]))
values = defaults.get("netboxChartValues")
if values is None:
    raise SystemExit(f"{sys.argv[1]}: missing netboxChartValues")
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    yaml.safe_dump(values, fh, sort_keys=False)
PY
then
    error "Failed to extract netboxChartValues from ${DEFAULTS_YAML}"
    exit 1
fi

info "Validating stacked overlays (valuesFile then netboxChartValues) via helm template ..."
if helm template "${RELEASE_NAME}" "${CHART_DIR}" \
    --namespace netbox \
    -f "${VALUES_FILE}" \
    -f "${OVERLAY_B}" >/dev/null; then
    success "Stacked NetBox values validated against chart ${CHART_VERSION}"
else
    error "helm template / schema validation failed for stacked NetBox overlays"
    exit 1
fi
