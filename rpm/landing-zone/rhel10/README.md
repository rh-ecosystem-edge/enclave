# Landing Zone RPM lock

`rpms.in.yaml` lists the direct Landing Zone prerequisites. MintMaker refreshes
`rpms.lock.yaml` with `rpm-lockfile-prototype`. Its Konflux tenant needs a RHEL
activation key with access to BaseOS and AppStream.

The x86_64 v1 lockfile records both direct requirements and the dependencies
resolved during generation. Only the direct requirements are pinned during
installation. The RPM entries include SHA-256 checksums and come from RHEL 10
BaseOS or AppStream.

To generate the lock manually, use a registered x86_64 RHEL 10 host with
`dnf config-manager` and
[`rpm-lockfile-prototype` v0.31.0](https://github.com/konflux-ci/rpm-lockfile-prototype/releases/tag/v0.31.0)
installed with the system Python's DNF bindings. From the repository root,
run this Bash block to discover the entitlement file paths and pass them to
the resolver:

```bash
(
    set -euo pipefail
    repo=rhel-10-for-x86_64-baseos-rpms
    config=$(sudo dnf -q config-manager --dump "$repo")

    repo_value() {
        awk -v repo="$repo" -v field="$1" '
            /^\[/ { selected = ($0 == "[" repo "]") }
            selected && $0 ~ ("^[[:blank:]]*" field "[[:blank:]]*=") {
                sub(/^[^=]*=[[:blank:]]*/, "")
                sub(/[[:blank:]]+$/, "")
                print
                exit
            }
        ' <<< "$config"
    }

    key=$(repo_value sslclientkey)
    cert=$(repo_value sslclientcert)
    if [[ -z "$key" || -z "$cert" ]] || ! sudo test -r "$key" || ! sudo test -r "$cert"; then
        printf 'Could not find readable entitlement files for %s\n' "$repo" >&2
        exit 1
    fi

    resolver=$(command -v rpm-lockfile-prototype)
    sudo env DNF_VAR_SSL_CLIENT_KEY="$key" DNF_VAR_SSL_CLIENT_CERT="$cert" \
        "$resolver" --outfile rpm/landing-zone/rhel10/rpms.lock.yaml \
        rpm/landing-zone/rhel10/rpms.in.yaml
)
```

