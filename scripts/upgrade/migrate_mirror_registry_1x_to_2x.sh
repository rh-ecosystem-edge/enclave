#!/usr/bin/env bash
# Migrates a mirror-registry 1.x installation (Quay 3.8 on PostgreSQL 10) to mirror-registry
# 2.x on PostgreSQL 16, keeping every repository, tag and blob and the TLS certificates.
#
#   1. Saves a baseline (database counts, certificate checksums, units, config) and a full
#      dump of the 1.x database, and test-restores the dump into a throwaway PostgreSQL 16.
#   2. Runs the official `mirror-registry upgrade`, which keeps the Quay config, certificates
#      and blob storage and moves Quay to SQLite.
#   3. Starts PostgreSQL 16, restores the 1.x dump, points Quay to it, runs Quay's schema
#      migrations and sets the worker counts.
#   4. Checks the database counts and certificates against the baseline and writes the
#      completion marker.
#
# The state and backups live in <workingDir>/mirror-registry-1x-migration. If the script
# fails after the official upgrade, running it again resumes from there. Once finished, the
# directory is renamed to <workingDir>/mirror-registry-1x-backup-<timestamp>.
#
# Usage, from the Enclave checkout: ./scripts/upgrade/migrate_mirror_registry_1x_to_2x.sh

set -euo pipefail
export TZ=UTC0

cd "$(dirname "$(readlink -f "$0")")/../.."
# shellcheck source=scripts/upgrade/mirror_registry_version.sh
source ./scripts/upgrade/mirror_registry_version.sh

global_vars=config/global.yaml
getValue(){
    python -c 'import sys, yaml, json; print(json.dumps(yaml.safe_load(sys.stdin)))' < "${global_vars}" \
        | jq -r "$1"
}

workingDir=$(getValue .workingDir)
quayUser=$(getValue .quayUser)
quayPassword=$(getValue .quayPassword)
# Variables files the PostgreSQL settings and unit are rendered from, as in the playbooks.
ansibleVars=(-e @defaults/mirror_registry.yaml -e "@${global_vars}")
stateDir=$(mirror_registry_migration_state_dir "${workingDir}")
dataDir="${workingDir}/data"
quayConfig="${dataDir}/quay-config/config.yaml"
quayCA="${dataDir}/quay-rootCA/rootCA.pem"
unitDir="${HOME}/.config/systemd/user"
lck=~/.lck-rh-lz
log="${workingDir}/logs/$(date +%Y%m%d_%H%M%S)-mirror-registry-migration"

# shellcheck disable=SC2155
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"

info()  { echo "$(date +'%Y-%m-%dT%H:%M:%S') INFO     $*"; }
fail()  { echo "$(date +'%Y-%m-%dT%H:%M:%S') ERROR    $*"; exit 1; }
phase() { echo; info "===== $* ====="; }

if ! mirror_registry_needs_migration "${workingDir}"; then
    info "mirror-registry is already on 2.x, nothing to do"
    exit 0
fi

if [ -e "${lck}" ]; then
    fail "Existing lock ${lck} found (sync.sh running?), exiting"
fi
touch "${lck}"
trap 'rm -f "${lck}"' EXIT

mkdir -p "$(dirname "${log}")"
exec > >(tee -a "${log}") 2>&1
info "Log: ${log}"

quayHostname=$(awk '/^SERVER_HOSTNAME:/ {print $2}' "${quayConfig}" | tr -d "\"'")
[ -n "${quayHostname}" ] || fail "SERVER_HOSTNAME not found in ${quayConfig}"
info "Quay: ${quayHostname}, state directory: ${stateDir}"

wait_for_quay() {
    local _
    for _ in $(seq 1 60); do
        curl -sf --cacert "${quayCA}" "https://${quayHostname}/health/instance" >/dev/null && return 0
        sleep 10
    done
    fail "Quay health endpoint did not respond after 10 minutes"
}

wait_for_pg() {
    local container="$1" _
    for _ in $(seq 1 60); do
        podman exec "${container}" pg_isready -d "${PG_DATABASE}" >/dev/null 2>&1 && return 0
        sleep 5
    done
    fail "PostgreSQL in ${container} did not accept connections after 5 minutes"
}

# Row counts of the Quay tables describing mirrored content and access.
db_counts() {
    podman exec -i "$1" psql -d "${PG_DATABASE}" -At -F ' ' <<'SQL'
SELECT 'alembic_version', version_num FROM alembic_version;
SELECT 'users', count(*) FROM "user" WHERE NOT organization AND NOT robot;
SELECT 'organizations', count(*) FROM "user" WHERE organization;
SELECT 'robots', count(*) FROM "user" WHERE robot;
SELECT 'repositories', count(*) FROM repository;
SELECT 'tags_active', count(*) FROM tag WHERE lifetime_end_ms IS NULL AND NOT hidden;
SELECT 'tags_all', count(*) FROM tag;
SELECT 'manifests', count(*) FROM manifest;
SELECT 'manifest_blobs', count(*) FROM manifestblob;
SELECT 'image_storage', count(*) FROM imagestorage;
SELECT 'image_storage_bytes', coalesce(sum(image_size), 0) FROM imagestorage;
SQL
}

# Restores the 1.x dump into the (empty) Quay database of a PostgreSQL 16 container. The
# public schema and the extensions already exist there; objects get owned by the Quay user.
restore_dump() {
    local container="$1"
    podman exec "${container}" psql -d "${PG_DATABASE}" -c 'CREATE EXTENSION IF NOT EXISTS pg_trgm;'
    podman cp "${stateDir}/quay-1x.dump" "${container}:/tmp/quay-1x.dump"
    podman exec "${container}" sh -c \
        "pg_restore -l /tmp/quay-1x.dump | grep -vE ' EXTENSION | SCHEMA - public | SCHEMA public ' > /tmp/restore.list"
    podman exec "${container}" pg_restore --no-owner --no-privileges --role="${PG_USER}" \
        --exit-on-error -L /tmp/restore.list -d "${PG_DATABASE}" /tmp/quay-1x.dump
    podman exec "${container}" rm -f /tmp/quay-1x.dump /tmp/restore.list
}

# Renders the PostgreSQL 16 and Quay worker settings from defaults/mirror_registry.yaml into
# pg-settings.json (without the password) and loads them.
load_pg_settings() {
    local settings="${stateDir}/pg-settings.json" content
    content="{{ {'image': quayPgImage, 'volume': quayPgVolume, 'secret': quayPgSecretName,
        'database': quayPgDatabase, 'user': quayPgUser,
        'password_is_quay_password': quayPgPassword == quayPassword,
        'conn_max_connections': quayDbConnArgs.max_connections,
        'conn_stale_timeout': quayDbConnArgs.stale_timeout,
        'workers_web': quayWorkerCountWeb, 'workers_registry': quayWorkerCountRegistry,
        'workers_secscan': quayWorkerCountSecscan} | to_nice_json }}"
    mkdir -p "${stateDir}"
    ansible localhost -c local -i localhost, "${ansibleVars[@]}" -m ansible.builtin.copy \
        -a "$(jq -nc --arg dest "${settings}" --arg content "${content}" \
            '{dest: $dest, mode: "0644", content: $content}')" >/dev/null
    [ "$(jq -r .password_is_quay_password "${settings}")" = "true" ] \
        || fail "quayPgPassword differs from quayPassword, which this script doesn't support"
    PG_IMAGE=$(jq -r .image "${settings}")
    PG_VOLUME=$(jq -r .volume "${settings}")
    PG_SECRET=$(jq -r .secret "${settings}")
    PG_DATABASE=$(jq -r .database "${settings}")
    PG_USER=$(jq -r .user "${settings}")
    DB_CONN_MAX_CONNECTIONS=$(jq -r .conn_max_connections "${settings}")
    DB_CONN_STALE_TIMEOUT=$(jq -r .conn_stale_timeout "${settings}")
    WORKER_COUNT_WEB=$(jq -r .workers_web "${settings}")
    WORKER_COUNT_REGISTRY=$(jq -r .workers_registry "${settings}")
    WORKER_COUNT_SECSCAN=$(jq -r .workers_secscan "${settings}")
    info "PostgreSQL settings: $(jq -c 'del(.password_is_quay_password)' "${settings}")"
}

counts_match_baseline() {
    if ! diff "${stateDir}/baseline-db.txt" "$1"; then
        fail "Database counts in $1 differ from the baseline"
    fi
}

if [ ! -f "${stateDir}/upgraded" ]; then
    if ! mirror_registry_is_1x; then
        fail "The official upgrade did not complete and mirror-registry 1.x is gone. Check ${stateDir} and the log before going on."
    fi

    phase "A. Environment and mirror-registry 2.x binary"
    bash -e ./setup_ansible.sh
    load_pg_settings
    ANSIBLE_LOG_PATH="${log}" ansible-playbook playbooks/01-prepare.yaml -e fresh=false --tags download-control-binaries
    "${workingDir}/bin/mirror-registry" --version 2>/dev/null | grep -qE 'version v?2\.' \
        || fail "${workingDir}/bin/mirror-registry is not mirror-registry 2.x"

    phase "B. Baseline"
    mkdir -p "${stateDir}/units-1x"
    db_counts quay-postgres > "${stateDir}/baseline-db.txt"
    cat "${stateDir}/baseline-db.txt"
    sha256sum "${dataDir}/quay-rootCA/rootCA.pem" "${dataDir}/quay-config/ssl.cert" \
        "${dataDir}/quay-config/ssl.key" > "${stateDir}/certs.sha256"
    cp -p "${unitDir}"/quay-*.service "${stateDir}/units-1x/"
    cp -p "${quayConfig}" "${stateDir}/config-1x.yaml"

    phase "C. Dump of the 1.x database"
    systemctl --user stop quay-app.service
    podman exec quay-postgres pg_dump -Fc -d "${PG_DATABASE}" -f /tmp/quay-1x.dump
    podman cp quay-postgres:/tmp/quay-1x.dump "${stateDir}/quay-1x.dump"
    podman exec quay-postgres rm -f /tmp/quay-1x.dump
    systemctl --user start quay-app.service
    wait_for_quay
    ls -la "${stateDir}/quay-1x.dump"

    phase "D. Test restore into a throwaway PostgreSQL 16"
    podman pull --authfile "${workingDir}/config/pull-secret.json" "${PG_IMAGE}"
    podman rm -f quay-pg16-restore-test >/dev/null 2>&1 || true
    podman run -d --rm --name quay-pg16-restore-test \
        -e POSTGRESQL_USER="${PG_USER}" -e POSTGRESQL_PASSWORD=restore-test \
        -e POSTGRESQL_DATABASE="${PG_DATABASE}" "${PG_IMAGE}" >/dev/null
    wait_for_pg quay-pg16-restore-test
    restore_dump quay-pg16-restore-test
    db_counts quay-pg16-restore-test > "${stateDir}/restore-test-db.txt"
    podman stop quay-pg16-restore-test >/dev/null
    counts_match_baseline "${stateDir}/restore-test-db.txt"
    info "Test restore matches the baseline"

    phase "E. Official mirror-registry upgrade"
    (cd "${workingDir}/bin" && ./mirror-registry upgrade --quayRoot "${dataDir}" \
        --quayHostname "${quayHostname}" -v)
    grep -q '^DB_URI: sqlite' "${quayConfig}" || fail "Quay is not on SQLite after the upgrade"
    grep -q ':/sqlite' "${unitDir}/quay-app.service" || fail "quay-app.service is not the 2.x unit"
    touch "${stateDir}/upgraded"
else
    info "Official upgrade already done, resuming"
    load_pg_settings
fi

if [ ! -f "${stateDir}/pg16" ]; then
    phase "F. PostgreSQL 16"
    systemctl --user stop quay-postgres.service 2>/dev/null || true
    # The first complete export is the 1.x PostgreSQL data; a volume found on a re-run after
    # that is a new PostgreSQL 16 one from the failed attempt, recreated below. The export is
    # renamed only once it succeeds, so an interrupted one is redone instead of trusted.
    if [ ! -f "${stateDir}/pg-storage-pg10.tar" ] && podman volume exists "${PG_VOLUME}"; then
        podman volume export "${PG_VOLUME}" -o "${stateDir}/pg-storage-pg10.tar.partial"
        mv -- "${stateDir}/pg-storage-pg10.tar.partial" "${stateDir}/pg-storage-pg10.tar"
    fi
    podman volume rm -f "${PG_VOLUME}"
    printf '%s' "${quayPassword}" | podman secret create --replace "${PG_SECRET}" -
    podman pull --authfile "${workingDir}/config/pull-secret.json" "${PG_IMAGE}"
    ansible localhost -c local -i localhost, "${ansibleVars[@]}" -m ansible.builtin.template \
        -a "src=templates/quay-postgres.service.j2 dest=${unitDir}/quay-postgres.service mode=0600" >/dev/null
    systemctl --user daemon-reload
    systemctl --user enable --now quay-postgres.service
    wait_for_pg quay-postgres
    touch "${stateDir}/pg16"
else
    systemctl --user start quay-postgres.service
    wait_for_pg quay-postgres
fi

phase "G. Restore of the 1.x dump into PostgreSQL 16"
systemctl --user stop quay-app.service
podman exec -i quay-postgres psql -d postgres -v ON_ERROR_STOP=1 -v owner="${PG_USER}" <<SQL
DROP DATABASE IF EXISTS ${PG_DATABASE} WITH (FORCE);
CREATE DATABASE ${PG_DATABASE} OWNER :"owner";
SQL
restore_dump quay-postgres
db_counts quay-postgres > "${stateDir}/restored-db.txt"
counts_match_baseline "${stateDir}/restored-db.txt"
info "Restored database matches the baseline"

phase "H. Quay configuration"
QUAY_DB_USER="${PG_USER}" QUAY_DB_PASSWORD="${quayPassword}" python3 -I - "${quayConfig}" \
    "${PG_DATABASE}" "${DB_CONN_MAX_CONNECTIONS}" "${DB_CONN_STALE_TIMEOUT}" <<'EOF'
import os, re, sys, urllib.parse
path, database, max_connections, stale_timeout = sys.argv[1:5]
q = lambda v: urllib.parse.quote(v, safe="")
s = open(path).read()
uri = f"DB_URI: postgresql://{q(os.environ['QUAY_DB_USER'])}:{q(os.environ['QUAY_DB_PASSWORD'])}@localhost/{database}"
s, n = re.subn(r"^DB_URI:.*$", lambda _: uri, s, flags=re.M)
assert n == 1, "DB_URI not found"
begin = "# BEGIN ANSIBLE MANAGED BLOCK - DB_CONNECTION_ARGS"
end = "# END ANSIBLE MANAGED BLOCK - DB_CONNECTION_ARGS"
block = (f"{begin}\nDB_CONNECTION_ARGS:\n  max_connections: {max_connections}\n"
         f"  stale_timeout: {stale_timeout}\n{end}\n")
s = re.sub(rf"^{re.escape(begin)}\n.*?^{re.escape(end)}\n?", "", s, flags=re.M | re.S)
s = s.rstrip("\n") + "\n" + block
open(path, "w").write(s)
EOF
grep -q '^DB_URI: postgresql://' "${quayConfig}" || fail "DB_URI was not updated"

phase "I. Quay schema migrations"
quayImage=$(grep -oE 'registry\.redhat\.io/quay/quay-rhel8:[^ ]+' "${unitDir}/quay-app.service")
info "Quay image: ${quayImage}"
podman run --rm --name quay-migrate --pod=quay-pod \
    -v "${dataDir}/quay-config:/quay-registry/conf/stack:Z" \
    -v sqlite-storage:/sqlite:Z,U \
    -v quay-storage:/datastorage:Z \
    -e PYTHONUSERBASE_SITE_PACKAGE=/opt/app-root/lib/python3.12/site-packages \
    "${quayImage}" migrate head

phase "J. Quay unit"
unit="${unitDir}/quay-app.service"
sed -i 's#\(quay-rhel8:[^ ]*\) registry-nomigrate#\1 registry#' "${unit}"
sed -i '/-e WORKER_COUNT_UNSUPPORTED_MINIMUM=/d' "${unit}"
sed -i "s#^\(\s*\)-e WORKER_COUNT=1 \\\\#\1-e WORKER_COUNT_WEB=${WORKER_COUNT_WEB} \\\\\n\1-e WORKER_COUNT_REGISTRY=${WORKER_COUNT_REGISTRY} \\\\\n\1-e WORKER_COUNT_SECSCAN=${WORKER_COUNT_SECSCAN} \\\\#" "${unit}"
grep -q "WORKER_COUNT_WEB=${WORKER_COUNT_WEB}" "${unit}" || fail "Worker counts were not set in ${unit}"
systemctl --user daemon-reload
systemctl --user restart quay-app.service
wait_for_quay

phase "K. Verification"
db_counts quay-postgres > "${stateDir}/migrated-db.txt"
cat "${stateDir}/migrated-db.txt"
if ! diff <(grep -v '^alembic_version ' "${stateDir}/baseline-db.txt") \
        <(grep -v '^alembic_version ' "${stateDir}/migrated-db.txt"); then
    fail "Database counts differ from the baseline after the schema migrations"
fi
if [ "$(grep '^alembic_version ' "${stateDir}/baseline-db.txt")" = \
        "$(grep '^alembic_version ' "${stateDir}/migrated-db.txt")" ]; then
    fail "The Quay schema version did not change"
fi
sha256sum -c "${stateDir}/certs.sha256" || fail "Quay certificates changed"
# Credentials go through a curl config on stdin, not the command line.
curlUser="${quayUser}:${quayPassword}"
curlUser=${curlUser//\\/\\\\}
curlUser=${curlUser//\"/\\\"}
authCode=$(curl -s --cacert "${quayCA}" -o /dev/null -w '%{http_code}' -K - \
    "https://${quayHostname}/v2/auth?service=${quayHostname}" <<< "user = \"${curlUser}\"")
[ "${authCode}" = "200" ] || fail "Registry login failed (HTTP ${authCode})"
info "Database counts, certificates and registry login verified"

printf 'mirror-registry migrated to PostgreSQL (KCS 7140667)\n' > "${dataDir}/.pg-migration-done"
backupDir="${workingDir}/mirror-registry-1x-backup-$(date +%Y%m%d_%H%M%S)"
mv -- "${stateDir}" "${backupDir}"
info "mirror-registry migrated to 2.x on PostgreSQL 16"
info "Backups (1.x dump, PostgreSQL 10 volume, 1.x units and config): ${backupDir}"
info "Remove them once sync.sh and upgrade.sh have completed"
