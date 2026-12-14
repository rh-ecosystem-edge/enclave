#!/bin/bash
#
# Install the RPM prerequisites for the Landing Zone. On RHEL 10 x86_64,
# stage packages from subscribed repositories, verify signatures and locked
# SHA-256 checksums, then install the verified RPMs in one DNF transaction
# with live repositories disabled. Reject downgrades and unrelated package
# removals before applying the transaction.
#
# Bootstrap cannot assume Python dependencies or a YAML library are installed.
# The awk readers accept the supported layout of the generated YAML and reject
# unexpected input. Reading the lockfile directly avoids maintaining a second
# manifest for installation.
#
# Repeat --latest-rpm NAME to select the newest build of each named package.
# Other locked packages keep their pins for that run.

set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
rpm_dir="$script_dir/../../rpm/landing-zone/rhel10"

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
                'Select the latest available build of a named locked RPM. Repeat for each package.'
            exit 0
            ;;
        *) die "unknown option: $1" ;;
    esac
done

# shellcheck disable=SC1091
source /etc/os-release
specs=$(awk -f "$rpm_dir/read-packages.awk" "$rpm_dir/rpms.in.yaml")
mapfile -t requirements <<< "$specs"
if [[ "$ID" == centos && ${#overrides[@]} == 0 ]]; then
    exec dnf install -y "${requirements[@]}"
fi
[[ "$ID" == rhel && ${VERSION_ID%%.*} == 10 && $(uname -m) == x86_64 ]] ||
    die 'locked RPM installation requires RHEL 10 x86_64'

manifest=$(awk -f "$rpm_dir/read-lock.awk" "$rpm_dir/rpms.lock.yaml")
declare -A locked=() locked_versions=() nvra=() checksums=() repo_includes=()
while IFS=$'\t' read -r name evr arch repo checksum; do
    nevra="$name-$evr.$arch"
    locked["$name"]=$nevra
    locked_versions["$name"]=$evr
    nvra["$name"]="$name-${evr#*:}.$arch"
    checksums["$name"]=$checksum
    repo_includes["$repo"]+="$nevra,"
done <<< "$manifest"

declare -A requested=()
for spec in "${requirements[@]}"; do
    matched=''
    for name in "${!locked[@]}"; do
        # The resolver can use a glob such as podman-5.* for a prerequisite.
        # shellcheck disable=SC2053
        if [[ "$name" == "$spec" || ${nvra[$name]} == $spec ]]; then
            [[ -z "$matched" ]] || die "prerequisite matches multiple locked RPMs: $spec"
            matched=$name
        fi
    done
    [[ -n "$matched" ]] || die "required package is missing from the lock: $spec"
    requested["$matched"]=${locked[$matched]}
done
for name in "${!overrides[@]}"; do
    [[ ${locked[$name]+yes} ]] || die "--latest-rpm requires a locked package name: $name"
    requested["$name"]=$name
done

exec {setup_lock}>/run/lock/enclave-landing-zone-rpms.lock
flock "$setup_lock"
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
mkdir "$work/packages"

rpm -qa --qf '%{NAME}|%{EPOCHNUM}:%{VERSION}-%{RELEASE}\n' > "$work/installed"
declare -A installed=()
while IFS='|' read -r name evr; do
    installed["$name"]+="$evr "
    if [[ ${locked_versions[$name]+yes} && ! ${requested[$name]+yes} &&
        "$evr" != "${locked_versions[$name]}" ]]; then
        comparison=$(compare_rpm_versions "$evr" "${locked_versions[$name]}")
        if (( comparison > 0 )); then
            printf 'Leaving installed dependency %s-%s newer than the locked build %s\n' \
                "$name" "$evr" "${locked[$name]}" >&2
        fi
    fi
done < "$work/installed"
protected_packages=$(printf '%s\n' "${!installed[@]}" | paste -sd,)

repo_options=(--disablerepo='*')
for repo in "${!repo_includes[@]}"; do
    repo_options+=(
        "--enablerepo=$repo"
        "--setopt=$repo.gpgcheck=1"
        "--setopt=$repo.skip_if_unavailable=False"
    )
done

constraints=()
if (( ${#overrides[@]} )); then
    # Keep other locked names pinned while allowing new required dependencies.
    dnf -q --refresh "${repo_options[@]}" repoquery --available \
        --archlist=x86_64,noarch --queryformat '%{name}|%{epoch}:%{version}-%{release}.%{arch}' \
        "${!locked[@]}" > "$work/available"
    while IFS='|' read -r name evra; do
        [[ "$name" =~ ^[[:alnum:]][[:alnum:]_.+-]*$ && -n "$evra" && ${locked[$name]+yes} ]] ||
            die "unexpected DNF package record: $name"
        if [[ ! ${overrides[$name]+yes} && "$name-$evra" != "${locked[$name]}" ]]; then
            constraints+=("--exclude=$name-$evra")
        fi
    done < "$work/available"
    constraints+=(--setopt=install_weak_deps=False)
else
    for repo in "${!repo_includes[@]}"; do
        includes=${repo_includes[$repo]}
        constraints+=("--setopt=$repo.includepkgs=${includes%,}")
    done
    constraints+=(--setopt=install_weak_deps=True)
fi

transaction_options=(
    --assumeyes --best --setopt=strict=True
    "--setopt=protected_packages=$protected_packages"
)
dnf "${transaction_options[@]}" "${repo_options[@]}" "${constraints[@]}" \
    --setopt=obsoletes=False --downloadonly "--downloaddir=$work/packages" \
    install "${requested[@]}"

shopt -s nullglob
packages=("$work"/packages/*.rpm)
if (( ${#packages[@]} == 0 )); then
    exit 0
fi

declare -A staged=()
for package in "${packages[@]}"; do
    header=$(rpm -qp --qf '%{NAME}|%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n' "$package")
    IFS='|' read -r name evra <<< "$header"
    nevra="$name-$evra"
    staged["$name"]+="${evra%.*} "
    if [[ ${overrides[$name]+yes} ]]; then
        printf 'Overriding the RPM lock for %s: %s\n' "$name" "$nevra"
    elif [[ ${locked[$name]+yes} ]]; then
        [[ "$nevra" == "${locked[$name]}" ]] || die "transaction would replace ${locked[$name]} with $nevra"
        sum=$(sha256sum < "$package")
        [[ ${sum%% *} == "${checksums[$name]}" ]] || die "checksum mismatch: $nevra"
    elif [[ ${#overrides[@]} == 0 || ${installed[$name]+yes} ]]; then
        die "transaction would change an unlocked RPM: $nevra"
    else
        printf 'Installing new RPM dependency for the override: %s\n' "$nevra"
    fi
done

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
rpm -U --test -- "${packages[@]}"
dnf "${transaction_options[@]}" --disablerepo='*' --setopt=localpkg_gpgcheck=True \
    --setopt=obsoletes=True --setopt=install_weak_deps=False install "${packages[@]}"

