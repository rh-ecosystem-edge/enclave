#!/bin/bash
# OSAC CLI post-install smoke test (runs on the Landing Zone).
#
# Complements plugins/osac/tasks/post-validate.yaml (which checks pod/replica
# health via the Kubernetes API) with a true end-to-end check: it exercises the
# fulfillment API through its OpenShift route using the osac CLI, proving that
# the route, TLS, Keycloak-backed authz and the gRPC service all work together.
#
# Sections (each printed under a "===== N. Title =====" banner in the log):
#   1. Debug info — dump cluster and OSAC namespace state up front.
#   2. Deployment health checks — gate on core deployments, the AAP gateway, the
#      AAP controller API contract, the operators' OSAC_AAP_URL, and the
#      osac-controller token issuer/audience contract OpenBao requires.
#   3. Setup & login — resolve the route, extract the osac CLI from the deployed
#      image, read the controller credentials, and log in.
#   4. API read checks — confirm identity and perform read calls end-to-end.
#   5. Tenant provisioning — create a Tenant CR, wait for the operator to mark it
#      Ready, verify the chart-managed metering reader's Kafka access, then tear
#      it down (creates/deletes cluster resources; for the ephemeral e2e cluster).
#   6. Configured metering readers — probe every metering reader configured for
#      the install (the KafkaUsers the chart creates for osacMetering.readers,
#      discovered by label) with the same authorization check.
#
# Must run on the Landing Zone, where oc is on PATH and KUBECONFIG points at the
# managed cluster. No external network access is required: the CLI comes from the
# already-deployed image. It does require a fulfillment-service image that bakes
# in the osac CLI (see the upstream "bake the osac CLI into the fulfillment-service
# image" change); older images that predate it will fail the extraction step.
#
# Every command is traced (set -x) so the exact steps appear in the log;
# credentials (client secrets, Kafka passwords) are excluded from the trace.
#
# Environment variables:
#   OSAC_NAMESPACE       Namespace of the OSAC deployment (default: osac)
#   OSAC_CHART_VERSION   Deployed OSAC chart version, reported for traceability
#                        (optional; the CLI is taken from the deployed image)
#   KEYCLOAK_NAMESPACE   Namespace of the Keycloak deployment (default: keycloak)
#   OSAC_KEYCLOAK_REALM  OSAC Keycloak realm name (default: osac)
#   OSAC_KAFKA_NAMESPACE Namespace of the OSAC Kafka cluster (default: osac-kafka)
#   OSAC_METERING_READER_NAME  Name of the chart-managed metering reader
#                        KafkaUser/Secret (default: enclave-smoke-reader);
#                        other configured readers are probed too (step 6)
#   OSAC_CONTROLLER_IDENTITY  Expected controller identity reported by whoami
#                        (default: service-account-osac-controller)

set -euo pipefail

# Detect Enclave repository root
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
ENCLAVE_DIR="$(cd -- "${SCRIPT_DIR}/../.." &>/dev/null && pwd)"

# Source shared logging utilities
source "${ENCLAVE_DIR}/ci/lib/output.sh"

NS="${OSAC_NAMESPACE:-osac}"
# Deployment whose image carries the version-matched osac CLI, and the path the
# CLI is baked to inside that image.
SRC_DEPLOYMENT="fulfillment-grpc-server"
IMAGE_CLI_PATH="/usr/local/bin/osac"

# Isolate CLI config/cache/binary in a temp dir so the smoke test leaves no
# state behind (secrets go to OSAC_CONFIG, never the user keyring).
WORK="$(mktemp -d)"
# Track a /etc/hosts entry added by this run so cleanup can remove exactly it
# (leaving any pre-existing entry untouched).
HOSTS_ENTRY=""
# Track resources created by the tenant provisioning test so cleanup removes
# them even if the run aborts partway (empty until that step creates them).
# TENANT_SC_ORIG holds the StorageClass's original osac.openshift.io/tenant label
# value so cleanup restores it (empty means the label was absent -> remove it).
TENANT_NAME=""
TENANT_SC=""
TENANT_SC_ORIG=""
cleanup() {
    rm -rf "${WORK}"
    if [ -n "${HOSTS_ENTRY}" ]; then
        # Remove exactly the line this run appended, escaping regex metachars so
        # the pattern matches the literal entry (edit in place to keep perms).
        _hosts_re="$(printf '%s' "${HOSTS_ENTRY}" | sed 's/[][\\.^$*/]/\\&/g')"
        sudo sed -i "/^${_hosts_re}$/d" /etc/hosts 2>/dev/null || true
    fi
    if [ -n "${TENANT_NAME}" ]; then
        oc delete tenant "${TENANT_NAME}" -n "${NS}" --ignore-not-found --wait=false >/dev/null 2>&1 || true
        oc delete namespace "${TENANT_NAME}" --ignore-not-found --wait=false >/dev/null 2>&1 || true
    fi
    if [ -n "${TENANT_SC}" ]; then
        if [ -n "${TENANT_SC_ORIG}" ]; then
            oc label storageclass "${TENANT_SC}" "osac.openshift.io/tenant=${TENANT_SC_ORIG}" --overwrite >/dev/null 2>&1 || true
        else
            oc label storageclass "${TENANT_SC}" osac.openshift.io/tenant- >/dev/null 2>&1 || true
        fi
    fi
}
trap cleanup EXIT

export OSAC_CONFIG="${WORK}/config"
export OSAC_CACHE="${WORK}/cache"
mkdir -p "${OSAC_CONFIG}" "${OSAC_CACHE}"

OSAC_BIN="${WORK}/osac"
OSAC_CA_BUNDLE="${WORK}/ca-bundle.pem"

# Build one local trust bundle for every HTTPS route check. The OSAC namespace
# bundle trusts cert-manager-issued routes; the router CA trusts edge-terminated
# routes that use the cluster ingress certificate.
prepare_ca_bundle() {
    oc -n "${NS}" get configmap ca-bundle \
        -o jsonpath='{.data.bundle\.pem}' > "${OSAC_CA_BUNDLE}"
    # The Secret stores data base64-encoded; decode it to PEM before appending.
    if oc -n openshift-ingress-operator get secret router-ca \
            -o jsonpath='{.data.tls\.crt}' 2>/dev/null | base64 -d > "${WORK}/router-ca.pem" \
            && [ -s "${WORK}/router-ca.pem" ]; then
        printf '\n' >> "${OSAC_CA_BUNDLE}"
        cat "${WORK}/router-ca.pem" >> "${OSAC_CA_BUNDLE}"
    else
        rm -f "${WORK}/router-ca.pem"
    fi
    if [ ! -s "${OSAC_CA_BUNDLE}" ]; then
        error "could not build the OSAC CA bundle"
        return 1
    fi
}

# Run a read-only `osac get <object>` call, failing on any error. `osac get`
# exits 0 even for an unknown object type (printing "There is no object named
# ..."), so also fail on that marker; an empty-but-valid object is fine.
read_call() {
    local object="$1" out
    info "Performing read call (get ${object})"
    if ! out="$("${OSAC_BIN}" get "${object}" 2>&1)"; then
        error "osac get ${object} failed:"
        printf '%s\n' "${out}" >&2
        return 1
    fi
    printf '%s\n' "${out}"
    if printf '%s\n' "${out}" | grep -qi 'there is no object named'; then
        error "osac get ${object}: unknown object type (CLI returned no such object)"
        return 1
    fi
}

# Core deployments that must be fully rolled out for the API to work. Other
# deployments may be optional or scaled to zero, so they are not gated.
CORE_DEPLOYMENTS="fulfillment-grpc-server fulfillment-rest-gateway fulfillment-controller fulfillment-ingress-proxy osac-operator"

# Fail if any core deployment's current revision is not fully rolled out. Uses
# oc rollout status rather than comparing availableReplicas to spec.replicas: a
# stalled rolling update can keep the old replica available while the new one is
# not ready, which the replica count alone would pass.
assert_deployments_available() {
    local dep rc=0
    for dep in ${CORE_DEPLOYMENTS}; do
        if ! oc -n "${NS}" get deploy "${dep}" >/dev/null 2>&1; then
            error "core deployment ${dep} not found in namespace ${NS}"
            rc=1
            continue
        fi
        if oc -n "${NS}" rollout status "deployment/${dep}" --timeout=5m; then
            info "deployment ${dep} rolled out"
        else
            error "core deployment ${dep} did not complete rollout"
            rc=1
        fi
    done
    return "${rc}"
}

# Check the OSAC UI and metering resources that the post-deploy smoke test must
# cover. The UI check proves its Route answers /health; the metering checks prove
# its Deployment is available and its Strimzi KafkaUser is Ready.
check_ui_and_metering() {
    local ui_route ui_ip ui_code metering_ready
    ui_route="$(oc -n "${NS}" get route osac-ui -o jsonpath='{.spec.host}' 2>/dev/null)"
    ui_ip="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${ui_route}" ] || [ -z "${ui_ip}" ]; then
        error "OSAC UI route or ingress IP not found in namespace ${NS}"
        return 1
    fi
    # The UI route uses the cluster-wide ingress certificate. Connected CI may
    # configure that certificate from an external CA that is not published in
    # the OSAC trust-manager bundle, so validate the endpoint response without
    # duplicating the deployment's ingress trust configuration here.
    ui_code="$(curl -skS --connect-timeout 10 --max-time 30 \
        --resolve "${ui_route}:443:${ui_ip}" \
        -o /dev/null -w '%{http_code}' "https://${ui_route}/health" 2>/dev/null)"
    if [ "${ui_code}" != "200" ]; then
        error "OSAC UI health check failed: GET /health returned HTTP ${ui_code:-<none>}"
        return 1
    fi
    info "OSAC UI route answers /health"

    if ! oc -n "${NS}" rollout status deployment/osac-metering --timeout=5m; then
        error "OSAC metering deployment did not complete rollout"
        return 1
    fi
    info "OSAC metering deployment rolled out"

    metering_ready="$(oc -n "${OSAC_KAFKA_NAMESPACE:-osac-kafka}" get kafkauser osac-metering \
        -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null)"
    if [ "${metering_ready}" != "True" ]; then
        error "OSAC metering KafkaUser is not Ready"
        return 1
    fi
    info "OSAC metering KafkaUser is Ready"
    return 0
}

# Verify AAP is accessible per the osac-installer "Accessing AAP" docs: resolve
# its route, read the admin password, and make an authenticated request as admin.
# Tracing is disabled from route resolution on so neither the password nor the
# route host reaches an xtrace, and messages stay generic for the same reason.
check_aap_access() {
    local aap_name aap_route ip pw code ping ping_meta ping_code ping_ctype
    local ping_ok="" xtrace=""
    aap_name="$(oc -n "${NS}" get ansibleautomationplatform \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
    if [ -z "${aap_name}" ]; then
        error "no AnsibleAutomationPlatform resource found in namespace ${NS}"
        return 1
    fi
    case $- in *x*) xtrace=1; set +x ;; esac
    aap_route="$(oc -n "${NS}" get route "${aap_name}" \
        -o jsonpath='{.spec.host}' 2>/dev/null)"
    ip="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${aap_route}" ] || [ -z "${ip}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "AAP route or ingress IP not found in namespace ${NS}"
        return 1
    fi
    pw="$(oc -n "${NS}" get secret osac-aap-admin-password \
        -o jsonpath='{.data.password}' 2>/dev/null | base64 -d)"
    if [ -z "${pw}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not read osac-aap-admin-password secret in namespace ${NS}"
        return 1
    fi
    code="$(curl -skS -u "admin:${pw}" --resolve "${aap_route}:443:${ip}" \
        -o /dev/null -w '%{http_code}' \
        "https://${aap_route}/api/gateway/v1/me/" 2>/dev/null)"
    # The controller API base must answer JSON at /api/controller/v2/ping/;
    # the gateway root serves HTML there, which misreports templates as missing.
    # The last line carries status and content-type; the rest is the body.
    ping="$(curl -skS --resolve "${aap_route}:443:${ip}" \
        -w '\n%{http_code} %{content_type}' \
        "https://${aap_route}/api/controller/v2/ping/" 2>/dev/null)"
    ping_meta="${ping##*$'\n'}"
    read -r ping_code ping_ctype <<< "${ping_meta}"
    # Media types are case-insensitive.
    ping_ctype="$(printf '%s' "${ping_ctype}" | tr '[:upper:]' '[:lower:]')"
    # Same contract as the deploy preflight: a JSON object with a non-empty
    # string version.
    if printf '%s' "${ping%$'\n'*}" | python3 -c '
import json, sys
d = json.load(sys.stdin)
v = d.get("version") if isinstance(d, dict) else None
sys.exit(0 if isinstance(v, str) and v else 1)' 2>/dev/null; then
        ping_ok=1
    fi
    [ -n "${xtrace}" ] && set -x
    if [ "${code}" != "200" ]; then
        error "AAP admin access failed: GET /api/gateway/v1/me/ returned HTTP ${code:-<none>}"
        return 1
    fi
    info "AAP accessible as admin"
    case "${ping_code}:${ping_ctype}:${ping_ok}" in
        # application/json with optional parameters only (not application/jsonp).
        200:application/json:1 | 200:application/json\;*:1)
            info "AAP controller API reachable (/api/controller/v2/ping/)" ;;
        *)
            error "AAP controller API contract failed: /api/controller/v2/ping/ returned HTTP ${ping_code:-<none>} with content-type '${ping_ctype:-<none>}' (expected 200 application/json with a non-empty version)"
            return 1 ;;
    esac
    return 0
}

# Every OSAC operator must receive the AAP controller API base (ending in
# /api/controller) derived from the AAP route, not the gateway root or another
# host: the operator client appends /v2, so a wrong value queries the AAP UI or a
# different controller and misreports job templates as missing.
check_operator_aap_url() {
    local aap_name route expected rows name entry url count=0 bad=0 xtrace=""
    aap_name="$(oc -n "${NS}" get ansibleautomationplatform \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
    # Trace off so the route host and operator URLs stay out of xtrace.
    case $- in *x*) xtrace=1; set +x ;; *) xtrace="" ;; esac
    route="$(oc -n "${NS}" get route "${aap_name}" \
        -o jsonpath='{.spec.host}' 2>/dev/null)"
    if [ -z "${route}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not resolve AAP route in namespace ${NS}"
        return 1
    fi
    expected="https://${route}/api/controller"
    # Emit "<deploy>\tOSAC_AAP_URL=<value>" when the manager container declares the
    # var (keeping the key so a declared-but-empty value is distinguishable from an
    # absent one), or "<deploy>\t" when it does not.
    rows="$(oc -n "${NS}" get deploy -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{range .spec.template.spec.containers[?(@.name=="manager")].env[?(@.name=="OSAC_AAP_URL")]}{.name}{"="}{.value}{end}{"\n"}{end}' 2>/dev/null)"
    while IFS=$'\t' read -r name entry; do
        [ -z "${entry}" ] && continue  # OSAC_AAP_URL absent in the manager container
        url="${entry#OSAC_AAP_URL=}"   # declared value, possibly empty
        count=$((count + 1))
        if [ "${url%/}" = "${expected}" ]; then
            info "operator ${name}: OSAC_AAP_URL ok"
        else
            error "operator ${name}: OSAC_AAP_URL does not match the expected AAP controller API base"
            bad=$((bad + 1))
        fi
    done <<EOF
${rows}
EOF
    [ -n "${xtrace}" ] && set -x
    if [ "${count}" -eq 0 ]; then
        error "no OSAC operator Deployment declares OSAC_AAP_URL in its manager container (namespace ${NS})"
        return 1
    fi
    [ "${bad}" -eq 0 ] || return 1
    info "all ${count} OSAC operator(s) point at the expected AAP controller API base"
    return 0
}

# Best-effort debug: print the osac Keycloak realm user count (a realm with zero
# users points at broken user provisioning, e.g. OSAC-2504). Uses curl --resolve
# so it needs no /etc/hosts change. Tracing is disabled around the admin secret
# and token so neither reaches an xtrace, then restored to the caller's setting.
dump_realm_user_count() {
    local kc_ns kc_route kc_ip kc_user kc_pass token count xtrace=""
    kc_ns="${KEYCLOAK_NAMESPACE:-keycloak}"
    kc_route="$(oc -n "${kc_ns}" get route -o jsonpath='{.items[0].spec.host}' 2>/dev/null)"
    kc_ip="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${kc_route}" ] || [ -z "${kc_ip}" ]; then
        info "keycloak route/ingress IP not found; skipping realm user count"
        return 0
    fi
    case $- in *x*) xtrace=1; set +x ;; esac
    kc_user="$(oc -n "${kc_ns}" get secret keycloak-initial-admin \
        -o jsonpath='{.data.username}' 2>/dev/null | base64 -d)"
    kc_pass="$(oc -n "${kc_ns}" get secret keycloak-initial-admin \
        -o jsonpath='{.data.password}' 2>/dev/null | base64 -d)"
    token="$(curl -sS --cacert "${OSAC_CA_BUNDLE}" --resolve "${kc_route}:443:${kc_ip}" \
        "https://${kc_route}/realms/master/protocol/openid-connect/token" \
        -d grant_type=password -d client_id=admin-cli \
        -d "username=${kc_user}" --data-urlencode "password=${kc_pass}" \
        | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
    if [ -n "${token}" ]; then
        count="$(curl -sS --cacert "${OSAC_CA_BUNDLE}" --resolve "${kc_route}:443:${kc_ip}" \
            -H "Authorization: Bearer ${token}" \
            "https://${kc_route}/admin/realms/${OSAC_KEYCLOAK_REALM:-osac}/users/count" 2>/dev/null)"
        info "osac realm user count: ${count:-<unavailable>}"
    else
        info "could not obtain keycloak admin token; skipping realm user count"
    fi
    [ -n "${xtrace}" ] && set -x
    return 0
}

# Check osac-controller token has the osac realm iss and osac-api aud (OpenBao needs both).
check_controller_token_contract() {
    local kc_ns kc_route kc_ip realm issuer cid secret token \
        payload iss iss_ok aud_ok xtrace=""
    # Tracing stays off until the token, payload and issuer host are no longer used.
    case $- in *x*) xtrace=1; set +x ;; esac
    kc_ns="${KEYCLOAK_NAMESPACE:-keycloak}"
    realm="${OSAC_KEYCLOAK_REALM:-osac}"
    kc_route="$(oc -n "${kc_ns}" get route -o jsonpath='{.items[0].spec.host}' 2>/dev/null)"
    kc_ip="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${kc_route}" ] || [ -z "${kc_ip}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "keycloak route/ingress IP not found; cannot validate controller token contract"
        return 1
    fi
    issuer="https://${kc_route}/realms/${realm}"
    cid="$(oc -n "${NS}" get secret fulfillment-controller-credentials \
        -o jsonpath='{.data.client-id}' 2>/dev/null | base64 -d)"
    secret="$(oc -n "${NS}" get secret fulfillment-controller-credentials \
        -o jsonpath='{.data.client-secret}' 2>/dev/null | base64 -d)"
    if [ -z "${cid}" ] || [ -z "${secret}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not read fulfillment-controller-credentials in namespace ${NS}"
        return 1
    fi
    token="$(curl -sS --cacert "${OSAC_CA_BUNDLE}" --connect-timeout 10 --max-time 30 \
        --resolve "${kc_route}:443:${kc_ip}" \
        "${issuer}/protocol/openid-connect/token" \
        -d grant_type=client_credentials -d "client_id=${cid}" \
        --data-urlencode "client_secret=${secret}" \
        | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
    if [ -z "${token}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not obtain an osac-controller token"
        return 1
    fi
    # Decode JWT payload: base64url -> padded base64.
    payload="$(printf '%s' "${token}" | cut -d. -f2 | tr '_-' '/+')"
    case $(( ${#payload} % 4 )) in 2) payload="${payload}==" ;; 3) payload="${payload}=" ;; esac
    payload="$(printf '%s' "${payload}" | base64 -d 2>/dev/null)"
    if [ -z "${payload}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not decode the osac-controller token payload"
        return 1
    fi
    iss="$(printf '%s' "${payload}" | sed -n 's/.*"iss":"\([^"]*\)".*/\1/p')"
    iss_ok=0
    [ "${iss}" = "${issuer}" ] && iss_ok=1
    # aud may be a string or an array.
    aud_ok=0
    printf '%s' "${payload}" | grep -Eq '"aud":("osac-api"|\[[^]]*"osac-api")' && aud_ok=1
    [ -n "${xtrace}" ] && set -x
    if [ "${iss_ok}" != 1 ]; then
        error "controller token issuer is not the '${realm}' realm issuer"
        return 1
    fi
    info "controller token issuer matches realm '${realm}'"
    if [ "${aud_ok}" != 1 ]; then
        error "controller token audience does not include 'osac-api' (OpenBao bound_audiences check would fail)"
        return 1
    fi
    info "controller token audience includes 'osac-api'"
    return 0
}

# Prove a metering reader can reach Kafka over SASL/SSL and is authorized on
# heartbeat topics — the permission an outside billing reader needs. A reader
# KafkaUser's credentials are written to a same-named Secret in the Kafka
# namespace by Strimzi once the user reconciles; the Secret holds only
# `password` and `sasl.jaas.config` (the SCRAM username is the KafkaUser name,
# there is no `username` key). A bare smoke tenant produces no heartbeat
# messages (heartbeats are usage deltas for tenants with events, and the
# per-tenant topic is only created once metering sees the tenant's fulfillment
# event topic), so there is nothing to consume here. Instead, probe a
# guaranteed-absent heartbeat topic: with the chart's prefix Describe ACL the
# request is authorized and the broker reports UNKNOWN_TOPIC_OR_PARTITION;
# without it the broker reports TOPIC_AUTHORIZATION_FAILED. Credentials and
# the CA are copied into a broker pod; neither is printed or traced.
probe_metering_reader() {
    local reader_name="$1"
    local kafka_ns broker_pod probe_topic output xtrace="" user pass secret_err
    kafka_ns="${OSAC_KAFKA_NAMESPACE:-osac-kafka}"
    broker_pod="$(oc -n "${kafka_ns}" get pods -l strimzi.io/name=osac-kafka-kafka \
        -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
    if [ -z "${broker_pod}" ]; then
        error "no Kafka broker pod found in namespace ${kafka_ns}"
        return 1
    fi

    # The chart owns the reader's ACLs and Secret; use them instead of the
    # producer-only osac-metering KafkaUser so this exercises the same
    # SCRAM/TLS path an outside billing reader would use.
    user="${reader_name}"
    case $- in *x*) xtrace=1; set +x ;; esac
    secret_err="${WORK}/reader-secret.err"
    for _ in $(seq 1 60); do
        pass="$(oc -n "${kafka_ns}" get secret "${reader_name}" \
            -o jsonpath='{.data.password}' 2>"${secret_err}" | base64 -d)"
        [ -n "${pass}" ] && break
        sleep 2
    done
    if [ -z "${pass}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "metering reader Secret ${reader_name} was not readable in namespace ${kafka_ns} after 2 minutes"
        if [ -s "${secret_err}" ]; then
            sed 's/^/  /' "${secret_err}" >&2
        fi
        return 1
    fi
    rm -f "${secret_err}"
    oc -n "${kafka_ns}" get configmap ca-bundle \
        -o jsonpath='{.data.bundle\.pem}' > "${WORK}/kafka-ca.pem"
    cat > "${WORK}/consumer.properties" <<EOF
security.protocol=SASL_SSL
sasl.mechanism=SCRAM-SHA-512
sasl.jaas.config=org.apache.kafka.common.security.scram.ScramLoginModule required username="${user}" password="${pass}";
ssl.truststore.type=PEM
ssl.truststore.location=/tmp/kafka-ca.pem
EOF
    oc cp "${WORK}/consumer.properties" "${kafka_ns}/${broker_pod}:/tmp/consumer.properties" >/dev/null
    oc cp "${WORK}/kafka-ca.pem" "${kafka_ns}/${broker_pod}:/tmp/kafka-ca.pem" >/dev/null
    [ -n "${xtrace}" ] && set -x

    # Probe a guaranteed-absent heartbeat topic. allow.auto.create.topics=false
    # stops the consumer trying to auto-create the topic (the reader has no
    # Create ACL by design); the broker then reports UNKNOWN_TOPIC_OR_PARTITION
    # for an authorized reader.
    probe_topic="osac.metering.heartbeat.acl-probe-$$-${RANDOM}"
    info "Probing metering reader ${reader_name} access to ${probe_topic}"
    output="$(oc -n "${kafka_ns}" exec "${broker_pod}" -- \
        /opt/kafka/bin/kafka-console-consumer.sh \
        --bootstrap-server "osac-kafka-kafka-bootstrap.${kafka_ns}.svc:9093" \
        --topic "${probe_topic}" \
        --group "${reader_name}" \
        --from-beginning \
        --max-messages 1 \
        --timeout-ms 15000 \
        --command-property allow.auto.create.topics=false \
        --command-config /tmp/consumer.properties 2>&1)" || true
    oc -n "${kafka_ns}" exec "${broker_pod}" -- \
        rm -f /tmp/consumer.properties /tmp/kafka-ca.pem >/dev/null 2>&1 || true

    if printf '%s\n' "${output}" | grep -q 'TOPIC_AUTHORIZATION_FAILED'; then
        error "metering reader ${reader_name} is not authorized on heartbeat topics (TOPIC_AUTHORIZATION_FAILED)"
        printf '%s\n' "${output}" >&2
        return 1
    fi
    if ! printf '%s\n' "${output}" | grep -q 'UNKNOWN_TOPIC_OR_PARTITION'; then
        error "metering reader ${reader_name} broker probe failed:"
        printf '%s\n' "${output}" >&2
        return 1
    fi
    info "metering reader ${reader_name} can query heartbeat topics over SCRAM/TLS"
    return 0
}

# Probe the metering reader used by the tenant provisioning test: the
# chart-managed reader, which is also created in connected installs.
check_metering_reader() {
    local name="${OSAC_METERING_READER_NAME:-enclave-smoke-reader}"
    probe_metering_reader "${name}"
}

# Probe every metering reader configured for this install. Configured readers
# are the KafkaUsers the chart creates for osacMetering.readers; they carry an
# app.kubernetes.io/component=metering-reader label, which is how this finds
# them without needing the Landing Zone config file. The chart-managed reader
# probed inside the tenant test is skipped here to avoid probing it twice.
check_configured_metering_readers() {
    local kafka_ns smoke_reader names name probed=0
    kafka_ns="${OSAC_KAFKA_NAMESPACE:-osac-kafka}"
    smoke_reader="${OSAC_METERING_READER_NAME:-enclave-smoke-reader}"
    if ! names="$(oc -n "${kafka_ns}" get kafkausers \
        -l app.kubernetes.io/component=metering-reader \
        -o jsonpath='{.items[*].metadata.name}' 2>"${WORK}/kafkausers.err")"; then
        error "could not list metering reader KafkaUsers in namespace ${kafka_ns}"
        if [ -s "${WORK}/kafkausers.err" ]; then
            sed 's/^/  /' "${WORK}/kafkausers.err" >&2
        fi
        return 1
    fi
    if [ -z "${names}" ]; then
        info "No configured metering readers found; skipping (only the chart-managed reader exists)"
        return 0
    fi
    for name in ${names}; do
        if [ "${name}" = "${smoke_reader}" ]; then
            info "Skipping ${name}: already probed in the tenant test"
            continue
        fi
        if ! probe_metering_reader "${name}"; then
            return 1
        fi
        probed=$((probed + 1))
    done
    info "Configured metering readers probed: ${probed}"
    return 0
}

# Verify the OSAC UI proxy can exchange its backend service-client credentials
# for a token. This is the same client_credentials flow the UI uses at startup for
# authenticated gRPC reflection. The check also verifies the osac-api audience that
# the fulfillment service expects.
check_ui_backend_token_exchange() {
    local kc_ns kc_route kc_ip realm issuer cid secret token payload aud_ok xtrace=""
    case $- in *x*) xtrace=1; set +x ;; esac
    kc_ns="${KEYCLOAK_NAMESPACE:-keycloak}"
    realm="${OSAC_KEYCLOAK_REALM:-osac}"
    kc_route="$(oc -n "${kc_ns}" get route -o jsonpath='{.items[0].spec.host}' 2>/dev/null)"
    kc_ip="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${kc_route}" ] || [ -z "${kc_ip}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "keycloak route/ingress IP not found; cannot validate UI backend token exchange"
        return 1
    fi
    issuer="https://${kc_route}/realms/${realm}"
    cid="$(oc -n "${NS}" get secret osac-ui-backend-credentials \
        -o jsonpath='{.data.client-id}' 2>/dev/null | base64 -d)"
    secret="$(oc -n "${NS}" get secret osac-ui-backend-credentials \
        -o jsonpath='{.data.client-secret}' 2>/dev/null | base64 -d)"
    if [ -z "${cid}" ] || [ -z "${secret}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not read osac-ui-backend-credentials in namespace ${NS}"
        return 1
    fi
    token="$(curl -sS --cacert "${OSAC_CA_BUNDLE}" --connect-timeout 10 --max-time 30 \
        --resolve "${kc_route}:443:${kc_ip}" \
        "${issuer}/protocol/openid-connect/token" \
        -d grant_type=client_credentials -d "client_id=${cid}" \
        --data-urlencode "client_secret=${secret}" \
        | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
    if [ -z "${token}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not obtain an osac-ui-backend token"
        return 1
    fi
    payload="$(printf '%s' "${token}" | cut -d. -f2 | tr '_-' '/+')"
    case $(( ${#payload} % 4 )) in 2) payload="${payload}==" ;; 3) payload="${payload}=" ;; esac
    payload="$(printf '%s' "${payload}" | base64 -d 2>/dev/null)"
    if [ -z "${payload}" ]; then
        [ -n "${xtrace}" ] && set -x
        error "could not decode the osac-ui-backend token payload"
        return 1
    fi
    aud_ok=0
    printf '%s' "${payload}" | grep -Eq '"aud":("osac-api"|\[[^]]*"osac-api")' && aud_ok=1
    [ -n "${xtrace}" ] && set -x
    if [ "${aud_ok}" != 1 ]; then
        error "osac-ui-backend token audience does not include 'osac-api'"
        return 1
    fi
    info "osac-ui-backend token exchange succeeded with the osac-api audience"
    return 0
}

# Exercise tenant provisioning through the operator: create a namespace and a
# Tenant CR (with a StorageClass labeled for it), wait for the operator to mark
# it Ready, then tear everything down. Creates and deletes cluster-scoped
# resources, so it is meant for the ephemeral e2e cluster. Cleanup runs on exit
# via the trap as well, so a mid-run failure never leaves resources behind.
run_tenant_test() {
    TENANT_NAME="osac-smoke-$$"
    TENANT_SC="$(oc get storageclass -o jsonpath='{.items[?(@.metadata.annotations.storageclass\.kubernetes\.io/is-default-class=="true")].metadata.name}' 2>/dev/null)"
    [ -z "${TENANT_SC}" ] && TENANT_SC="$(oc get storageclass -o jsonpath='{.items[0].metadata.name}' 2>/dev/null)"
    if [ -z "${TENANT_SC}" ]; then
        error "no StorageClass found; cannot run tenant provisioning test"
        return 1
    fi
    # Remember any existing tenant label so cleanup restores it instead of
    # clobbering a real tenant association on the borrowed StorageClass.
    TENANT_SC_ORIG="$(oc get storageclass "${TENANT_SC}" -o jsonpath='{.metadata.labels.osac\.openshift\.io/tenant}' 2>/dev/null)"
    info "Creating namespace ${TENANT_NAME} and labeling StorageClass ${TENANT_SC}"
    oc create namespace "${TENANT_NAME}"
    oc label storageclass "${TENANT_SC}" "osac.openshift.io/tenant=${TENANT_NAME}" --overwrite
    info "Applying Tenant CR ${TENANT_NAME}"
    oc apply -f - <<YAML
apiVersion: osac.openshift.io/v1alpha1
kind: Tenant
metadata:
  name: ${TENANT_NAME}
  namespace: ${NS}
spec: {}
YAML
    # Allow 5m: on a freshly deployed cluster the operator provisions the tenant
    # via AAP job templates, whose first reconcile routinely exceeds 60s.
    info "Waiting for tenant ${TENANT_NAME} to become Ready"
    if ! oc wait --for=jsonpath='{.status.phase}'=Ready \
            "tenant/${TENANT_NAME}" -n "${NS}" --timeout=300s; then
        error "tenant ${TENANT_NAME} did not reach Ready"
        oc get tenant "${TENANT_NAME}" -n "${NS}" -o yaml 2>&1 | tail -n 30 || true
        return 1
    fi
    info "Tenant ${TENANT_NAME} is Ready; checking the metering reader"
    if ! check_metering_reader; then
        return 1
    fi
    info "Tenant ${TENANT_NAME} is Ready; tearing it down"
    oc delete tenant "${TENANT_NAME}" -n "${NS}" --ignore-not-found --wait=false
    oc delete namespace "${TENANT_NAME}" --ignore-not-found --wait=false
    if [ -n "${TENANT_SC_ORIG}" ]; then
        oc label storageclass "${TENANT_SC}" "osac.openshift.io/tenant=${TENANT_SC_ORIG}" --overwrite 2>/dev/null || true
    else
        oc label storageclass "${TENANT_SC}" osac.openshift.io/tenant- 2>/dev/null || true
    fi
    TENANT_NAME=""
    TENANT_SC=""
    TENANT_SC_ORIG=""
    return 0
}

# Trace every command from here on (setup boilerplate above is skipped).
set -x

prepare_ca_bundle

# General debug info. Dump cluster/namespace state up front so the CI log always
# has deployment context, even if a later step fails. Best-effort: each command
# may fail without aborting the smoke test (set -e is active).
info "===== 1. Debug info (namespace ${NS}) ====="
info "--- oc version ---"
oc version 2>&1 || true
info "--- nodes ---"
oc get nodes 2>&1 || true
info "--- pods ---"
oc -n "${NS}" get pods -o wide 2>&1 || true
info "--- deploy / statefulset / svc / route / certificate ---"
oc -n "${NS}" get deploy,statefulset,svc,route,certificate 2>&1 || true
info "--- keycloak namespace (${KEYCLOAK_NAMESPACE:-keycloak}) ---"
oc -n "${KEYCLOAK_NAMESPACE:-keycloak}" get keycloak,pods,route 2>&1 || true
info "--- osac realm user count ---"
dump_realm_user_count
info "--- recent events (last 30) ---"
oc -n "${NS}" get events --sort-by=.lastTimestamp 2>&1 | tail -n 30 || true
info "--- not-ready pods: describe & logs ---"
# Pods whose ready count != desired and are not Completed (ImagePullBackOff,
# CrashLoopBackOff, Pending, Error, ...). Empty output means all pods are ready.
_not_ready="$(oc -n "${NS}" get pods --no-headers 2>/dev/null \
    | awk '{split($2, a, "/"); if (a[1] != a[2] && $3 != "Completed") print $1}')"
if [ -z "${_not_ready}" ]; then
    info "(all pods ready)"
else
    for _pod in ${_not_ready}; do
        info "--- describe pod/${_pod} (last 40 lines) ---"
        oc -n "${NS}" describe pod "${_pod}" 2>&1 | tail -n 40 || true
        info "--- logs pod/${_pod} (current, last 50) ---"
        oc -n "${NS}" logs "${_pod}" --all-containers --tail=50 2>&1 || true
        info "--- logs pod/${_pod} (previous, last 50) ---"
        oc -n "${NS}" logs "${_pod}" --all-containers --previous --tail=50 2>&1 || true
    done
fi

info "===== 2. Deployment health checks ====="
# Gate on core deployments being fully rolled out before doing anything else, so
# a partial deployment fails here with a clear message rather than as a login error.
info "Checking core deployment availability"
if ! assert_deployments_available; then
    error "One or more core OSAC deployments are not available; aborting smoke test."
    exit 1
fi

info "Checking OSAC UI and metering"
if ! check_ui_and_metering; then
    error "OSAC UI or metering check failed; aborting smoke test."
    exit 1
fi

info "Checking osac-ui-backend token exchange"
if ! check_ui_backend_token_exchange; then
    error "osac-ui-backend token exchange failed; aborting smoke test."
    exit 1
fi

# Verify AAP (an OSAC fulfillment dependency) is accessible as admin.
info "Checking AAP access"
if ! check_aap_access; then
    error "AAP is not accessible; aborting smoke test."
    exit 1
fi

# Verify each OSAC operator points at the AAP controller API base.
info "Checking OSAC operator AAP controller URL"
if ! check_operator_aap_url; then
    error "OSAC operator AAP URL check failed; aborting smoke test."
    exit 1
fi

info "Checking osac-controller token issuer/audience contract"
if ! check_controller_token_contract; then
    error "osac-controller token contract check failed; aborting smoke test."
    exit 1
fi

info "===== 3. Setup & login ====="
# Resolve the fulfillment-api route.
info "Reading fulfillment-api route from namespace ${NS}"
ROUTE="$(oc -n "${NS}" get route fulfillment-api -o jsonpath='{.spec.host}')"
if [ -z "${ROUTE}" ]; then
    error "Could not resolve fulfillment-api route host in namespace ${NS}"
    exit 1
fi

if ! getent hosts "${ROUTE}" >/dev/null 2>&1; then
    # dnsmasq does not resolve dynamically created routes; point the route at the
    # ingress VIP, reusing the IP the plugin already registered for its other
    # app routes (keycloak/aap) in /etc/hosts.
    INGRESS_IP="$(awk '/[[:space:]].*\.apps\./ {print $1; exit}' /etc/hosts)"
    if [ -z "${INGRESS_IP}" ]; then
        error "${ROUTE} does not resolve and no ingress VIP found in /etc/hosts"
        exit 1
    fi
    info "Adding /etc/hosts entry: ${INGRESS_IP} ${ROUTE}"
    HOSTS_ENTRY="${INGRESS_IP} ${ROUTE}"
    echo "${HOSTS_ENTRY}" | sudo tee -a /etc/hosts >/dev/null
fi

ENDPOINT="https://${ROUTE}"
info "Fulfillment API endpoint: ${ENDPOINT}"

# Extract the version-matched osac CLI from the deployed image.
[ -n "${OSAC_CHART_VERSION:-}" ] && info "OSAC chart version: ${OSAC_CHART_VERSION}"
info "Locating deployed fulfillment-service image"
# Use the immutable digest a running pod actually runs
# (containerStatuses[].imageID) rather than the deployment's (possibly mutable)
# image tag, so the extracted CLI is exactly version-matched to the running
# service. Fail if no running pod exposes a repo@digest imageID.
CONTAINER="$(oc -n "${NS}" get deploy "${SRC_DEPLOYMENT}" \
    -o jsonpath='{.spec.template.spec.containers[0].name}')"
SELECTOR="$(oc -n "${NS}" get deploy "${SRC_DEPLOYMENT}" \
    -o go-template='{{range $k, $v := .spec.selector.matchLabels}}{{$k}}={{$v}},{{end}}')"
SELECTOR="${SELECTOR%,}"
if [ -z "${SELECTOR}" ]; then
    error "Could not determine pod selector for deployment ${SRC_DEPLOYMENT} in namespace ${NS}"
    exit 1
fi
IMAGE_ID="$(oc -n "${NS}" get pods -l "${SELECTOR}" \
    --field-selector=status.phase=Running \
    -o jsonpath="{.items[0].status.containerStatuses[?(@.name=='${CONTAINER}')].imageID}")"
IMAGE="${IMAGE_ID#docker-pullable://}"
case "${IMAGE}" in
    *@sha256:*) ;;  # full repo@digest ref, as expected
    *)
        error "Could not determine the image digest for container ${CONTAINER} in deployment ${SRC_DEPLOYMENT} (namespace ${NS})"
        error "No Running pod with a repo@sha256 imageID was found."
        exit 1
        ;;
esac
info "Deployed image: ${IMAGE}"

info "Extracting osac CLI (${IMAGE_CLI_PATH}) from image"
# oc image extract pulls only the requested path; --confirm allows extracting
# into the non-empty work dir. The extracted file is not executable by default.
if ! oc image extract "${IMAGE}" --path "${IMAGE_CLI_PATH}:${WORK}" --confirm; then
    error "Failed to pull/extract from ${IMAGE} (image not reachable from here?)"
    exit 1
fi
# oc image extract treats a missing path as success (it extracts nothing), so an
# empty/absent binary means the CLI is not present in this image.
if [ ! -s "${OSAC_BIN}" ]; then
    error "osac CLI not found at ${IMAGE_CLI_PATH} in ${IMAGE}"
    error "The deployed fulfillment-service image likely predates the baked-in osac CLI."
    exit 1
fi
chmod +x "${OSAC_BIN}"

# Report the exact binary version that will run (helps correlate CLI behaviour
# with a specific build in CI logs).
CLI_VERSION_OUT="$("${OSAC_BIN}" version 2>/dev/null | head -n1)"
info "osac CLI: ${CLI_VERSION_OUT:-unknown (version subcommand unavailable)}"

# Read controller OAuth credentials. client-id is not sensitive; the client
# secret is read and used with tracing disabled so it never appears in an xtrace
# (set -x would otherwise print both the secret's assignment and its expansion in
# the login command).
info "Reading controller credentials from namespace ${NS}"
CLIENT_ID="$(oc -n "${NS}" get secret fulfillment-controller-credentials \
    -o jsonpath='{.data.client-id}' | base64 -d)"

set +x
CLIENT_SECRET="$(oc -n "${NS}" get secret fulfillment-controller-credentials \
    -o jsonpath='{.data.client-secret}' | base64 -d)"
if [ -z "${CLIENT_ID}" ] || [ -z "${CLIENT_SECRET}" ]; then
    error "Missing client-id/client-secret in fulfillment-controller-credentials secret"
    exit 1
fi

# Log in via the OAuth credentials flow. The CLI's own stdout/stderr is left
# to stream so its error message surfaces directly in the log on failure. Tracing
# is off here, so echo the login command manually with the secret redacted.
info "Logging in to ${ENDPOINT} (OAuth credentials flow, client ${CLIENT_ID})"
echo "+ osac login --insecure --flow credentials --client-id ${CLIENT_ID} --client-secret <redacted> ${ENDPOINT}"
if ! "${OSAC_BIN}" login --insecure --flow credentials \
        --client-id "${CLIENT_ID}" --client-secret "${CLIENT_SECRET}" \
        "${ENDPOINT}"; then
    error "osac login failed against ${ENDPOINT} (client ${CLIENT_ID})"
    error "Check the fulfillment-ingress-proxy/grpc-server pods, the route, and Keycloak availability."
    exit 1
fi
# Re-enable tracing now that the secret is no longer in play.
set -x
info "Login succeeded"

info "===== 4. API read checks ====="
# Confirm identity.
info "Verifying identity (whoami)"
if ! WHOAMI_OUT="$("${OSAC_BIN}" whoami 2>&1)"; then
    error "osac whoami failed:"
    printf '%s\n' "${WHOAMI_OUT}" >&2
    exit 1
fi
printf '%s\n' "${WHOAMI_OUT}"
# "Logged in as: <identity>" / "Roles: <roles>" — surface them in the summary.
IDENTITY="$(printf '%s\n' "${WHOAMI_OUT}" | sed -n 's/^Logged in as:[[:space:]]*//p')"
ROLES="$(printf '%s\n' "${WHOAMI_OUT}" | sed -n 's/^Roles:[[:space:]]*//p')"

# Assert the login mapped to the expected controller identity with a role set;
# a wrong or empty identity means the credentials/authz mapping is broken.
EXPECTED_IDENTITY="${OSAC_CONTROLLER_IDENTITY:-service-account-osac-controller}"
if [ "${IDENTITY}" != "${EXPECTED_IDENTITY}" ]; then
    error "Unexpected identity from whoami: got '${IDENTITY:-<empty>}', expected '${EXPECTED_IDENTITY}'"
    exit 1
fi
if [ -z "${ROLES}" ]; then
    error "whoami returned no roles for identity ${IDENTITY}"
    exit 1
fi

# Perform a read call that exercises authz end-to-end.
info "Performing read call (get clusters)"
if ! CLUSTERS_OUT="$("${OSAC_BIN}" get clusters 2>&1)"; then
    error "osac get clusters failed:"
    printf '%s\n' "${CLUSTERS_OUT}" >&2
    exit 1
fi
printf '%s\n' "${CLUSTERS_OUT}"
# The CLI prints a "no objects" notice on an empty inventory; otherwise it prints
# a header row plus one line per cluster. Count data rows for a helpful summary.
if printf '%s\n' "${CLUSTERS_OUT}" | grep -qi 'no objects matching'; then
    CLUSTER_COUNT=0
else
    CLUSTER_COUNT="$(printf '%s\n' "${CLUSTERS_OUT}" | grep -cvE '^[[:space:]]*$|^(NAME|ID)[[:space:]]')"
fi

# Exercise additional read paths across core object types.
for _obj in \
    clustertemplates clustercatalogitems clusterversions \
    tenants projects projectmemberships users roles rolebindings identityproviders; do
    read_call "${_obj}"
done

info "===== 5. Tenant provisioning (create/teardown) ====="
if ! run_tenant_test; then
    error "Tenant provisioning test failed."
    exit 1
fi

info "===== 6. Configured metering readers ====="
# Probe the KafkaUsers the chart creates for osacMetering.readers, if any.
if ! check_configured_metering_readers; then
    error "A configured metering reader failed the Kafka authorization probe."
    exit 1
fi

echo
success "OSAC CLI smoke test passed"
info "  Endpoint: ${ENDPOINT}"
[ -n "${OSAC_CHART_VERSION:-}" ] && info "  Chart:    ${OSAC_CHART_VERSION}"
info "  Image:    ${IMAGE}"
info "  CLI:      ${CLI_VERSION_OUT:-<unknown>}"
info "  Identity: ${IDENTITY:-<unknown>}"
info "  Roles:    ${ROLES:-<none>}"
info "  Clusters: ${CLUSTER_COUNT} found"
