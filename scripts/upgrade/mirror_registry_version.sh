# shellcheck shell=bash
# Helpers telling whether the mirror registry still needs the migration from
# mirror-registry 1.x to 2.x. Meant to be sourced.

# Directory holding the state and backups of an unfinished migration.
mirror_registry_migration_state_dir() {
    echo "${1:?workingDir}/mirror-registry-1x-migration"
}

# mirror-registry 1.x runs its own PostgreSQL unit, which reads the password from the
# pgdb_pass secret. The unit file stays in place while the services are stopped.
mirror_registry_is_1x() {
    local unit="${HOME}/.config/systemd/user/quay-postgres.service"
    [ -f "${unit}" ] && grep -q -- '--secret=pgdb_pass' "${unit}"
}

# Succeeds when mirror-registry 1.x is installed or a migration is unfinished.
mirror_registry_needs_migration() {
    mirror_registry_is_1x || [ -d "$(mirror_registry_migration_state_dir "${1:?workingDir}")" ]
}
