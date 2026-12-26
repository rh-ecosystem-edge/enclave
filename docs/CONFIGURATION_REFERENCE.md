# Configuration Reference

This document provides detailed explanations and examples for all configuration variables.

## Configuration File Structure

Configuration is split across multiple files for better organization and maintainability:

| File | Description |
|------|-------------|
| `config/global.yaml` | Main configuration file with cluster, network, hardware, registry, and pull secret settings |
| `config/certificates.yaml` | SSL certificates for the API server and Ingress |
| `config/cloud_infra.yaml` | Cloud infrastructure configuration, including discovery hosts for bare metal node discovery |
| `config/platforms.yaml` | Optional platform settings. If it defines `openshift_versions`, that list replaces the defaults. See [OpenShift Version Management](#openshift-version-management) |
| `defaults/operators.yaml` | General cluster operators configuration |
| `defaults/platforms.yaml` | Platform defaults: Available OpenShift versions and upgrade behavior |
| `defaults/deployment.yaml` | Deployment defaults (storage plugin, disconnected mode, etc.) |
| `defaults/control_binaries.yaml` | URLs and checksums for required binaries (oc, helm, etc.) |
| `defaults/catalogs.yaml` | Operator catalog source name mappings |
| `defaults/mirror_registry.yaml` | Quay hostname and CA path defaults |
| `defaults/k8s.yaml` | Kubernetes retry settings for k8s module calls |
| `defaults/quay_operator.yaml` | Quay feature flags and backend storage defaults |
| `plugins/<name>/plugin.yaml` | Plugin descriptor (operators, registries, requires). Not a user config file. |
| `config/plugins/<name>.yaml` | Plugin-specific user configuration. One file per plugin, named after the plugin. Auto-loaded during deployment. See each plugin's `plugins/<name>/schemas/config.yaml` for available settings. |

Copy the example files to get started:
```bash
cp config/global.example.yaml config/global.yaml
cp config/certificates.example.yaml config/certificates.yaml
cp config/cloud_infra.example.yaml config/cloud_infra.yaml
# Optional: override the OpenShift version list
cp config/platforms.example.yaml config/platforms.yaml
# For plugin-specific config (e.g. restrict which disks LVMS manages):
cp config/plugins/lvms.example.yaml config/plugins/lvms.yaml
```

All configuration files in the `defaults/` directory are automatically loaded by the phase playbooks at runtime via `playbooks/common/load-vars.yaml`.

## Table of Contents

1. [`config/global.yaml`](#configglobalyaml)
   - [Base Configuration](#base-configuration)
   - [SSH Public Key Configuration](#ssh-public-key-configuration)
   - [Network Configuration](#network-configuration)
   - [Hardware Configuration](#hardware-configuration)
   - [Registry Configuration](#registry-configuration)
   - [Storage Configuration](#storage-configuration)
   - [Operator Catalog Configuration](#operator-catalog-configuration)
   - [Datacenter Cache Configuration](#datacenter-cache-configuration)
2. [`config/certificates.yaml`](#configcertificatesyaml)
   - [API Server Certificate](#api-server-certificate)
   - [Ingress Certificate](#ingress-certificate)
   - [Root CA Certificate](#root-ca-certificate)
   - [Ironic HTTPS Certificate](#ironic-https-certificate-optional)
3. [`config/cloud_infra.yaml`](#configcloud_infrayaml)
   - [Discovery Hosts Configuration](#discovery-hosts-configuration)
4. [OpenShift Version Management](#openshift-version-management)
   - [`config/platforms.yaml` (Optional Override)](#configplatformsyaml-optional-override)
5. [`config/plugins/<name>.yaml`](#configpluginsnameyaml)
   - [LVMS Configuration](#lvms-configuration)
   - [ODF Configuration](#odf-configuration)
6. [System Defaults (read-only)](#system-defaults-read-only)
7. [Complete Example](#complete-example)
8. [Security Best Practices](#security-best-practices)
9. [Validation](#validation)

## `config/global.yaml`

Main deployment configuration file. Contains cluster identity, network settings, hardware configuration, registry settings, and storage plugin selection.

### Base Configuration

#### `workingDir`

**Description**: Root directory where all deployment files, binaries, and cluster data will be stored.

**Type**: String (absolute path)

**Example**:
```yaml
workingDir: "/home/enclave"
```

**Notes**:
- Must be an absolute path
- Requires sufficient disk space (recommended: 100GB+)
- Used for:
  - Downloaded binaries (`{{ workingDir }}/bin/`)
  - Cluster configuration (`{{ workingDir }}/ocp-cluster/`)
  - Registry data (`{{ workingDir }}/data/`)
  - Pull secrets (`{{ workingDir }}/config/pull-secret.json`)

### SSH Public Key Configuration

An SSH public key is required for accessing cluster nodes. You must provide **one** of the following:

#### `sshPubKey`

**Description**: SSH public key content as a string. When set, this takes precedence over `sshPubPath`. The key content is written to `{{ workingDir }}/config/ssh-pub-key.pub` at runtime and `sshPubPath` is set automatically.

**Type**: String

**Example**:

```yaml
sshPubKey: "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC7... user@host"
```

**Notes**:
- Useful for the wizard, where the user can paste the key content directly instead of having to provide a file path on the remote host
- Mutually exclusive with `sshPubPath` — set one or the other, not both
- The key must be in standard OpenSSH format (e.g. `ssh-rsa`, `ssh-ed25519`, `ecdsa-sha2-nistp256`)

#### `sshPubPath`

**Description**: Path to the SSH public key file on the deployment host.

**Type**: String (file path)

**Example**:

```yaml
sshPubPath: "{{ workingDir }}/.ssh/id_rsa.pub"
```

**Notes**:
- The file must exist and be readable at deployment time
- Not required when `sshPubKey` is set

### Network Configuration

#### `baseDomain`

**Description**: Base domain name for the OpenShift cluster. All cluster services will use subdomains of this domain.

**Type**: String

**Example**:
```yaml
baseDomain: enclave-test.nodns.in
```

**Resulting URLs**:
- API: `api.mgmt.enclave-test.nodns.in`
- Ingress: `*.apps.mgmt.enclave-test.nodns.in`
- Quay: `mirror.enclave-test.nodns.in`

#### `clusterName`

**Description**: Short name for the cluster. Combined with `baseDomain` to form the full cluster domain.

**Type**: String

**Example**:
```yaml
clusterName: mgmt
```

**Resulting domain**: `mgmt.enclave-test.nodns.in`

#### Virtual IPs (VIPs)

##### `apiVIP`

**Description**: Virtual IP address for the Kubernetes API server. This IP must be:
- In the same subnet as `machineNetwork`
- Not in use by any other system
- Routable from your network

**Type**: String (IP address)

**Example**:
```yaml
apiVIP: 192.168.2.201
```

**Notes**:
- Used for `api.{{ clusterName }}.{{ baseDomain }}`
- Must be available before cluster installation


##### `ingressVIP`

**Description**: Virtual IP address for the Ingress router. This IP must be:
- In the same subnet as `machineNetwork`
- Not in use by any other system
- Routable from your network

**Type**: String (IP address)

**Example**:
```yaml
ingressVIP: 192.168.2.202
```

**Notes**:
- Used for `*.apps.{{ clusterName }}.{{ baseDomain }}`
- Must be available before cluster installation

##### `machineNetwork`

**Description**: Network CIDR for the cluster nodes. All nodes must have IP addresses in this range.

**Type**: String (CIDR notation)

**Example**:
```yaml
machineNetwork: 192.168.2.0/24
```

**Notes**:
- Must match your actual network configuration
- VIPs must be in this range
- All `agent_hosts` IPs must be in this range

#### `defaultDNS`

**Description**: DNS server IP address for cluster nodes.

**Type**: String (IP address)

**Example**:
```yaml
defaultDNS: 192.168.2.10
```

**Notes**:
- Used for node DNS resolution
- Should be a reliable DNS server
- Can be the same as `defaultGateway` if your gateway provides DNS

#### `defaultGateway`

**Description**: Default gateway IP address for cluster nodes.

**Type**: String (IP address)

**Example**:
```yaml
defaultGateway: 192.168.2.10
```

**Notes**:
- Must be in the same subnet as `machineNetwork`
- Used for routing external traffic

#### `defaultPrefix`

**Description**: Network prefix length (subnet mask) for the cluster network.

**Type**: Integer

**Example**:
```yaml
defaultPrefix: 24
```

**Common values**:
- `24` = `/24` = `255.255.255.0` (254 hosts)
- `23` = `/23` = `255.255.254.0` (510 hosts)
- `22` = `/22` = `255.255.252.0` (1022 hosts)

#### `rendezvousIP`

**Description**: IP address of the first control plane node. This node coordinates the installation process.

**Type**: String (IP address)

**Example**:
```yaml
rendezvousIP: 192.168.2.24
```

**Notes**:
- Must match the `ipAddress` of the first entry in `agent_hosts`
- This node must be accessible from other nodes during installation

#### `lzBmcIP`

**Description**: IP address of the HTTP server that serves the installation ISO. This should be the IP of the deployment host on the provisioning network.

**Type**: String (IP address)

**Example**:
```yaml
lzBmcIP: 100.64.1.10
```

**Notes**:
- Must be accessible from the BMC network (for Redfish virtual media)
- ISO will be served at `http://{{ lzBmcIP }}/assisted/agent.x86_64.iso`
- Ensure HTTP server (Apache/Nginx) is running on this host

#### `lzBmcHostname`

**Description**: DNS hostname for the LZ BMC interface. Optional. Only used when `ironicHTTPSCertificate` and `ironicHTTPSKey` are also set — ignored otherwise. When set, Ironic constructs HTTPS vmedia URLs using this hostname instead of `lzBmcIP`.

**Type**: String (DNS hostname)

**Required**: No. Set this when using publicly trusted TLS certificates (e.g. Let's Encrypt) for the Ironic vmedia server. Let's Encrypt only issues DNS SANs, not IP SANs, so the certificate SAN must match a hostname rather than an IP address.

**Example**:
```yaml
lzBmcHostname: mirror.example.com
```

**Notes**:
- Has no effect unless `ironicHTTPSCertificate` and `ironicHTTPSKey` are configured
- The hostname must resolve to `lzBmcIP` from the BMC network
- When set, `ironicHTTPSCertificate` must have a DNS SAN matching this hostname
- When not set with HTTPS, `ironicHTTPSCertificate` must have an IP SAN matching `lzBmcIP`
- `PROVISIONING_IP` (used for Apache binding) always remains `lzBmcIP`; only the vmedia URL changes

#### `defaultNtpServers`

**Description**: Optional list of additional NTP server addresses for cluster nodes. When not set, the cluster uses its default NTP sources.

**Type**: List of strings (optional)

**Example**:
```yaml
defaultNtpServers:
  - 192.168.2.10
  - 192.168.2.11
```

**Notes**:
- Only needed when cluster nodes cannot reach the default public NTP pool
- Useful in air-gapped or firewalled environments

### Hardware Configuration

#### `agent_hosts`

**Description**: List of control plane nodes with their network and hardware configuration.

**Type**: List of dictionaries

**Example**:
```yaml
agent_hosts:
  - name: mgmt-ctl01
    macAddress: 0c:c4:7a:62:fe:ec
    ipAddress: 192.168.2.24
    redfish: 100.64.1.24
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: mgmt-ctl02
    macAddress: 0c:c4:7a:39:f5:18
    ipAddress: 192.168.2.25
    redfish: 100.64.1.25
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: mgmt-ctl03
    macAddress: 0c:c4:7a:39:ec:0c
    ipAddress: 192.168.2.26
    redfish: 100.64.1.26
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    # optional fields
    redfishUser: admin
    redfishPassword: YourSecurePassword
```

**Required fields for each host**:

| Field | Description | Example |
|-------|-------------|---------|
| `name` | Hostname for the node | `mgmt-ctl01` |
| `macAddress` | MAC address of the primary network interface | `0c:c4:7a:62:fe:ec` |
| `ipAddress` | Static IP address for the node (must be in `machineNetwork`) | `192.168.2.24` |
| `redfish` | BMC IP address (or `ip:port`) for Redfish API access | `100.64.1.24` or `100.64.1.1:8008` |
| `rootDisk` | Physical disk path for root filesystem (use `/dev/disk/by-path/` paths) | `/dev/disk/by-path/pci-0000:0011.4-ata-1.0` |
| `redfishUser` | Override Username for Redfish API authentication on BMCs | `admin-override` |
| `redfishPassword` | Override Password for Redfish API authentication on BMCs | `YourSecurePassword-override` |

**Optional fields for each host**:

| Field | Description | Example |
|-------|-------------|---------|
| `bmcSystemId` | Redfish System ID. Only needed for multi-system BMCs; Ironic auto-discovers when omitted | `System.Embedded.1` |
| `mapInterfaces` | List of interface-to-MAC mappings for advanced network configuration | See example below |
| `networkConfig` | Full nmstate network configuration in YAML format | See example below |

#### Advanced Network Configuration

For complex network setups (bonding, VLANs, multiple interfaces, etc.), you can use `mapInterfaces` and `networkConfig` instead of the simple `macAddress`/`ipAddress` approach.

When `networkConfig` is defined for a host, the template uses the custom configuration instead of generating the default single-interface setup.

##### `mapInterfaces`

**Description**: List of interface name to MAC address mappings. This tells the installer which physical interface corresponds to which MAC address.

**Type**: List of dictionaries

**Example**:
```yaml
mapInterfaces:
  - name: eno1
    macAddress: "0c:c4:7a:62:fe:ec"
  - name: eno2
    macAddress: "0c:c4:7a:62:fe:ed"
```

##### `networkConfig`

**Description**: Full nmstate network configuration in YAML format. This allows you to define complex network setups including bonds, VLANs, bridges, and multiple interfaces.

**Type**: Dictionary (nmstate format)

**Example with bonding**:
```yaml
networkConfig:
  interfaces:
    - name: bond0
      type: bond
      state: up
      ipv4:
        enabled: true
        address:
          - ip: 192.168.2.24
            prefix-length: 24
      link-aggregation:
        mode: 802.3ad
        options:
          miimon: 100
        port:
          - eno1
          - eno2
    - name: eno1
      type: ethernet
      state: up
      mac-address: "0c:c4:7a:62:fe:ec"
    - name: eno2
      type: ethernet
      state: up
      mac-address: "0c:c4:7a:62:fe:ed"
  routes:
    config:
      - next-hop-address: 192.168.2.10
        next-hop-interface: bond0
        destination: 0.0.0.0/0
  dns-resolver:
    config:
      server:
        - 192.168.2.10
```

#### Complete Example with Advanced Network Configuration

```yaml
agent_hosts:
  # Host with simple network configuration (default)
  - name: mgmt-ctl01
    macAddress: 0c:c4:7a:62:fe:ec
    ipAddress: 192.168.2.24
    redfish: 100.64.1.24
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"

  # Host with advanced network configuration (bonding)
  - name: mgmt-ctl02
    redfish: 100.64.1.25
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    mapInterfaces:
      - name: eno1
        macAddress: "0c:c4:7a:39:f5:18"
      - name: eno2
        macAddress: "0c:c4:7a:39:f5:19"
    networkConfig:
      interfaces:
        - name: bond0
          type: bond
          state: up
          ipv4:
            enabled: true
            address:
              - ip: 192.168.2.25
                prefix-length: 24
          link-aggregation:
            mode: 802.3ad
            options:
              miimon: 100
            port:
              - eno1
              - eno2
        - name: eno1
          type: ethernet
          state: up
          mac-address: "0c:c4:7a:39:f5:18"
        - name: eno2
          type: ethernet
          state: up
          mac-address: "0c:c4:7a:39:f5:19"
      routes:
        config:
          - next-hop-address: 192.168.2.10
            next-hop-interface: bond0
            destination: 0.0.0.0/0
      dns-resolver:
        config:
          server:
            - 192.168.2.10

  # Host with VLAN configuration
  - name: mgmt-ctl03
    redfish: 100.64.1.26
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    mapInterfaces:
      - name: eno1
        macAddress: "0c:c4:7a:39:ec:0c"
    networkConfig:
      interfaces:
        - name: eno1.100
          type: vlan
          state: up
          vlan:
            base-iface: eno1
            id: 100
          ipv4:
            enabled: true
            address:
              - ip: 192.168.2.26
                prefix-length: 24
        - name: eno1
          type: ethernet
          state: up
          mac-address: "0c:c4:7a:39:ec:0c"
      routes:
        config:
          - next-hop-address: 192.168.2.10
            next-hop-interface: eno1.100
            destination: 0.0.0.0/0
      dns-resolver:
        config:
          server:
            - 192.168.2.10
```

**Notes on Advanced Network Configuration**:
- When using `networkConfig`, the `macAddress` and `ipAddress` fields are not required (they're part of the networkConfig)
- The `mapInterfaces` field maps interface names to MAC addresses for the agent installer
- The `networkConfig` follows the [nmstate](https://nmstate.io/) format
- You can mix hosts with simple and advanced configurations in the same `agent_hosts` list
- Common use cases: bonding, VLANs, bridges, multiple NICs, static routes

**Notes**:
- Number of entries must match `controlPlane_replicas`
- First entry's `ipAddress` should match `rendezvousIP`
- MAC addresses must be unique
- IP addresses must be unique and in `machineNetwork` range
- `rootDisk` must use a physical disk path from `/dev/disk/by-path/` (not `/dev/sda` or similar). Device names can change between reboots, but physical paths remain stable.
- `rootDisk` should be the primary disk (not a partition)

**Finding disk paths**:
```bash
# If you have the server booted, list all physical disk paths
ls -l /dev/disk/by-path/

# Or use lsblk to see disk paths
lsblk -o NAME,PATH

# Find the path for a specific device (e.g., /dev/sda)
ls -l /dev/disk/by-path/ | grep sda
```

**Finding MAC addresses**:
```bash
# On the server
ip link show

# Or via Redfish
curl -k -u user:pass https://<redfish-ip>/redfish/v1/Systems/1/EthernetInterfaces
```

### Registry Configuration

#### Quay Registry Settings

##### `quayUser`

**Description**: Administrator username for the Quay registry.

**Type**: String

**Example**:
```yaml
quayUser: quayadmin
```

**Notes**:
- Created during mirror-registry installation
- Used for registry authentication
- Should be different from system users

##### `quayPassword`

**Description**: Administrator password for the Quay registry.

**Type**: String

**Example**:
```yaml
quayPassword: YourSecurePassword
```

**Note**: This is a placeholder - use a strong, unique password in your actual configuration.

**Security Note**: Consider using Ansible Vault to encrypt this value.

##### `quayHostname`

**Description**: Hostname for the Quay registry. Auto-derived from `baseDomain` in `defaults/mirror_registry.yaml` — only set this in `config/global.yaml` if a non-standard hostname is needed.

**Type**: String

**Default** (`defaults/mirror_registry.yaml`):
```yaml
quayHostname: "mirror.{{ baseDomain }}"
```

**Notes**:
- Must resolve to the deployment host
- Used in pull secrets
- Should match DNS configuration

##### `quayCAPath`

**Description**: Path to the Quay registry CA certificate file. Auto-derived from `workingDir` in `defaults/mirror_registry.yaml` — only set this in `config/global.yaml` if the CA file is stored at a non-standard path.

**Type**: String (file path)

**Default** (`defaults/mirror_registry.yaml`):
```yaml
quayCAPath: "{{ workingDir }}/data/quay-rootCA/rootCA.pem"
```

**Notes**:
- Automatically generated by mirror-registry
- Used to trust self-signed certificates
- Included in `install-config.yaml` as `additionalTrustBundle`

##### `quayFeatureProxyStorage`

**Description**: Enables or disables the Quay proxy storage feature. Auto-set in `defaults/quay_operator.yaml` — only override in `config/global.yaml` when a non-default value is needed.

**Type**: Boolean

**Default** (`defaults/quay_operator.yaml`):
```yaml
quayFeatureProxyStorage: true
```

##### `quayFeatureQuotaManagement`

**Description**: Enables or disables Quay's quota management feature. Auto-set in `defaults/quay_operator.yaml` — only override in `config/global.yaml` when a non-default value is needed.

**Type**: Boolean

**Default** (`defaults/quay_operator.yaml`):
```yaml
quayFeatureQuotaManagement: true
```

##### `quayMaximumLayerSize`

**Description**: Maximum layer size for the Quay registry. Auto-set in `defaults/quay_operator.yaml` — only override in `config/global.yaml` when a non-default value is needed.

**Type**: String

**Default** (`defaults/quay_operator.yaml`):
```yaml
quayMaximumLayerSize: "100G"
```

#### Quay Backend Storage

##### `quayBackend`

**Description**: Storage backend type for Quay registry.

**Type**: String

**Example**:
```yaml
quayBackend: RadosGWStorage
```

**Valid values**:
- `RadosGWStorage`: Ceph Rados Gateway (S3-compatible)
- `LocalStorage`: Local filesystem (default, not recommended for production)

##### `quayBackendRGWConfiguration`

**Description**: Configuration for the RadosGW (Ceph S3-compatible) storage backend. Required when `quayBackend` is `RadosGWStorage`.

**Type**: Dictionary

**Example**:
```yaml
quayBackendRGWConfiguration:
  access_key: YOUR_S3_ACCESS_KEY_HERE
  secret_key: YOUR_S3_SECRET_KEY_HERE
  bucket_name: quay-bucket-name
  hostname: ocs-storagecluster-cephobjectstore-openshift-storage.apps.store.enclave-test.nodns.in
  # Uncomment only to override
  # minimum_chunk_size_mb: YOUR_MIN_CHUNK_SIZE_MB  # Default: 100
  # maximum_chunk_size_mb: YOUR_MAX_CHUNK_SIZE_MB  # Default: 500
```

**Note**: Replace `YOUR_S3_ACCESS_KEY_HERE` and `YOUR_S3_SECRET_KEY_HERE` with your actual S3/RadosGW credentials.

**Fields**:

| Field | Description | Default | Example |
|-------|-------------|---------|---------|
| `access_key` | S3 access key | *(required)* | `YOUR_S3_ACCESS_KEY` |
| `secret_key` | S3 secret key | *(required)* | `YOUR_S3_SECRET_KEY` |
| `bucket_name` | S3 bucket name | *(required)* | `quay-bucket-name` |
| `hostname` | RadosGW endpoint hostname | *(required)* | `ocs-storagecluster-cephobjectstore-openshift-storage.apps.store.enclave-test.nodns.in` |
| `is_secure` | Use HTTPS | `true` | `false` |
| `port` | Port number | `443` | `8080` |
| `storage_path` | Path prefix in bucket | `/datastorage/registry` | `/custom/path` |
| `minimum_chunk_size_mb` | Minimum multipart upload chunk size (MB) | `100` | `50` |
| `maximum_chunk_size_mb` | Maximum multipart upload chunk size (MB) | `500` | `800` |

**Notes**:
- Access and secret keys are created when setting up Ceph/RadosGW
- Bucket must exist before Quay configuration
- Hostname should be the OCP route for RadosGW service
- `is_secure`, `port`, and `storage_path` have defaults in `defaults/quay_operator.yaml` and only need to be set here when overriding those defaults
- `minimum_chunk_size_mb` and `maximum_chunk_size_mb` default to `100` and `500` respectively; override in `quayBackendRGWConfiguration` if needed
- `server_side_assembly` is always enabled as it is included in the defaults alongside `maximum_chunk_size_mb`

##### `quayBackendLocalStorageConfiguration`

**Description**: Optional overrides for the LocalStorage backend configuration merged with the default `storage_path: /datastorage/registry`. Only relevant when `quayBackend` is `LocalStorage`.

**Type**: Dictionary

**Default**: `{}` (uses `quayBackendDefaults` as-is)

**Example**:
```yaml
quayBackendLocalStorageConfiguration:
  storage_path: /custom/registry/path
```

**Note**: If omitted, Quay uses `storage_path: /datastorage/registry` from `defaults/quay_operator.yaml`.

##### `quayPinnedImageSetEnabled`

**Description**: Controls whether the post-mirror master `PinnedImageSet` is generated and applied after Quay image mirroring.

**Type**: Boolean (optional)

**Default**: `false`

**Example**:
```yaml
quayPinnedImageSetEnabled: true
```

**Notes**:
- Set to `true` to enable post-mirror prefetch pinning.
- This setting is ignored when `mirror_dry_run` is enabled.

##### `ocMirrorAsyncTimeout`

**Description**: Timeout in seconds for the async oc-mirror Quay mirror task (the `async:` value on the mirror task and how long Enclave waits for it before failing).

**Type**: Integer (optional)

**Default**: `28800` (8 hours)

**Example**:
```yaml
ocMirrorAsyncTimeout: 28800
```

**Notes**:
- Raise this value for large mirrors on slow storage backends (e.g. external Ceph RadosGW).
- The mirror phase passes this as `wait_timeout` to the generic async-wait task
  (`playbooks/tasks/background_task_wait.yaml`), which polls every 30 seconds and
  uses `ceil(wait_timeout / retry_delay)` retries (minimum 1) after the initial poll,
  so the wait budget is at least the configured timeout, then fails with the
  configured timeout and a remediation hint pointing at this setting (`timeout_hint`).
  oc-mirror v2 in mirror-to-mirror mode does not use a cache and restarts from the
  beginning after a failure, so account for a full mirror run when setting this value.

#### Pull Secrets

##### `pullSecret`

**Description**: JSON-formatted pull secret containing authentication for container registries.

**Type**: String (JSON)

**Example**:
```yaml
pullSecret: |
  {
    "auths": {
      "cloud.openshift.com": {
        "auth": "base64-encoded-auth",
        "email": "user@example.com"
      },
      "quay.io": {
        "auth": "base64-encoded-auth",
        "email": "user@example.com"
      },
      "registry.redhat.io": {
        "auth": "base64-encoded-auth",
        "email": "user@example.com"
      }
    }
  }
```

**Notes**:
- Get from https://console.redhat.com/openshift/install/pull-secret
- Must include credentials for:
  - `cloud.openshift.com`
  - `quay.io`
  - `registry.redhat.io`
  - `registry.connect.redhat.com`
- Internal registry credentials are automatically merged

##### `pullSecretPath`

**Description**: Path to pull secret JSON file. Defaults to `{{ workingDir }}/config/pull-secret.json`. Override in `config/global.yaml` if your pull secret is stored elsewhere.

**Type**: String (file path)

**Default**: `{{ workingDir }}/config/pull-secret.json`

**Example**:
```yaml
pullSecretPath: "{{ workingDir }}/config/pull-secret.json"
```

##### `migrationTasksFilePath`

**Description**: Path to the migration control file on the Landing Zone host. Each applied migration filename is appended to this file (one per line). `upgrade.sh` uses set-subtraction against this file to determine which migrations are pending. Override in `config/global.yaml` only when the default location does not suit your deployment layout.

**Type**: String (file path)

**Default** (`defaults/deployment.yaml`): `{{ workingDir }}/migrations/tasks.txt`

**Example**:
```yaml
migrationTasksFilePath: "/opt/enclave/migrations/tasks.txt"
```

**Notes**:
- The parent directory is created automatically by `bootstrap.sh` and `upgrade.sh`
- The file is append-only; do not edit it manually
- On a fresh install `bootstrap.sh` seeds this file with all migrations present in the release, so they are not re-applied on the first upgrade

### Storage Configuration

Storage is configured via the plugin system. The `storage_plugin` variable selects which storage plugin to deploy, and each plugin provides its own operator definitions, defaults, and registry mirrors in `plugins/<name>/plugin.yaml`.

#### `storage_plugin`

**Description**: Selects which storage plugin to deploy for block storage (used by Quay and the Assisted Installer).

**Type**: String

**Default**: `lvms`

**Valid values**:
- `lvms`: Local Volume Manager Storage (plugin at `plugins/lvms/`)
- `odf`: OpenShift Data Foundation in external mode (plugin at `plugins/odf/`)

**Example**:
```yaml
storage_plugin: lvms
```

**Notes**:
- The selected plugin is automatically added to `enabled_plugins`

#### `enabled_plugins`

**Description**: List of plugins to deploy during the pipeline. Defaults to only the selected storage plugin.

**Type**: List of strings (optional)

**Default**: `["{{ storage_plugin }}"]`

**Example**:
```yaml
enabled_plugins:
  - lvms
  - openshift-ai
  - nvidia-gpu
```

**Notes**:
- Override this to deploy additional plugins alongside the storage plugin
- Each entry must match a directory name under `plugins/`
- Available plugins: `lvms`, `odf`, `openshift-ai`, `nvidia-gpu`, `example`

#### ODF Configuration

ODF plugin configuration lives in `config/plugins/odf.yaml`. See
`config/plugins/odf.example.yaml` for the full template.

##### Preparing an external Ceph cluster for ODF

Enclave deploys ODF in **external mode**: ODF does not manage its own Ceph, it
connects to a pre-existing Red Hat Ceph Storage (RHCS) cluster that you provision
and operate independently. That external cluster must exist, be healthy, and be
reachable from the managed cluster **before** you start the Enclave installation,
because the connection details are required as installation input (see
[`odfExternalConfig`](#odfexternalconfig)).

**Prerequisites**

- A running, healthy external RHCS cluster with the block pool (and, if object
  storage is needed, the RADOS Gateway) you intend ODF to consume.
- The Ceph Dashboard installed and configured on the external RHCS cluster
  (required by ODF external mode).
- Network reachability from the managed cluster to the Ceph MON, MGR
  (metrics on `9283`), OSD, and (if used) RGW endpoints.
- Admin access to a Ceph node to run the exporter script.

**Obtaining the connection details**

The value of `odfExternalConfig` is the JSON produced by an exporter script run
against the external Ceph cluster. Red Hat ships this script as
`ceph-external-cluster-details-exporter.py`, embedded in the ODF Operator; see the
[Red Hat ODF documentation](https://docs.redhat.com/en/documentation/red_hat_openshift_data_foundation)
for how to obtain it. Every documented method requires a running OpenShift cluster
with the ODF Operator already installed.

In an Enclave flow the JSON is needed **before any cluster exists**, so none of
those methods are available yet. Use the upstream Rook equivalent instead,
`deploy/examples/create-external-cluster-resources.py` in the
[Rook repository](https://github.com/rook/rook) (the same script; Red Hat's copy is a
renamed downstream build). See the Rook
[provider-export guide](https://rook.io/docs/rook/latest-release/CRDs/Cluster/external-cluster/provider-export/)
for usage and the full argument list.

**Choosing the right script version**

The exporter's output schema is tied to the **Rook version** bundled in your ODF
release, so use the matching version of the script — not `master`, and not whatever
`latest-release` happens to be. To find it:

1. Determine the ODF version Enclave installs. Enclave pins this in
   `plugins/odf/plugin.yaml` (the `odf-operator` entry).
2. Open the
   [ODF Supportability and Interoperability Checker](https://access.redhat.com/labs/odfsi/)
   (requires a Red Hat login), set **Service Type** to *ODF as Self-Managed Service*,
   and select your ODF version from the **Version** drop-down.
3. On the **Version Mapping** tab, open the **Mapping with Upstream** sub-tab and note
   the **Rook** version listed for that ODF release (also confirm the Ceph/RHCS version
   your external cluster must run).
4. Download the script from the matching release **tag** of the
   [Rook repository](https://github.com/rook/rook) — it lives at
   `deploy/examples/create-external-cluster-resources.py`. Pin to the immutable `vX.Y.z`
   tag (not the `release-X.Y` branch) so the script cannot change after you fetch it:
   ```bash
   curl -O https://raw.githubusercontent.com/rook/rook/vX.Y.z/deploy/examples/create-external-cluster-resources.py
   ```

> **Note:** Do not assume `master`/`latest-release` is compatible with the RHCS
> version your external cluster runs. Always cross-check against the
> Interoperability Checker for your ODF version.

**Example invocation**

Run on a Ceph node with admin access, adjusting pool names and endpoints to your
cluster:

```bash
python3 create-external-cluster-resources.py \
  --rbd-data-pool-name <rbd-pool> \
  --monitoring-endpoint <ceph-mgr-ip> \
  --monitoring-endpoint-port 9283 \
  --rgw-endpoint <rgw-ip>:<rgw-port>    # optional, only if object storage is needed
```

The script prints the JSON that becomes the value of `odfExternalConfig` in
`config/plugins/odf.yaml`.

##### `odfExternalConfig`

**Description**: External Ceph cluster configuration required when `storage_plugin: odf`.
Contains the JSON output from the external Ceph exporter script (see
[Preparing an external Ceph cluster for ODF](#preparing-an-external-ceph-cluster-for-odf)).

**Type**: String (JSON, required when `storage_plugin: odf`)

**File**: `config/plugins/odf.yaml`

**Example**:
```yaml
odfExternalConfig: >-
  [{"name": "external-cluster-user-command",
    "kind": "ConfigMap", "data": {"userKey": "AQBf...==", "userID": "ocs-client"}}]
```

**Notes**:
- Only required when `storage_plugin` is set to `odf`
- Validated by `plugins/odf/schemas/config.yaml` at CI time
- See [Preparing an external Ceph cluster for ODF](#preparing-an-external-ceph-cluster-for-odf)
  for how to obtain this JSON (including which version of the exporter script to use)

##### `odfDefaults`

**Description**: ODF plugin defaults. Controls whether the ODF StorageClass is set as the
cluster default.

**Type**: Dictionary (optional)

**Default** (from `plugins/odf/defaults.yaml`):
```yaml
odfDefaults:
  defaultStorageClass: true
```

### Operator Catalog Configuration

#### `certified_operator_catalog`

**Description**: Address of the _certified-operator_ index.

**Type**: String

**Example**:
```yaml
certified_operator_catalog: "registry.redhat.io/redhat/certified-operator-index"
```

#### `certified_operator_catalog_version`

**Description**: Version of the _certified-operator_ index.

**Type**: String

**Example**:
```yaml
certified_operator_catalog_version: "v4.20"
```

#### `rh_operator_catalog`

**Description**: Address of the _redhat-operator_ index.

**Type**: String

**Example**:
```yaml
rh_operator_catalog: "registry.redhat.io/redhat/redhat-operator-index"
```

#### `rh_operator_catalog_version`

**Description**: Version of the _redhat-operator_ index.

**Type**: String

**Example**:
```yaml
rh_operator_catalog_version: "v4.20"
```

### Datacenter Cache Configuration

#### `dc_cache_address`

**Description**: Address (host:port) for the Datacenter Cache registry.

**Type**: String

**Example**:
```yaml
dc_cache_address: "registry.cdn.nodns.in:443"
```

#### `dc_cache_user`

**Description**: Administrator username for the Datacenter Cache registry.

**Type**: String

**Example**:
```yaml
dc_cache_user: registry-admin
```

#### `dc_cache_password`

**Description**: Administrator password for the Datacenter Cache registry.

**Type**: String

**Example**:
```yaml
dc_cache_password: YourSecurePassword
```

**Note**: This is a placeholder - use a strong, unique password in your actual configuration.

**Security Note**: Consider using Ansible Vault to encrypt this value.

## `config/certificates.yaml`

SSL certificates for the cluster API server, ingress router, and optionally the Ironic vmedia server. All properties are optional individually, but the API cert, ingress cert, and root CA must all be set together if any one of them is set.

### API Server Certificate

#### `sslAPICertificateKey`

**Description**: Private key for the API server TLS certificate.

**Type**: String (PEM format)

**Example**:
```yaml
sslAPICertificateKey: |
  -----BEGIN EC PRIVATE KEY-----
  ... (your private key content here) ...
  -----END EC PRIVATE KEY-----
```

**Note**: This is a placeholder - replace with your actual private key. Never commit real private keys to version control.

**Notes**:
- Must match the certificate in `sslAPICertificateFullChain`
- Can be EC (Elliptic Curve) or RSA key
- Keep secure - consider using Ansible Vault

#### `sslAPICertificateFullChain`

**Description**: Full certificate chain for the API server, including intermediate certificates.

**Type**: String (PEM format)

**Example**:
```yaml
sslAPICertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate certificate)
  -----END CERTIFICATE-----
```

**Certificate requirements**:
- Subject Alternative Name (SAN) must include: `api.{{ clusterName }}.{{ baseDomain }}`
- Must be valid (not expired)
- Typically contains the server certificate and any intermediate CA(s). Including the root CA is optional per TLS standards; if omitted, provide it via `sslCACertificate` if the signing CA is not present in the RHEL 10 system trust store (`/etc/pki/tls/certs/ca-bundle.crt`).

### Ingress Certificate

#### `sslIngressCertificateKey`

**Description**: Private key for the Ingress router TLS certificate.

**Type**: String (PEM format)

**Example**:
```yaml
sslIngressCertificateKey: |
  -----BEGIN EC PRIVATE KEY-----
  ... (your private key content here) ...
  -----END EC PRIVATE KEY-----
```

**Note**: This is a placeholder - replace with your actual private key. Never commit real private keys to version control.

#### `sslIngressCertificateFullChain`

**Description**: Full certificate chain for the Ingress router.

**Type**: String (PEM format)

**Example**:
```yaml
sslIngressCertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate certificate)
  -----END CERTIFICATE-----
```

**Certificate requirements**:
- Subject Alternative Name (SAN) must include:
  - `*.apps.{{ clusterName }}.{{ baseDomain }}`
  - `apps.{{ clusterName }}.{{ baseDomain }}`
- Wildcard certificate recommended
- Must be valid (not expired)
- Typically contains the server certificate and any intermediate CA(s). Including the root CA is optional per TLS standards; if omitted, provide it via `sslCACertificate` if the signing CA is not present in the RHEL 10 system trust store (`/etc/pki/tls/certs/ca-bundle.crt`).

**Obtaining certificates**:
- Use Let's Encrypt (certbot)
- Use internal CA
- Use commercial certificate authority

### Root CA Certificate

#### `sslCACertificate`

**Description**: Root CA certificate — the self-signed root that signs the last certificate in the fullchain fields.

**Type**: String (PEM format)

**When required**:
- **Required** when the fullchain ends with a non-self-signed certificate (e.g. a cross-signed root such as Let's Encrypt ISRG Root X2) and the signing CA is not present in the RHEL 10 system trust store (`/etc/pki/tls/certs/ca-bundle.crt`).
- **Required** when only a leaf certificate is present in the fullchain (no intermediate). The leaf must be signed by this CA.
- **Required** when using a custom (private) CA whose root is not in the system trust store.

**Example**:

```yaml
sslCACertificate: |
  -----BEGIN CERTIFICATE-----
  ... (root CA certificate)
  -----END CERTIFICATE-----
```

### Certificate chain validation

Certificate chains are automatically validated during installation by `enclave tools check-certificate-chains` (called from `bootstrap.sh`). The tool checks each fullchain field against these rules:

1. **Completeness**: if the chain ends with a non-self-signed certificate, `sslCACertificate` must be set and must sign the last certificate.
2. **Single-cert chains**: if only a leaf certificate is provided, `sslCACertificate` must be set.
3. **Consistency**: if the chain ends with a self-signed root and `sslCACertificate` is also set, the CA must verify that root (a root CA verifies against itself).

To validate manually (if enclave cli is installed):

```bash
enclave tools check-certificate-chains --config config/certificates.yaml
```

### Ironic HTTPS Certificate (Optional)

These variables enable HTTPS for the Ironic vmedia server, which serves
boot ISOs to BMCs. When configured, Ironic will serve content over TLS
instead of plain HTTP.

#### `ironicHTTPSCertificate`

**Description**: TLS certificate for the Ironic vmedia HTTPS server.

**Type**: String (PEM format)

**Required**: Yes, when HTTPS vmedia is desired. Must be provided together
with `ironicHTTPSKey`. The certificate SAN must cover `lzBmcHostname`
(DNS SAN, for publicly trusted certs such as Let's Encrypt) or `lzBmcIP`
(IP SAN, for private CA certs) depending on which is configured.

**Example**:
```yaml
ironicHTTPSCertificate: |
  -----BEGIN CERTIFICATE-----
  ... (certificate)
  -----END CERTIFICATE-----
```

#### `ironicHTTPSKey`

**Description**: Private key for the Ironic vmedia HTTPS certificate.

**Type**: String (PEM format)

**Required**: Yes, when `ironicHTTPSCertificate` is set. Both variables
must be provided together.

**Example**:
```yaml
ironicHTTPSKey: |
  <PEM-encoded private key>
```

## `config/cloud_infra.yaml`

Cloud infrastructure configuration. Contains the list of bare metal nodes to discover and add to the cluster after the initial installation.

### Discovery Hosts Configuration

> **⚠️ Important: Use Red Hat ACM for Production Host Management**
>
> **Red Hat Advanced Cluster Management (ACM) is the recommended approach for managing bare metal host discovery and lifecycle operations.** The discovery hosts configuration in this file is provided as a convenience for initial one-time setup only.
>
> For ongoing operations such as adding nodes, removing nodes, changing configurations, or scaling the cluster, use Red Hat ACM instead. See the [Managing bare metal hosts documentation](https://docs.redhat.com/en/documentation/red_hat_advanced_cluster_management_for_kubernetes/2.12/html/clusters/cluster_mce_overview#managing-bare-metal-hosts-console) for details.

The discovery hosts configuration is defined in `config/cloud_infra.yaml` for discovering new nodes after the initial cluster deployment. This configuration uses the same network settings (defaultDNS, defaultGateway, defaultPrefix, lzBmcIP) as the main cluster deployment.

#### `discovery_hosts`

**Description**: List of nodes to discover and add to the cluster. These nodes will be discovered via the Assisted Installer service.

**Type**: List of dictionaries

**Example**:
```yaml
discovery_hosts:
  - name: node01
    macAddress: 0c:c4:7a:d3:bc:30
    ipAddress: 192.168.2.21
    redfish: 100.64.1.21
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: node02
    macAddress: 0c:c4:7a:65:d0:84
    ipAddress: 192.168.2.22
    redfish: 100.64.1.22
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    # Optional: override default Redfish credentials
    redfishUser: admin
    redfishPassword: YourSecurePassword
```

**Required fields for each host**:

| Field | Description | Example |
|-------|-------------|---------|
| `name` | Hostname for the node | `node01` |
| `macAddress` | MAC address of the primary network interface | `0c:c4:7a:d3:bc:30` |
| `ipAddress` | Static IP address for the node | `192.168.2.21` |
| `redfish` | BMC IP address for Redfish API access | `100.64.1.21` |
| `rootDisk` | Physical disk path for root filesystem (use `/dev/disk/by-path/` paths) | `/dev/disk/by-path/pci-0000:0011.4-ata-1.0` |
| `redfishUser` | Username for Redfish API authentication | `admin` |
| `redfishPassword` | Password for Redfish API authentication | `YourSecurePassword` |

**Optional fields for each host**:

| Field | Description | Example |
|-------|-------------|---------|
| `bmcSystemId` | Redfish System ID. Only needed for multi-system BMCs; auto-discovered when omitted | `System.Embedded.1` |
| `interfaceName` | Network interface name. Defaults to `eno1` | `ens3f0` |

**Notes**:
- MAC addresses must be unique
- IP addresses must be unique and in the same network as the cluster
- `rootDisk` must use a physical disk path from `/dev/disk/by-path/` (not `/dev/sda` or similar). Device names can change between reboots, but physical paths remain stable.
- `rootDisk` should be the primary disk (not a partition)
- Nodes are automatically skipped if already discovered (based on BMC address)
- If a node is pending restart after cluster destroy, it will be discovered again
- The discovery process creates NMStateConfig and BareMetalHost resources to trigger discovery

**Network Configuration**:

The discovery hosts use the same network configuration variables as the main cluster:
- `defaultDNS`: DNS server for the nodes
- `defaultGateway`: Default gateway for the nodes
- `defaultPrefix`: Network prefix length (subnet mask)

These are used to configure the network interface on each discovered node.

**Discovery Process**:

1. Ensures the namespace, infraenv, and pull secret have been created in the management cluster
2. Checks for already discovered agents to avoid duplicates
3. Creates NMStateConfig, BareMetalHost, and BMC credential secret for new hosts
4. Waits for BareMetalHost to report "provisioned" state
5. Waits for agents to register

## OpenShift Version Management

`defaults/platforms.yaml` defines the OpenShift versions tested with this Enclave release. To manage the available list independently, set `openshift_versions` in the optional `config/platforms.yaml`. That list replaces the default list. If the field is omitted, the defaults remain in effect. Ansible upgrade playbooks can also read `allow_not_recommended_upgrades` from this file.

Use the override for z-stream additions or removals within minor versions already present in `defaults/platforms.yaml`. It only changes which OpenShift versions are selectable; it does not update operator catalogs or core/plugin operator versions. Do not use it alone to introduce a new minor version. See [OpenShift Version Management](OPENSHIFT_VERSION_MANAGEMENT.md) for scope and compatibility details.

### `config/platforms.yaml` (Optional Override)

Use a non-empty version list and mark exactly one version as the default:

```yaml
---
openshift_versions:
  - version: 4.20.32
  - version: 4.20.35  # z-stream in a tested minor line
  - version: 4.21.32
    default: true
```

The default version is used for the management cluster. On a fresh install, Enclave narrows the effective list to that version. For disconnected installs, only that release is mirrored and configured as an ACM install choice. In disconnected deployments, non-default versions become managed-cluster choices after `bash sync.sh` mirrors the configured list and reconciles ACM `ClusterImageSet` resources. The `enclave reconcile mgmt-cluster-version` command accepts versions from the effective list, then checks OpenShift's available update graph.

See [OpenShift Version Management](OPENSHIFT_VERSION_MANAGEMENT.md) for the contract, responsibilities, and examples.

## `config/plugins/<name>.yaml`

Plugin-specific user configuration. Each plugin that requires user input provides a `schemas/config.yaml` to document and validate its settings. See [Plugin Configuration](PLUGIN_ARCHITECTURE.md#plugin-configuration) for the full description of how plugin config files are auto-loaded.

Copy from the plugin's `.example.yaml` template before editing:

```bash
cp config/plugins/lvms.example.yaml config/plugins/lvms.yaml
```

### LVMS Configuration

#### `lvmsConfig`

**Description**: Optional device selector for the LVMS plugin. When omitted, LVMS auto-detects and uses all available disks on each node (LVMS default behaviour). Set this variable to restrict which physical disks LVMS manages.

**Type**: Dictionary (optional)

**File**: `config/plugins/lvms.yaml` (copy from `config/plugins/lvms.example.yaml`)

**Example**:
```yaml
# config/plugins/lvms.yaml
lvmsConfig:
  deviceSelector:
    optionalPaths:
      - /dev/disk/by-path/YOUR_DISK_PATH_1
```

**Notes**:
- Set in `config/plugins/lvms.yaml`, not `config/global.yaml`
- If `config/plugins/lvms.yaml` is absent, LVMS auto-detects and uses all available disks
- Use paths from `/dev/disk/by-path/` for stable device identification across reboots
- `forceWipeDevicesAndDestroyAllData` defaults to `true` (set in `plugins/lvms/defaults.yaml`)

## System Defaults (read-only)

These files are part of the repository and provide system-level defaults. They do not require user modification — override individual variables in `config/global.yaml` only when you need a non-default value.

### Operator Configuration

Operator configuration is stored in:
- `defaults/operators.yaml` - General cluster operators
- `plugins/<name>/plugin.yaml` - Storage and other plugin operators (selected via `storage_plugin` / `enabled_plugins`)

#### `operators`

**Description**: List of operators to install and configure.

**Location**: `defaults/operators.yaml`

**Type**: List of dictionaries

**Common structure**:
```yaml
operators:
  - name: operator-name
    version: 1.0.0
    channel: channel-name
    init_version: 1.0.0
    namespace: target-namespace
    source: catalog-source-name
```

**Operator fields**:

| Field | Description | Required |
|-------|-------------|----------|
| `name` | Operator package name as it appears in the catalog | Yes |
| `version` | Operator version | Yes |
| `channel` | Update channel for the operator | Yes |
| `init_version` | Lower bound of the operator versions mirrored for `fresh: false` sync/upgrade (default: `version`); it is not the installed version | No |
| `upgradeFrom` | Previous `channel` and `version` (both required), and optionally the `packages` that existed on that channel (default: every mirrored package of the operator). On `fresh: false` sync/upgrade, those packages also keep this channel, pinned to this single version. See [Channel changes for multi-package operators](#channel-changes-for-multi-package-operators) | No |
| `namespace` | Target namespace for installation. OperatorGroup is auto-created if not `openshift-operators` | No |
| `source` | Catalog source name (from oc-mirror). Must match a source created by oc-mirror | No |
| `global` | Set to `true` to configure operator to watch the entire cluster | No |
| `csvNames` | ClusterServiceVersion names for mirroring | No |
| `csvMirror` | Set to `true` to mirror packages listed in `csvNames` | No |

Core operators are defined in `defaults/operators.yaml`. Plugin operators are defined in each plugin's `plugin.yaml` under the `operators` field. See `schemas/plugin.yaml` for the full operator schema.

##### Channel changes for multi-package operators

Some operators, such as `odf-operator`, install dependency packages through
Subscriptions that OLM or the operator itself creates. Those Subscriptions stay
on the previous channel until the upgraded operator moves them. OLM resolves all
Subscriptions in a namespace together, so the filtered catalog must keep serving
the previous channel during the upgrade; otherwise no InstallPlan is produced.

When the `channel` of an operator with `csvMirror: true` changes, set
`upgradeFrom` to the `channel` and `version` pinned by the previous release:

```yaml
operators:
  - name: odf-operator
    version: 4.22.9-rhodf
    channel: stable-4.22
    init_version: 4.22.0-rhodf
    upgradeFrom:
      channel: stable-4.21
      version: 4.21.18-rhodf
      packages:
        - odf-operator
        - odf-dependencies
        # ...every package that the previous release mirrored
    csvMirror: true
    csvNames:
      - odf-operator
      - odf-dependencies
      - ocs-tls-profiles  # new in 4.22, so not in upgradeFrom.packages
      # ...
```

When the target release adds packages, list in `upgradeFrom.packages` only the
packages that existed on the previous channel; without it, every mirrored
package gets the previous channel. The previous channel holds only
`upgradeFrom.version`, so an upgrade must start from that version. Fresh
mirrors ignore `upgradeFrom`. The PR operator catalog check fails when:

- such a channel change leaves a package with a baseline pin uncovered, or
  covers it with a channel or version other than the baseline pin. This also
  applies when the previous release mirrored the package for a
  `csvMirror: true` operator and the package now has its own operator entry;
- `upgradeFrom` covers a package that has no baseline pin;
- the filtered catalog does not serve `upgradeFrom.version` in
  `upgradeFrom.channel` for a covered package;
- a package that the previous release mirrored for a `csvMirror: true`
  operator is no longer in `csvNames`. Its existing Subscription would lose its
  catalog entry, so dropping a package is not supported.

### Control Binaries

#### `mirrorRegistry` (optional consumer override)

**Location**: `config/global.yaml`

Select a mirror-registry installer without editing repository defaults. Omit this
object to keep the shipped installer and its pinned SHA256 in
`defaults/control_binaries.yaml`; no additional configuration is needed.
The example explicitly selects the current shipped release, `2.0.13`.

```yaml
mirrorRegistry:
  version: "2.0.13"
  sha256: "ea18a4eb3a4389a24d8d1eddb51f14859e133a54cb7a040c99af181f3d37d526"
```

Both fields are required when the object is present. `version` must be a quoted
`major.minor.patch` release string. `sha256` must be the selected archive's actual
SHA256: exactly 64 lowercase hexadecimal characters, without a `sha256:` prefix.
Obtain and verify the digest from a trusted release source; changing the version
without supplying the matching digest is not supported. Unknown fields, partial
overrides, and malformed values fail configuration validation before downloading.

The loader applies this selection **after** common defaults and derives the URL:
`https://mirror.openshift.com/pub/cgw/mirror-registry/<version>/mirror-registry-amd64.tar.gz`.
It supplies `sha256:<sha256>` to Ansible's downloader and preserves all other
control binaries, including `oc`, Helm, and `oc-mirror`.

This selects the archive downloaded during preparation/sync and used for a new
mirror-registry installation. It does **not** upgrade an existing registry:
installation is skipped when the `quay-app` container already exists. Follow the
supported registry upgrade procedure separately for existing installations.

#### `control_binaries`

**Description**: URLs and checksums for required binaries.

**Location**: `defaults/control_binaries.yaml`

**Type**: Dictionary

**Example**:
```yaml
control_binaries:
  openshift_client:
    url: "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/4.19.17/openshift-client-linux.tar.gz"
    checksum: "sha256:3226d9e1bc33f95eac456750c6f56c0b3b313e89e46e679a93cf24f434f153ed"
  helm:
    url: "https://developers.redhat.com/content-gateway/file/pub/openshift-v4/clients/helm/3.17.1/helm-linux-amd64"
    checksum: "sha256:ef6c04f6a748d0f1d624a94a56dc0db83f8d70a65e3dbb19e94107126efcc5fd"
  mirror_registry:
    url: "https://mirror.openshift.com/pub/cgw/mirror-registry/2.0.13/mirror-registry-amd64.tar.gz"
    checksum: "sha256:ea18a4eb3a4389a24d8d1eddb51f14859e133a54cb7a040c99af181f3d37d526"
  oc_mirror:
    url: "https://mirror.openshift.com/pub/openshift-v4/x86_64/clients/ocp/4.19.17/oc-mirror.tar.gz"
    checksum: "sha256:83a9e2a99a0600e50d0ee49a10758609a1d6e4acb0d00745098745e71516a2e9"
  opm:
    url: "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/4.21.32/opm-linux-rhel9.tar.gz"
    checksum: "sha256:097314ddec805962535c6b1bf3f3064e1a2447e2c7c26ad977a469d22ade6afd"
```

**Available binaries**:
- `openshift_client`: OpenShift CLI (`oc`)
- `helm`: Helm CLI
- `mirror_registry`: Mirror registry installer
- `oc_mirror`: oc-mirror tool for image mirroring
- `opm`: catalog inspection for `enclave debug operator-upgrade --catalog-graph`

**Notes**:
- Checksums are verified after download
- URLs should point to official Red Hat sources
- For consumer mirror-registry selection, use `mirrorRegistry` above rather than editing defaults

### RHCOS ISOs

In disconnected deployments, RHCOS ISOs are automatically extracted from OpenShift release images during the prepare phase. (Connected deployments skip this step — the Assisted Installer pulls RHCOS from its default sources.) For each version defined in `defaults/platforms.yaml`, the system:

1. Queries the release image for the `machine-os-images` component
2. Extracts the ISO from the machine-os-images container
3. Determines the ISO volume ID using `blkid`
4. Stores the ISO at `/var/www/html/rhcos-<version>-x86_64-live-iso.x86_64.iso`

**Note**: If an ISO already exists at the destination path above for a given
version, extraction is skipped for that version. To provide your own ISO
instead of extracting it from the release image, pre-place it at
`/var/www/html/rhcos-<version>-x86_64-live-iso.x86_64.iso` before running the
prepare phase.

## Complete Example

Configuration is split across multiple files. Here are complete examples for each.

### `config/global.yaml`

```yaml
# Base Configuration
workingDir: "/home/enclave"

# Cluster Configuration
baseDomain: enclave-test.nodns.in
clusterName: mgmt

# Network Configuration
apiVIP: 192.168.2.201
ingressVIP: 192.168.2.202
machineNetwork: 192.168.2.0/24
defaultDNS: 192.168.2.10
defaultGateway: 192.168.2.10
defaultPrefix: 24
rendezvousIP: 192.168.2.24
lzBmcIP: 100.64.1.10

# OpenShift Deployment Configuration (optional — uncomment only to override defaults)
# disconnected: false  # Default: true (set to false for connected deployments)
# masterMaxPods: 250 # Default: 500
# diskEncryption: true  # Default: false (set to true to enable TPM v2 encryption)
# ocMirrorLogLevel: debug  # Default: info
# ocMirrorAsyncTimeout: 28800  # Default: 28800 (8 hours)
# quayPinnedImageSetEnabled: false  # Default: true (set false to skip post-mirror pinning)
# defaultNtpServers:  # No additional servers by default
#  - YOUR_NTP_SERVER_1
#  - YOUR_NTP_SERVER_2

# Pull Secret
pullSecret: '{"auths":{"cloud.openshift.com":{...},"quay.io":{...}}}'
# pullSecretPath: "{{ workingDir }}/config/pull-secret.json"  # Default

# SSH Public Key (provide one of the two options)
# Option 1: Key content directly (useful for the wizard, avoids dealing with file paths on the remote host)
# sshPubKey: "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABgQC7... user@host"
# Option 2: Path to key file
sshPubPath: "{{ workingDir }}/.ssh/id_rsa.pub"

# Storage Plugin
storage_plugin: lvms

# To use ODF instead:
# storage_plugin: odf
# ODF plugin configuration (odfExternalConfig) goes in config/plugins/odf.yaml.

# To deploy additional plugins (addon plugins):
# enabled_plugins:
#   - lvms
#   - openshift-ai
#   - nvidia-gpu

# Plugin-specific configuration goes in config/plugins/<name>.yaml, not here.
# Example: to restrict which disks LVMS manages, create config/plugins/lvms.yaml.

# Agent Hosts (control plane nodes)
agent_hosts:
  - name: mgmt-ctl01
    macAddress: 0c:c4:7a:62:fe:ec
    ipAddress: 192.168.2.24
    redfish: 100.64.1.24
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: mgmt-ctl02
    macAddress: 0c:c4:7a:39:f5:18
    ipAddress: 192.168.2.25
    redfish: 100.64.1.25
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: mgmt-ctl03
    macAddress: 0c:c4:7a:39:ec:0c
    ipAddress: 192.168.2.26
    redfish: 100.64.1.26
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword

# Registry Configuration
quayUser: quayadmin
quayPassword: YourSecurePassword
quayBackend: RadosGWStorage
quayBackendRGWConfiguration:
  access_key: YOUR_S3_ACCESS_KEY_HERE
  secret_key: YOUR_S3_SECRET_KEY_HERE
  bucket_name: quay-bucket-name
  hostname: ocs-storagecluster-cephobjectstore-openshift-storage.apps.store.enclave-test.nodns.in
```

### `config/certificates.yaml`

```yaml
# API Certificate (for api.<clusterName>.<baseDomain>)
sslAPICertificateKey: |
  -----BEGIN PRIVATE KEY-----
  ...
  -----END PRIVATE KEY-----

sslAPICertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate CA, if applicable)
  -----END CERTIFICATE-----

# Ingress Certificate (for *.apps.<clusterName>.<baseDomain>)
sslIngressCertificateKey: |
  -----BEGIN PRIVATE KEY-----
  ...
  -----END PRIVATE KEY-----

sslIngressCertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate CA, if applicable)
  -----END CERTIFICATE-----

# Root CA Certificate
sslCACertificate: |
  -----BEGIN CERTIFICATE-----
  ...
  -----END CERTIFICATE-----
```

### `config/cloud_infra.yaml`

```yaml
discovery_hosts:
  - name: node01
    macAddress: 0c:c4:7a:d3:bc:30
    ipAddress: 192.168.2.21
    redfish: 100.64.1.21
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
```

### `config/plugins/lvms.yaml` (optional)

Only needed when you want to restrict which disks LVMS manages. Copy from `config/plugins/lvms.example.yaml`.

```yaml
lvmsConfig:
  deviceSelector:
    optionalPaths:
      - /dev/disk/by-path/pci-0000:00:1f.2-ata-1
```

If this file is absent, LVMS auto-detects and uses all available disks.

## Security Best Practices

1. **Restrict file permissions**:
   ```bash
   chmod 600 config/global.yaml config/certificates.yaml config/cloud_infra.yaml
   ```

2. **Use strong passwords** for:
   - Redfish credentials
   - Quay admin password
   - Registry access keys

3. **Rotate certificates** before expiration

4. **Keep pull secrets secure** - never commit to version control

## Validation

Before running the deployment, validate your configuration:

1. **Network connectivity**:
   ```bash
   ping $apiVIP
   ping $ingressVIP
   for host in ${agent_hosts[@]}; do ping $host.redfish; done
   ```

2. **DNS resolution**:
   ```bash
   nslookup api.$clusterName.$baseDomain
   nslookup $quayHostname
   ```

3. **Redfish API access**:
   ```bash
   curl -k -u $redfishUser:$redfishPassword \
     https://$redfish_ip/redfish/v1/Systems/1
   ```

4. **File paths**:
   ```bash
   test -d $workingDir || mkdir -p $workingDir
   test -f pull-secret.json || echo "Pull secret missing"
   ```
