#!/bin/bash
#
# Install the RPM prerequisites for the Landing Zone. On RHEL 10 x86_64,
# request exact versions from rpms.lock.yaml only for the packages listed
# in rpms.in.yaml. DNF resolves transitive dependencies against the
# installed system and subscribed repositories.
#
# Stage signed RPMs, verify the checksums of pinned builds, then install
# with live repositories disabled. Reject downgrades and unrelated package
# removals before applying the transaction.
#
# Bootstrap cannot assume Python dependencies or a YAML library are installed.
# The awk readers accept the supported layout of the generated YAML and reject
# unexpected input. Reading the lockfile directly avoids maintaining a second
# manifest for installation.
#
# Repeat --latest-rpm NAME to select the newest build of each named direct
# requirement. Other direct requirements keep their pins for that run.

set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
rpm_dir="$script_dir/../../rpm/landing-zone/rhel10"

log() {
    printf '[Landing Zone RPMs] %s\n' "$*" >&2
}

die() {
    printf 'Error: %s\n' "$*" >&2
    exit 1
}

compare_rpm_versions() {
    local comparison
    comparison=$(RPM_LEFT_EVR="$1" RPM_RIGHT_EVR="$2" \
        rpm --eval '%{lua:print(rpm.vercmp(os.getenv("RPM_LEFT_EVR"), os.getenv("RPM_RIGHT_EVR")))}') ||
        die "cannot compare RPM versions $1 and $2"
    [[ "$comparison" =~ ^-?[0-9]+$ ]] || die 'unexpected RPM version comparison result'
    printf '%s\n' "$comparison"
}

matches_obsolete() {
    local installed_evr=$1 operator=$2 limit=$3 comparison
    [[ -n "$operator" && -n "$limit" ]] || return 0
    # A dependency with no release compares only the epoch and version.
    if [[ "$limit" != *-* ]]; then
        installed_evr=${installed_evr%-*}
    fi
    comparison=$(compare_rpm_versions "$installed_evr" "$limit") ||
        die "cannot check the RPM obsolete for version $limit"
    case "$operator" in
        '<')  (( comparison < 0 )) ;;
        '<=') (( comparison <= 0 )) ;;
        '=')  (( comparison == 0 )) ;;
        '>=') (( comparison >= 0 )) ;;
        '>')  (( comparison > 0 )) ;;
        *) die "unsupported RPM obsolete operator: $operator" ;;
    esac
}

declare -A overrides=()
while (( $# )); do
    case "$1" in
        --latest-rpm)
            [[ ${2:-} =~ ^[[:alnum:]][[:alnum:]_.+-]*$ ]] ||
                die '--latest-rpm requires a package name'
            overrides["$2"]=1
            shift 2
            ;;
        -h|--help)
            printf '%s\n' 'Usage: setup_env.sh [--latest-rpm NAME]...' \
                'Select the latest available build of a direct requirement. Repeat for each package.'
            exit 0
            ;;
        *) die "unknown option: $1" ;;
    esac
done

# shellcheck disable=SC1091
source /etc/os-release
log "Reading direct requirements from $rpm_dir/rpms.in.yaml"
specs=$(awk -f "$script_dir/read-packages.awk" "$rpm_dir/rpms.in.yaml")
mapfile -t requirements <<< "$specs"
log "Direct requirements (${#requirements[@]}): ${requirements[*]}"
if [[ "$ID" == centos && ${#overrides[@]} == 0 ]]; then
    log 'CentOS: installing from enabled repositories without RPM pins'
    exec dnf install -y "${requirements[@]}"
fi
[[ "$ID" == rhel && ${VERSION_ID%%.*} == 10 && $(uname -m) == x86_64 ]] ||
    die 'locked RPM installation requires RHEL 10 x86_64'

log "Reading RHEL 10 x86_64 pins from $rpm_dir/rpms.lock.yaml"
manifest=$(awk -f "$script_dir/read-lock.awk" "$rpm_dir/rpms.lock.yaml")
declare -A pins=() checksums=() matched_specs=()
while IFS=$'\t' read -r name evr arch _repo checksum; do
    for spec in "${requirements[@]}"; do
        # The resolver can use a glob such as podman-5.* for a prerequisite.
        # shellcheck disable=SC2053
        if [[ "$name" == "$spec" || "$name-${evr#*:}.$arch" == $spec ]]; then
            [[ ! ${matched_specs[$spec]+yes} ]] ||
                die "prerequisite matches multiple locked RPMs: $spec"
            matched_specs["$spec"]=1
            pins["$name"]="$name-$evr.$arch"
            checksums["$name"]=$checksum
        fi
    done
done <<< "$manifest"
for spec in "${requirements[@]}"; do
    [[ ${matched_specs[$spec]+yes} ]] || die "required package is missing from the lock: $spec"
done
for name in "${!overrides[@]}"; do
    [[ ${pins[$name]+yes} ]] || die "--latest-rpm requires a direct package name: $name"
done

requested=()
for name in "${!pins[@]}"; do
    if [[ ${overrides[$name]+yes} ]]; then
        requested+=("$name")
        log "Requesting latest available $name (--latest-rpm overrides ${pins[$name]})"
    else
        requested+=("${pins[$name]}")
        log "Requesting pinned build: ${pins[$name]}"
    fi
done

log 'Waiting for the RPM transaction lock'
exec {setup_lock}>/run/lock/enclave-landing-zone-rpms.lock
flock "$setup_lock"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/packages"

log 'Checking installed RPMs for satisfied pins'
rpm -qa --qf '%{NAME}|%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n' > "$work/installed"
declare -A installed=() satisfied=()
while IFS='|' read -r name evra; do
    installed["$name"]+="${evra%.*} "
    if [[ "$name-$evra" == "${pins[$name]:-}" ]]; then
        satisfied["$name"]=1
        log "Pinned build already installed: $name-$evra"
    fi
done < "$work/installed"
protected_packages=$(printf '%s\n' "${!installed[@]}" | paste -sd,)

repo_options=(--disablerepo='*')
for channel in baseos appstream; do
    repo="rhel-10-for-x86_64-$channel-rpms"
    log "Enabling repository for package resolution: $repo"
    repo_options+=(
        "--enablerepo=$repo"
        "--setopt=$repo.gpgcheck=1"
        "--setopt=$repo.skip_if_unavailable=False"
    )
done

resolve_options=(--setopt=install_weak_deps=True)
if (( ${#overrides[@]} )); then
    resolve_options=(--refresh --setopt=install_weak_deps=False)
    log 'Override requested: refreshing repository metadata and disabling weak dependencies'
fi

transaction_options=(
    --assumeyes --best --setopt=strict=True
    "--setopt=protected_packages=$protected_packages"
)
log 'Resolving prerequisites and dependencies with DNF (download only)'
dnf "${transaction_options[@]}" "${repo_options[@]}" "${resolve_options[@]}" \
    --setopt=obsoletes=False --downloadonly "--downloaddir=$work/packages" \
    install "${requested[@]}"

shopt -s nullglob
packages=("$work"/packages/*.rpm)
log "DNF staged ${#packages[@]} RPM(s)"
declare -A staged=()
for package in "${packages[@]}"; do
    header=$(rpm -qp --qf '%{NAME}|%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n' "$package")
    IFS='|' read -r name evra <<< "$header"
    nevra="$name-$evra"
    staged["$name"]+="${evra%.*} "
    if [[ ${overrides[$name]+yes} ]]; then
        log "Staged override: $nevra (--latest-rpm)"
    elif [[ ${pins[$name]+yes} ]]; then
        [[ "$nevra" == "${pins[$name]}" ]] ||
            die "transaction would replace ${pins[$name]} with $nevra"
        sum=$(sha256sum < "$package")
        [[ ${sum%% *} == "${checksums[$name]}" ]] || die "checksum mismatch: $nevra"
        satisfied["$name"]=1
        log "Staged pinned build: $nevra (SHA-256 verified)"
    else
        log "Staged dependency: $nevra (selected by DNF)"
    fi
done
for name in "${!pins[@]}"; do
    [[ ${overrides[$name]+yes} || ${satisfied[$name]+yes} ]] ||
        die "DNF did not select the required build: ${pins[$name]}"
done
if (( ${#packages[@]} == 0 )); then
    log 'No RPMs need to be installed'
    exit 0
fi

log 'Checking staged RPMs for packages they would obsolete'
# RPM can act on a package's Obsoletes even when DNF's solver is constrained.
rpm -qp --qf '[%{=NAME}|%{OBSOLETENAME}|%{OBSOLETEFLAGS:depflags}|%{OBSOLETEVERSION}\n]' \
    "${packages[@]}" > "$work/obsoletes"
while IFS='|' read -r name obsolete operator limit; do
    if [[ "$name" != "$obsolete" ]]; then
        read -r -a versions <<< "${installed[$obsolete]:-} ${staged[$obsolete]:-}"
        for evr in "${versions[@]}"; do
            if matches_obsolete "$evr" "$operator" "$limit"; then
                die "$name would obsolete $obsolete-$evr"
            fi
        done
    fi
done < "$work/obsoletes"

# RPM's test transaction rejects downgrades unless explicitly authorized.
log "Testing the transaction for ${#packages[@]} staged RPM(s)"
rpm -U --test -- "${packages[@]}"
log 'Installing staged RPMs with repositories disabled'
dnf "${transaction_options[@]}" --disablerepo='*' --setopt=localpkg_gpgcheck=True \
    --setopt=obsoletes=True --setopt=install_weak_deps=False install "${packages[@]}"
log 'Landing Zone RPM installation complete'

