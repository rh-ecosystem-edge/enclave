#!/bin/bash

set -e
export TZ=UTC0

# Install prerequisites. containers-common is listed beside podman on
# purpose: from Podman 6 on, the system storage.conf applies to rootless
# users too, and the one shipped by older RHEL releases pins root-owned
# storage paths, which breaks every rootless podman command. The
# containers-common build for Podman 6 ships a rootless-safe storage.conf
# and keeps root-only settings in rootful drop-in files.
dnf install -y \
    bind-utils \
    chrony \
    containers-common \
    curl \
    jq \
    httpd \
    httpd-tools \
    ipcalc \
    lsof \
    make \
    nmstate \
    openssl \
    podman \
    python3 \
    rsync \
    skopeo \
    tar \
    unzip \
    vim-minimal

# RHEL 10's containers-common package ships its default policy under /usr/share,
# while Podman looks for the system policy under /etc/containers. Link the
# vendor policy into the expected path only when no administrator policy exists.
container_policy_path=/etc/containers/policy.json
vendor_container_policy_path=/usr/share/containers/policy.json
if [[ ! -e "${container_policy_path}" && ! -L "${container_policy_path}" ]]; then
    if [[ ! -f "${vendor_container_policy_path}" ]]; then
        echo "Error: ${vendor_container_policy_path} is missing; cannot configure Podman policy." >&2
        exit 1
    fi
    [[ -d /etc/containers ]] || install -d -m 0755 /etc/containers
    ln -s "${vendor_container_policy_path}" "${container_policy_path}"
fi

# Install AWS CLI v2 from official installer
AWS_CLI_VERSION=2.44.8
AWSCLI_TMP=$(mktemp -d)
trap 'rm -rf "${AWSCLI_TMP}"' EXIT
curl -fsSL "https://awscli.amazonaws.com/awscli-exe-linux-x86_64-${AWS_CLI_VERSION}.zip" -o "${AWSCLI_TMP}/awscliv2.zip"
unzip -q "${AWSCLI_TMP}/awscliv2.zip" -d "${AWSCLI_TMP}"
"${AWSCLI_TMP}/aws/install" --update

systemctl enable --now httpd
mkdir -p /var/www/html
chmod 755 /var/www/html
