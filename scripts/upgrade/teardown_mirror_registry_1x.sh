#!/usr/bin/env bash
# Removes a mirror-registry 1.x installation so that 2.x can be installed from scratch.
#
# The Quay root CA, TLS certificate and key are kept in <workingDir>/quay-ca-preserved and
# the root CA is restored under <workingDir>/data/quay-rootCA.
#
# The installation is classified from the host state, not from the mirror-registry binary:
#   - none: no quay-app unit, container or quay-config directory; nothing is done.
#   - 2.x:  <workingDir>/data/.pg-migration-done exists, or the quay-postgres container
#           was started with POSTGRESQL_MAX_CONNECTIONS; nothing is done.
#   - 1.x:  running quay-app and quay-postgres containers, quay-postgres runs the bundled
#           rhel8/postgresql image without POSTGRESQL_MAX_CONNECTIONS, and none of the 2.x
#           signals is present; the registry is removed.
# Any other state is ambiguous and the script fails without changing anything, so the
# script is safe to re-run.
#
# Usage: teardown_mirror_registry_1x.sh <workingDir>

set -euo pipefail

_ts() { date +'%Y-%m-%dT%H:%M:%S'; }
info()  { echo "$(_ts) INFO     $1"; }
error() { echo "$(_ts) ERROR    $1"; }

workingDir="${1:?Usage: $0 <workingDir>}"
dataDir="${workingDir}/data"
preservedDir="${workingDir}/quay-ca-preserved"
pgMarker="${dataDir}/.pg-migration-done"
quayAppUnit="${HOME}/.config/systemd/user/quay-app.service"

# shellcheck disable=SC2155
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
export DBUS_SESSION_BUS_ADDRESS="unix:path=${XDG_RUNTIME_DIR}/bus"

container_running() {
    [ "$(podman container inspect --format '{{.State.Running}}' "$1" 2>/dev/null)" = "true" ]
}

# Prints "present" or "absent" for environment variable $2 of container $1, or "unknown"
# when the container cannot be inspected.
container_env_state() {
    local env
    if ! env="$(podman container inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$1" 2>/dev/null)"; then
        echo unknown
    elif grep -q "^$2=" <<< "${env}"; then
        echo present
    else
        echo absent
    fi
}

if [ ! -e "${quayAppUnit}" ] && ! podman container exists quay-app \
        && [ ! -d "${dataDir}/quay-config" ]; then
    info "No mirror-registry installation found, nothing to do"
    exit 0
fi

pgImage="$(podman container inspect --format '{{.ImageName}}' quay-postgres 2>/dev/null || true)"

info "Detected state: pg-migration marker=$([ -e "${pgMarker}" ] && echo present || echo absent)"
info "Detected state: quay-app running=$(container_running quay-app && echo yes || echo no)"
info "Detected state: quay-postgres running=$(container_running quay-postgres && echo yes || echo no), image=${pgImage:-none}"

if [ -e "${pgMarker}" ]; then
    info "mirror-registry 2.x detected, nothing to do"
    exit 0
fi

pgMaxConnections="$(container_env_state quay-postgres POSTGRESQL_MAX_CONNECTIONS)"
info "Detected state: quay-postgres POSTGRESQL_MAX_CONNECTIONS=${pgMaxConnections}"
case "${pgMaxConnections}" in
    present)
        info "mirror-registry 2.x detected, nothing to do"
        exit 0
        ;;
    unknown)
        error "Cannot inspect the quay-postgres container, refusing to continue"
        error "Make sure the quay-pod, quay-postgres and quay-app services are running and re-run"
        exit 1
        ;;
esac

if ! container_running quay-app \
        || ! container_running quay-postgres \
        || [[ "${pgImage}" != */rhel8/postgresql-* ]]; then
    error "mirror-registry installation is neither a recognizable 1.x nor 2.x, refusing to continue"
    error "Make sure the quay-pod, quay-postgres and quay-app services are running and re-run"
    exit 1
fi

info "mirror-registry 1.x detected, removing it so 2.x can be installed"

# Source path of each file to preserve, keyed by its name in the preserved directory.
declare -A preservedFiles=(
    [rootCA.pem]="${dataDir}/quay-rootCA/rootCA.pem"
    [rootCA.key]="${dataDir}/quay-rootCA/rootCA.key"
    [ssl.cert]="${dataDir}/quay-config/ssl.cert"
    [ssl.key]="${dataDir}/quay-config/ssl.key"
)

for name in "${!preservedFiles[@]}"; do
    if [ ! -s "${preservedFiles[${name}]}" ]; then
        error "Missing ${preservedFiles[${name}]}, refusing to remove mirror-registry 1.x"
        exit 1
    fi
done
if ! openssl x509 -checkend 0 -noout -in "${preservedFiles[ssl.cert]}" >/dev/null; then
    error "Quay certificate ${preservedFiles[ssl.cert]} is expired, refusing to remove mirror-registry 1.x"
    exit 1
fi

info "Preserving Quay certificates in ${preservedDir}"
tmpDir="$(mktemp -d "${workingDir}/.quay-ca-preserved.XXXXXX")"
for name in "${!preservedFiles[@]}"; do
    cp -p -- "${preservedFiles[${name}]}" "${tmpDir}/${name}"
done
chmod 0700 "${tmpDir}"
if [ -e "${preservedDir}" ]; then
    backupDir="${preservedDir}.$(date +%Y%m%d_%H%M%S)"
    info "Moving existing ${preservedDir} to ${backupDir}"
    mv -- "${preservedDir}" "${backupDir}"
fi
mv -- "${tmpDir}" "${preservedDir}"

info "Uninstalling mirror-registry 1.x"
"${workingDir}/bin/mirror-registry" uninstall --quayRoot "${dataDir}" --autoApprove -v

info "Removing Quay leftovers"
for unit in quay-app quay-redis quay-postgres quay-pod; do
    systemctl --user stop "${unit}.service" 2>/dev/null || true
    systemctl --user disable "${unit}.service" 2>/dev/null || true
    rm -f "${HOME}/.config/systemd/user/${unit}.service"
done
systemctl --user daemon-reload || true
podman rm -f quay-app quay-redis quay-postgres || true
podman pod rm -f quay-pod || true
podman volume rm -f quay-storage pg-storage || true
podman secret rm -i pgdb_pass redis_pass quay-pg-pass || true

info "Restoring Quay root CA in ${dataDir}/quay-rootCA"
mkdir -p "${dataDir}/quay-rootCA"
cp -p -- "${preservedDir}/rootCA.pem" "${preservedDir}/rootCA.key" "${dataDir}/quay-rootCA/"

info "mirror-registry 1.x removed"
