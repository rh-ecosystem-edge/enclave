#!/bin/bash
# Identity of an Enclave checkout
#
# checkout_identity prints the checkout's .version file, else its HEAD commit
# when the directory is the top level of its git repository. Inherited git
# repository-location variables are ignored. Best effort: prints "unknown" when
# neither can be read.
#
# Usage:
#   source "${ENCLAVE_DIR}/ci/lib/identity.sh"
#   identity=$(checkout_identity "$ENCLAVE_DIR")
checkout_identity() {
    local dir="$1" identity=""
    if [ -s "${dir}/.version" ]; then
        identity=$(tr -d '[:space:]' 2>/dev/null < "${dir}/.version") || identity=""
    fi
    if [ -z "${identity}" ]; then
        identity=$(
            unset GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR GIT_CONFIG \
                GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_DIR GIT_GRAFT_FILE \
                GIT_IMPLICIT_WORK_TREE GIT_INDEX_FILE GIT_NO_REPLACE_OBJECTS \
                GIT_OBJECT_DIRECTORY GIT_PREFIX GIT_REPLACE_REF_BASE \
                GIT_SHALLOW_FILE GIT_WORK_TREE
            top=$(git -C "${dir}" rev-parse --show-toplevel 2>/dev/null) || exit 1
            [ "$(cd "${top}" && pwd -P)" = "$(cd "${dir}" && pwd -P)" ] || exit 1
            git -C "${dir}" rev-parse HEAD 2>/dev/null
        ) || identity=""
    fi
    printf '%s\n' "${identity:-unknown}"
}
