# Enclave Lab Deployment Guide

## Directional node network validation

Phase 3 checks TCP paths **from each node**, not just from the Landing Zone.
Before releasing the installation gate, disconnected installations require
node-to-`quayHostname:8443` connectivity. Connected installations skip that mirror;
the optional Landing Zone HTTP/80 service is not made a node requirement.
API, etcd, and ingress paths are explicitly NOT TESTED until after installation.

After install-complete, checks cover each node to API VIP/6443 and ingress
VIP/80,443, plus each control-plane node to every other peer on 2379 and 2380.
The supported topology is the existing three control-plane nodes. Addresses come
from matched Assisted host inventory before install and Kubernetes InternalIP
after install, restricted to `machineNetwork`; ambiguous mapping is NOT TESTED.
The helper uses the controller's SSH client as `core`, with BatchMode, bounded
connection/command timeouts, standard `ansible_ssh_common_args` and explicit
`ansible_ssh_private_key_file` (or `ansible_private_key_file`) when provided.
An existing private counterpart of `sshPubPath` is used otherwise; if none
exists, normal SSH default identities/ssh-agent are tried. Public key content
does not manufacture a private key. Establish trusted host keys/SSH access
before validation; no keys or arbitrary test listeners are created.

The directed matrix reports PASS for successful node-origin TCP connections,
FAIL for failed connectivity with listener evidence, and NOT TESTED when SSH,
addresses, or destination listener readiness cannot be established. Listener
inspection is read-only; a connection failure is not proof of a firewall fault.
Applicable FAIL/NOT TESTED results exit unsuccessfully; pre-install results
prevent automatic gate release. Deferred pre-install services do not fail that
stage. Each SSH command has a ten-second wall-clock limit and each node TCP
attempt a four-second limit. The fixed three-node topology bounds the complete
post-install matrix to a single 630-second wall-clock command budget, including
one shared 30-second listener-readiness retry budget. Only confirmed missing
post-install listeners are retried; input, SSH and proven path failures are not
retried as readiness. Persistent absence remains NOT TESTED and fails validation.
Listener evidence requires destination address ownership and a matching bind or
same-family wildcard and unambiguous ownership; unrelated, loopback or wrong-family bindings do not prove
service readiness. Missing or ambiguous destination ownership is NOT TESTED,
not a confirmed listener gap eligible for readiness retries.
Successful connections need no listener inspection.
Normal Ansible output contains only fixed status and allowlisted reason-code counts,
grouped as `applicable`, `deferred`, and `excluded`. `address_missing` and
`address_ambiguous` describe source/destination selection; `ssh_unavailable` and
`command_unavailable` describe access/prerequisites; `destination_unresolved`,
`ownership_unknown`, and `listener_unready` describe destination evidence.
`connected` and `path_failed` describe tested paths, not firewall attribution.
`input_invalid` and `unknown` never expose arbitrary input or exception text.
Three deferred preinstall service rows do not block the gate; applicable NOT TESTED
rows still do. The rendezvous uses the standard SSH implementation through a private
display wrapper, preserving its existing SSH options while hiding verbose connection
traces. Sensitive module actions also suppress controller-side module argument and
environment traces, including internal debug and separately configured log verbosity;
their builtin action, connection, and result semantics are preserved. Sensitive tasks
also use `no_log`. The playbook-local `local` connection adapter inherits the builtin
local transport and suppresses only connection-fact DEBUG traces, which otherwise
expose configured SSH identity aliases before actions run. Explicitly selecting
`ansible.builtin.local` bypasses that adapter; use the normal `local` selection.
Do not enable Ansible debuggers or debugger callbacks in routine automation or CI.
The explicit operator-only task-debugger procedure below is a private, temporary
exception; never record its transcript in normal logs or leave it enabled.

### Private input collection and replay (both stages)

Collection is opt-in and runs in the shared network task before the probe, so a
failed matrix still leaves its diagnostic input available. On the **controller**, as
the same account that runs Ansible, create a private parent outside the checkout,
working directory, and every CI artifact collection path:

```bash
umask 077
mkdir -m 700 /private/operator-network-inputs
```

Use an existing private parent location accessible to that account (replace the
example absolute path). In an operator-only vars file, add:

```yaml
network_validation_capture_dir: "/private/operator-network-inputs/{{ network_validation_stage }}"
```

Supply that vars file to the **same deployment invocation** using `-e @/private/operator-vars.yaml`.
The `pre_install_validate_plugins.yaml` caller captures configured `agent_hosts` and
the actual Assisted Service `discovered_hosts` inventory at **preinstall**. The
`wait_for_deployment.yaml` caller captures the same configured hosts and the queried
Kubernetes Node InternalIP inventory at **postinstall**. Each stage also captures
the exact machine network, disconnected flag, mirror, API VIP, and ingress VIP.
Only fields consumed by address selection are retained from host/inventory objects;
tokens, kubeconfigs, private keys and SSH arguments are not captured.

Each capture must create a **new** stage directory (0700) containing `input.json`
(0600), owned by the controller account. The existing parent must be owned by that
account and exactly 0700. Symlink components, relative/traversing paths, existing
files/directories and ambiguous destinations are refused. A failed capture stops
the play with a fixed error; an old file must never be treated as fresh input.
For another attempt, use a new private parent, or remove the previous capture
after investigating it. No capture location or input is printed or automatically
added to diagnostics. Capture refuses destinations inside this checkout (including
`ci/logs`, `ci/diagnostics` and `artifacts`) or the deployment's `workingDir`,
including paths resolving into those trees. Use a separate private parent outside
all checkout, working, and custom archive/upload trees. A custom collector must
never include that parent; the tool cannot discover arbitrary external upload roots.

Replay on the same controller with the same SSH agent, known-hosts configuration,
DNS context and deployment interpreter. Obtain the **matrix task's** values, not
the dynamically added `rendezvous` host's fallback options:

1. Before this diagnostic deployment attempt, temporarily add `debugger: always`
   alongside `no_log: true` to **Prepare protected stage-specific network input**
   in `playbooks/tasks/validate_network_paths.yaml`. Do not commit this operator
   edit. This is shared by preinstall and postinstall in `03-deploy.yaml`, through
   `pre_install_validate_plugins.yaml` and `wait_for_deployment.yaml` respectively.
2. In an unrecorded, private interactive terminal, repeat the original deployment
   invocation, including its original inventory, extra-vars, tags, SSH CLI flags,
   environment and `ANSIBLE_CONFIG`, plus the capture vars file above. Retain
   original task/play/host variables and config files. Disable shell tracing and
   terminal/session recording. For this operator session only, set
   `ANSIBLE_ENABLE_TASK_DEBUGGER=true`, `ANSIBLE_LOG_PATH=/dev/null`,
   `ANSIBLE_CALLBACKS_ENABLED=ansible.builtin.default`,
   `ANSIBLE_STDOUT_CALLBACK=ansible.builtin.default`,
   `ANSIBLE_DEBUG=false`, `ANSIBLE_VERBOSITY=0`; omit verbosity CLI flags. Do not
   redirect this private debugger transcript to routine deployment/CI logs.
3. At each stage's debugger stop, use these exact debugger commands (tested with
   ansible-core 2.21.5, whose debugger exposes `result.utr`). They expose
   only deliberately requested values in that private terminal, not topology:

   ```text
   network_input = __import__('json').loads(result.utr.as_result_dict()['ansible_facts']['_network_validation_input'])
   network_values = [task_vars['network_validation_stage'], task_vars['ansible_playbook_python'], network_input['ssh_args'], network_input['ssh_key'], network_input['ssh_public_key_path']]
   assert all(isinstance(value, str) and all(character.isprintable() for character in value) for value in network_values), 'Private replay refused: non-printable value; stop'
   print(network_values[0])
   print(network_values[1])
   print(network_values[2])
   print(network_values[3])
   print(network_values[4])
   c
   ```

   Keep the interpreter and three **resolved** values privately for that stage;
   enter the printed values exactly, including literal quotes and backslashes.
   Do not strip quotes, evaluate Python representations, or substitute defaults.
   These are Python `print(...)` commands supported by the task debugger, not its
   `p`/`pprint` representation formatter. Long values may visually wrap in the
   terminal; visual wrapping is not an embedded newline. If the assertion or any
   command fails, stop before printing or replaying; newline/control-containing
   values are not supported by this single-line private procedure. An empty resolved
   string means `empty`, not an invitation to substitute rendezvous defaults.
   `ssh_args` uses builtin SSH precedence: matrix-scoped
   `ansible_ssh_common_args` (even explicitly empty), then CLI `--ssh-common-args`
   (even empty), environment `ANSIBLE_SSH_COMMON_ARGS`, active config
   `[ssh_connection] ssh_common_args`, then empty default. Key selection here is
   `ansible_ssh_private_key_file`, else `ansible_private_key_file`, else empty;
   public-key path is `sshPubPath`, else empty. All are evaluated in the original
   matrix task, after the actual `common/load-vars.yaml` defaults/config loading.
   The resolver returns a protected registered result, not an `ansible_facts`
   value; it works with either fact-injection policy and does not cache SSH options.
   The prepared input uses builtin noncacheable `set_fact`; do not add `cacheable`.
   `Makefile` uses `AP=ansible-playbook` and `AP_FLAGS`; `setup_ansible.sh` installs
   that executable via `uv tool install . --with-executables-from ansible-core`.
   Neither PATH `python3` nor a guessed uv/venv location proves its interpreter.
4. Continue to create the fresh capture at each stage, then remove only the
   temporary `debugger: always` edit and restore logging settings before routine
   deployment. No SSH options, identity paths or credentials are added to
   `input.json`. If the original invocation/settings cannot be reproduced, stop:
   a replay with guessed settings is not equivalent evidence.

From the repository root, run the following interactively, **not in CI**, once
for each captured stage. Supply the exact interpreter obtained above and that
stage's resolved values. Hidden `unset`/`empty`/`value` prompts distinguish omission
from an explicit empty string; for the resolved strings above use `empty` or
`value`. SSH user remains `core`. Do not introduce SSH trust overrides. Output is
created exclusively as `matrix.json` inside that private stage directory;
existing output is refused.

```bash
set +x
IFS= read -r -s -p 'Original controller interpreter: ' network_python </dev/tty || { printf 'Private replay refused.\n'; exit 2; }
printf '\n' >/dev/tty
test -x "$network_python" || { printf 'Private replay refused.\n'; unset network_python; exit 2; }
"$network_python" - 2>/dev/null <<'PY'
import getpass
import json
import os
import stat
import subprocess
import sys
import warnings
from pathlib import Path

os.umask(0o077)
warnings.simplefilter("error", getpass.GetPassWarning)
directory_fd = None
try:
    directory = Path(getpass.getpass("Fresh stage capture directory: "))
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError
    directory_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    for component in directory.parts[1:]:
        child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=directory_fd)
        os.close(directory_fd)
        directory_fd = child
    info = os.fstat(directory_fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError
    descriptor = os.open("input.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    with os.fdopen(descriptor) as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError
        config = json.load(source)
    for field in ("ssh_args", "ssh_key", "ssh_public_key_path"):
        mode = getpass.getpass(field + " (unset/empty/value): ")
        if mode == "empty":
            config[field] = ""
        elif mode == "value":
            config[field] = getpass.getpass(field + " (exact original resolved value): ")
        elif mode != "unset":
            raise ValueError
        if not all(character.isprintable() for character in config.get(field, "")):
            raise ValueError
    config["ssh_user"] = "core"
    descriptor = os.open("matrix.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory_fd)
    with os.fdopen(descriptor, "wb") as output:
        result = subprocess.run(
            [sys.executable, "scripts/validation/network_matrix.py"],
            input=json.dumps(config).encode(), stdout=output,
            stderr=subprocess.DEVNULL, check=False,
        )
    print("Private matrix recorded; exit status:", result.returncode)
    sys.exit(result.returncode)
except (OSError, ValueError, TypeError, KeyError, EOFError, KeyboardInterrupt, getpass.GetPassWarning):
    print("Private replay refused or failed; no input or path logged.")
    sys.exit(2)
finally:
    if directory_fd is not None:
        os.close(directory_fd)
PY
network_replay_rc=$?
unset network_python
(exit "$network_replay_rc")
```

Inspect `input.json` and `matrix.json` only in a private operator session. Both are
topology-bearing diagnostic data, not normal logs or public attachments. Remove both
files, then their stage directories and the private parent when no longer needed;
remove the opt-in setting before returning to routine deployment. Never upload them
with CI diagnostics. Collection/replay is instrumentation, not a proven fix for an
observed live network failure.
No firewall rules or service state are modified. This is a TCP path
check, not application health, TLS authentication, or certification of all
OpenShift network requirements. Production-script lint and formatting remain part
of `make -f Makefile.ci validate-network-script` and normal CI validation.

This guide provides comprehensive documentation for deploying the Enclave Lab environment using Ansible. The deployment automates the installation of an OpenShift Container Platform (OCP) cluster with various operators and post-installation configurations.

## Table of Contents

1. [Overview](#overview)
2. [What Gets Deployed](#what-gets-deployed)
3. [Prerequisites](#prerequisites)
4. [Configuration](#configuration)
5. [Deployment Workflow](#deployment-workflow)
6. [Configuration Examples](#configuration-examples)
7. [Discovering New Nodes](#discovering-new-nodes)
8. [Troubleshooting](#troubleshooting)

## Overview

The Enclave Lab deployment automates the following:

- **Mirror Registry Setup**: Deploys a local Quay registry for air-gapped or disconnected environments
- **OpenShift Installation**: Deploys an OCP cluster using the Agent-Based Installer (ABI)
- **Hardware Configuration**: Configures bare metal servers using BareMetalOperator and Ironic
- **Operator Installation**: Installs and configures multiple Red Hat operators
- **Post-Install Configuration**: Applies SSL certificates and other cluster configurations
- **Application Deployment**: Deploys custom partner applications

## What Gets Deployed

### 1. Mirror Registry (Quay)

A local container registry is deployed using `mirror-registry` to serve as an internal mirror for:
- OpenShift release images
- Operator catalog images
- Additional container images

**Location**: Deployed as a Podman container on the deployment host

### 2. OpenShift Container Platform Cluster

A full OCP cluster is deployed using the Agent-Based Installer with:
- **Control Plane**: 3 control plane nodes (configurable)
- **Compute Nodes**: 0 compute nodes by default (configurable)
- **Network Configuration**: Custom networking with VIPs for API and Ingress
- **Installation Method**: Agent-Based Installer (ABI) using ISO boot

### 3. Operators

The following Red Hat operators are automatically installed and configured:

| Operator | Namespace | Purpose |
|----------|-----------|---------|
| **Quay Operator** | `quay-enterprise` | Container registry management |
| **Multicluster Engine** | `multicluster-engine` | Cluster lifecycle management |
| **Advanced Cluster Management** | `open-cluster-management` | Multi-cluster management |
| **Cincinnati Operator** | `openshift-update-service` | Update service for cluster upgrades |
| **OpenShift GitOps** | `openshift-gitops-operator` | GitOps workflow management (ArgoCD) |
| **OpenShift Pipelines** | `openshift-pipelines` | CI/CD pipeline automation |
| **NetObserv Operator** | `openshift-netobserv-operator` | Network observability |
| **Cluster Logging** | `openshift-logging` | Cluster log collection and forwarding |
| **Loki Operator** | `openshift-operators-redhat` | Log storage backend |
| **Red Hat OADP** | `open-cluster-management-backup` | Backup and restore operations |
| **OpenShift Cert Manager** | `cert-manager-operator` | Certificate management |
| **Cluster Observability** | `openshift-cluster-observability-operator` | Monitoring and observability |
| **External Secrets Operator** | `external-secrets-operator` | External secrets management |
| **Compliance Operator** | `openshift-compliance` | Compliance scanning and remediation |
| **MetalLB Operator** | `metallb-system` | Load balancer for bare metal |

**Note:** Storage operators (LVMS, ODF) and addon operators (e.g., OpenShift AI) are managed via the plugin system, not through the core operator list. See [Plugin Architecture](PLUGIN_ARCHITECTURE.md).

### 4. Post-Install Configuration

- **SSL Certificates**: Custom TLS certificates for API server and Ingress
- **Registry Configuration**: Image registry and pull secret configuration
- **Custom Applications**: Partner specific applications

## Prerequisites

### Hardware Requirements

- **Deployment Host**: RHEL 10 system with:
  - Internet access (for initial downloads)
  - Sufficient disk space for container images and ISO files
  - Root or sudo access
  - Podman installed

- **Bare Metal Servers**:
  - Minimum 3 servers for control plane
  - Redfish-compatible BMC with:
    - **Minimum**: Redfish 1.6.0 (VirtualMedia 1.3.0 schema)
    - **Recommended**: Redfish 1.13.0+ for full feature support (Firmware Updates, TLS Cert Injection)
    - **Tested configurations**: See [OpenShift IPI Firmware Requirements](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/installing_on_bare_metal/installer-provisioned-infrastructure#ipi-install-firmware-requirements-for-installing-with-virtual-media_ipi-install-prerequisites) for validated HP, Dell, and Cisco firmware versions
    - **Note**: Redfish version alone doesn't guarantee compatibility—implementation quality varies significantly by vendor
  - Network connectivity to deployment host
  - Boot from ISO capability (via Redfish virtual media)

#### Hardware Compatibility

**Secure Boot Support**:
- Requires 10th-gen HPE or 13th-gen Dell with firmware ≥ 2.75.75.75
- Older generations may have compatibility issues with Secure Boot enabled

**Recommended Baseline**:
- HPE: iLO7 (10th gen+)
- Dell: iDRAC9 or iDRAC10 (15th gen+)
- Cisco/Lenovo/Supermicro/Fujitsu: Equivalent generation and Redfish support

**Important**: Each vendor (HP, Dell, Cisco, Lenovo, Supermicro, Fujitsu) implements Redfish differently with vendor-specific quirks. For tested configurations, consult the [OpenShift IPI firmware requirements](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/installing_on_bare_metal/installer-provisioned-infrastructure#ipi-install-firmware-requirements-for-installing-with-virtual-media_ipi-install-prerequisites).

### Software Requirements

The following dependencies are automatically installed by the setup scripts (`setup_env.sh` and `setup_ansible.sh`) when you run `bootstrap.sh`:

- **System Packages** (installed via `setup_env.sh`):
  - `python3-pip`: Python package manager
  - `ansible-core`: Ansible automation tool
  - `podman`: Container runtime for mirror registry
  - `tar`: Archive utility
  - `nmstate`: Network state management
  - `httpd`: HTTP server for serving ISO files
  - `curl`: HTTP client
  - `dnsmasq`: DNS and DHCP server
  - `openssl`: SSL/TLS toolkit
  - `bind-utils`: DNS validation tools (dig, nslookup, etc.) - required for DNS validation

- **Ansible Collections** (installed via `setup_ansible.sh`):
  - `containers.podman`: Podman container management
  - `kubernetes.core`: Kubernetes resource management
  - `community.crypto`: Cryptographic operations

- **Python Packages** (installed via `setup_ansible.sh`):
  - `kubernetes==33.1.0`: Kubernetes Python client

- **SSH Keys**: Generated automatically if not present

**Note**: The `validations.sh` script (run during bootstrap) performs DNS validation using `dig` from `bind-utils`. It validates:
- `api.{{ clusterName }}.{{ baseDomain }}` resolves to the configured `apiVIP`
- `apps.{{ clusterName }}.{{ baseDomain }}` resolves to the configured `ingressVIP`
- `*.apps.{{ clusterName }}.{{ baseDomain }}` (wildcard) resolves to the configured `ingressVIP`
- `mirror.{{ baseDomain }}` resolves to an IP address that exists on the deployment host (Landing Zone)

### Network Requirements

- **Management Network**: For Redfish API access to BMCs
- **Provisioning Network**: For ISO boot and cluster installation
- **VIPs**: Virtual IPs for API and Ingress (must be in the same subnet)

#### Firewall / Port Requirements

The Landing Zone (deployment host) runs several services that bare metal
nodes, BMCs, and the cluster itself must be able to reach. If `firewalld`
(or another host firewall) is enabled on the Landing Zone, open the
following ports:

**HTTP Servers on Landing Zone**:

The Landing Zone runs two separate HTTP services:

1. **System httpd (port 80)**: Installed during bootstrap (`setup_env.sh`). Serves RHCOS discovery ISOs from `/var/www/html/` for manual downloads and optional discovery workflows.

2. **Metal3 httpd (ports 6180/6183)**: Deployed automatically as part of the Ironic pod during cluster installation. Serves the Agent-Based Installer ISO to BMCs via Redfish virtual media for cluster deployment.

Both services must be accessible from the appropriate networks (see port table below).

| Service | Port | Protocol | Direction | Notes |
|---------|------|----------|-----------|-------|
| SSH | 22 | TCP | Inbound to LZ | Administrative access |
| DNS (`dnsmasq`) | 53 | TCP/UDP | Inbound to LZ from cluster nodes and BMCs | Resolves `api.*`/`apps.*`/mirror hostnames; matches `defaultDNS` |
| DHCP (`dnsmasq`) | 67, 68 | UDP | Inbound to LZ from the provisioning network | Only if `dnsmasq` provides DHCP on that network |
| Ironic API | 6385 | TCP | Inbound to LZ from cluster nodes / BMO controller | BareMetalHost provisioning and inspection |
| Ironic HTTP (ISO/vmedia) | 6180 | TCP | Inbound to LZ from BMCs | Serves the boot ISO for virtual media |
| Ironic vmedia (TLS) | 6183 | TCP | Inbound to LZ from BMCs | Only when `ironicHTTPSCertificate`/`ironicHTTPSKey` are configured |
| Redfish | 443 (or as configured) | TCP | Outbound from LZ to each BMC | Port comes from the `redfish` field (`ip` or `ip:port`) per host in `config/cloud_infra.yaml` |
| Mirror registry (Quay) | 8443 | TCP | Inbound to LZ from cluster nodes | Image pulls/pushes against `quayHostname:8443` |
| OCP API | 6443 | TCP | Outbound from LZ to the cluster `apiVIP` | Used by the Ansible controller (`oc`/`KUBECONFIG`) and by the BMO/Ironic controllers reconciling `BareMetalHost` objects after install |
| NTP | 123 | UDP | Inbound to LZ from cluster nodes | Only if `defaultNtpServers` points at the Landing Zone |

**Example `firewalld` configuration**:

Do not add these ports to the default zone — that opens them on every
interface, including any uplink/external network. Scope them to the zone
bound to the provisioning-network interface instead:

```bash
# Identify the zone already bound to the provisioning-network interface
# (adjust the interface name for your environment)
PROVISIONING_ZONE=$(sudo firewall-cmd --get-zone-of-interface=<provisioning-interface>)

sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=22/tcp
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=53/tcp --add-port=53/udp
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=67/udp --add-port=68/udp
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=6385/tcp
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=6180/tcp
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=8443/tcp

# Only if ironicHTTPSCertificate/ironicHTTPSKey are configured:
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=6183/tcp

# Only if defaultNtpServers points cluster nodes at the Landing Zone:
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" --add-port=123/udp

sudo firewall-cmd --reload
```

For tighter scoping than a zone-wide port, restrict by source CIDR with a
rich rule instead — this is the preferred approach where the provisioning
and management networks share a zone:

```bash
sudo firewall-cmd --permanent --zone="${PROVISIONING_ZONE}" \
  --add-rich-rule='rule family=ipv4 source address=100.64.0.0/16 port port=6385 protocol=tcp accept'
```

**Validating connectivity** after configuring the firewall:

```bash
# From the Landing Zone: review active firewalld rules
sudo firewall-cmd --list-all-zones

# From a cluster node: confirm DNS resolution against the Landing Zone
dig api.<clusterName>.<baseDomain> @<defaultDNS>

# From a cluster node: confirm the mirror registry is reachable
curl -sk https://<quayHostname>:8443/v2/ -o /dev/null -w '%{http_code}\n'

# From the BMC network: confirm Ironic vmedia is reachable
curl -sk https://<lzBmcIP>:6183/ -o /dev/null -w '%{http_code}\n'
```

## Configuration

Configuration is split across multiple files for better organization:

### Configuration Structure

**`config/global.yaml`** — main configuration file:
1. **Base Configuration**: Working directory, cluster name, domain
2. **Network Configuration**: VIPs, network ranges, DNS, gateway
3. **Registry Configuration**: Quay settings, backend storage
4. **Hardware Configuration**: Redfish credentials, host definitions

**`config/certificates.yaml`** — SSL certificate configuration:
- API server certificate and private key
- Ingress (wildcard) certificate and private key

**Default configuration files** (in `defaults/` directory):
- `defaults/operators.yaml` - General cluster operators
- `defaults/platforms.yaml` - Available OpenShift versions
- `defaults/deployment.yaml` - Deployment behavior defaults
- `defaults/k8s.yaml` - Kubernetes resource defaults
- `defaults/control_binaries.yaml` - Binary URLs and checksums (oc, helm, etc.)
- `defaults/catalogs.yaml` - Operator catalog source name mappings
- `defaults/mirror_registry.yaml` - Quay hostname and CA path defaults
- `defaults/quay_operator.yaml` - Quay feature flags and backend storage defaults

**User configuration overrides** (optional):
- `config/platforms.yaml` - OpenShift version list override ([version management guide](OPENSHIFT_VERSION_MANAGEMENT.md))

**Note:** Storage operators (LVMS, ODF) are configured via the plugin system in `plugins/<name>/plugin.yaml`. See [Plugin Architecture](PLUGIN_ARCHITECTURE.md).

All configuration files in the `defaults/` directory are automatically loaded by the phase playbooks at runtime. Optional user configuration files in `config/` are loaded when present.

## Deployment Workflow

The deployment is split into seven phase playbooks (orchestrated by `playbooks/main.yaml`):

```text
Phase 1: Prepare (01-prepare.yaml)
  Download binaries and RHCOS content
         ↓
Phase 2: Mirror (02-mirror.yaml)          ← disconnected only
  Deploy mirror registry, mirror images
         ↓
Phase 3: Deploy (03-deploy.yaml)
  Generate ISO, boot servers via Redfish, wait for cluster install
         ↓
Phase 4: Post-Install (04-post-install.yaml)
  Apply SSL certificates, configure registry, cluster settings
         ↓
Phase 5: Operators (05-operators.yaml)
  Install and configure cluster operators
         ↓
Phase 6: Day-2 (06-day2.yaml)
  Clair, ACM policies, model config, plugin deployment
         ↓
Phase 7: Discovery (07-configure-discovery.yaml)
  Configure hardware discovery for additional nodes
```

### Bootstrap

Before running the deployment phases, run `bootstrap.sh` to:
- Validate configuration
- Install system packages and Ansible dependencies
- Set up the environment

### Phase Details

See the [Running Individual Phases](#running-individual-phases) section for the exact `make` and `ansible-playbook` commands for each phase.

## Configuration Examples

### Content sync

Sync content in existing environment by running `bash sync.sh`.

This script will perform:

1. **Mirror Registry** (`mirror-registry` tag):
   - Deploys Quay registry container (if not deployed)
   - Configures pull secrets
   - Mirrors OpenShift and operator images (quay.io -> lz)

2. **Quay Disconnected** (`quay-disconnected` tag):
   - Mirrors OpenShift and operator images (lz -> quay-enterprise)

3. **ACM ClusterImageSets** (`acm-cis` tag):
   - Reconciles ClusterImageSets based on mirrored OpenShift versions.

### Basic Cluster Configuration

```yaml
# Base configuration
workingDir: "/home/enclave"
baseDomain: enclave-test.nodns.in
clusterName: mgmt

# Network configuration
apiVIP: 192.168.2.201
ingressVIP: 192.168.2.202
machineNetwork: 192.168.2.0/24
defaultDNS: 192.168.2.10
defaultGateway: 192.168.2.10
defaultPrefix: 24
```

### Hardware Configuration

```yaml
# Web server for ISO serving
lzBmcIP: 100.64.1.10  # IP address of deployment host on provisioning network

# Agent hosts (control plane nodes)
agent_hosts:
  - name: mgmt-ctl01
    macAddress: 0c:c4:7a:62:fe:ec
    ipAddress: 192.168.2.24
    redfish: 100.64.1.24  # BMC IP address
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
  - name: mgmt-ctl02
    macAddress: 0c:c4:7a:39:f5:18
    ipAddress: 192.168.2.25
    redfish: 100.64.1.25
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
  - name: mgmt-ctl03
    macAddress: 0c:c4:7a:39:ec:0c
    ipAddress: 192.168.2.26
    redfish: 100.64.1.26
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"

# Rendezvous IP (first control plane node)
rendezvousIP: 192.168.2.24
```

### Advanced Network Configuration (Optional)

For complex network setups like bonding, VLANs, or multiple interfaces, use `mapInterfaces` and `networkConfig` instead of the simple `macAddress`/`ipAddress` approach:

```yaml
agent_hosts:
  # Host with bonding configuration
  - name: mgmt-ctl01
    redfish: 100.64.1.24
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    mapInterfaces:
      - name: eno1
        macAddress: "0c:c4:7a:62:fe:ec"
      - name: eno2
        macAddress: "0c:c4:7a:62:fe:ed"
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

  # Host with simple configuration (can be mixed)
  - name: mgmt-ctl02
    macAddress: 0c:c4:7a:39:f5:18
    ipAddress: 192.168.2.25
    redfish: 100.64.1.25
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
```

**Notes**:
- When using `networkConfig`, the `macAddress` and `ipAddress` fields are not required
- `mapInterfaces` maps interface names to MAC addresses for the agent installer
- `networkConfig` follows the [nmstate](https://nmstate.io/) format
- You can mix hosts with simple and advanced configurations in the same list

### Registry Configuration

```yaml
# Quay registry settings
quayUser: quayadmin
quayPassword: YourSecurePassword
# quayHostname is auto-derived as "mirror.{{ baseDomain }}" — override only if needed

# Quay backend storage (using Ceph/RadosGW)
quayBackend: RadosGWStorage
quayBackendRGWConfiguration:
  access_key: YOUR_ACCESS_KEY
  secret_key: YOUR_SECRET_KEY
  bucket_name: quay-bucket-name
  hostname: ocs-storagecluster-cephobjectstore-openshift-storage.apps.store.enclave-test.nodns.in
  # is_secure, port, and storage_path have defaults in defaults/quay_operator.yaml
  # Uncomment only to override
  # minimum_chunk_size_mb: YOUR_MIN_CHUNK_SIZE_MB  # Default: 100
  # maximum_chunk_size_mb: YOUR_MAX_CHUNK_SIZE_MB  # Default: 500

# Pull secret (combines public and internal registry secrets) - can be downloaded from https://console.redhat.com/openshift/downloads
pullSecret: {"auths":{"cloud.openshift.com":{"auth":"...","email":"..."},"quay.io":{"auth":"...","email":"..."}}}
```

### Operator Configuration

Operators are configured in `defaults/operators.yaml`:

```yaml
operators:
  # Container Registry
  - name: quay-operator
    channel: stable-3.18
    namespace: quay-enterprise

  # Advanced Cluster Management
  - name: advanced-cluster-management
    channel: release-2.15
    namespace: open-cluster-management

  # OpenShift GitOps (ArgoCD)
  - name: openshift-gitops-operator
    channel: gitops-1.19
    namespace: openshift-gitops-operator

  # OpenShift Pipelines (Tekton)
  - name: openshift-pipelines-operator-rh
    channel: pipelines-1.20
    namespace: openshift-pipelines

  # Network Observability
  - name: netobserv-operator
    channel: stable
    namespace: openshift-netobserv-operator

  # Backup and Restore
  - name: redhat-oadp-operator
    channel: stable
    namespace: open-cluster-management-backup

  # Certificate Manager
  - name: openshift-cert-manager-operator
    channel: stable-v1
    namespace: cert-manager-operator
  # ... and more (see defaults/operators.yaml for full list)
```

### SSL Certificate Configuration

Place these values in `config/certificates.yaml`:

```yaml
# API Server Certificate
sslAPICertificateKey: |
  -----BEGIN EC PRIVATE KEY-----
  ...
  -----END EC PRIVATE KEY-----

sslAPICertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate CA, if applicable)
  -----END CERTIFICATE-----

# Ingress Certificate (for *.apps domain)
sslIngressCertificateKey: |
  -----BEGIN EC PRIVATE KEY-----
  ...
  -----END EC PRIVATE KEY-----

sslIngressCertificateFullChain: |
  -----BEGIN CERTIFICATE-----
  ... (server certificate)
  -----END CERTIFICATE-----
  -----BEGIN CERTIFICATE-----
  ... (intermediate CA, if applicable)
  -----END CERTIFICATE-----

# Root CA certificate
sslCACertificate: |
  -----BEGIN CERTIFICATE-----
  ... (root CA certificate)
  -----END CERTIFICATE-----
```

### Content Configuration

Content is configured in separate files under `defaults/`:

**`defaults/control_binaries.yaml`** - Control binaries (oc, helm, mirror-registry, oc-mirror, opm):
```yaml
control_binaries:
  openshift_client:
    url: "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/4.19.17/openshift-client-linux.tar.gz"
    checksum: "sha256:..."
  helm:
    url: "https://developers.redhat.com/content-gateway/file/pub/openshift-v4/clients/helm/3.17.1/helm-linux-amd64"
    checksum: "sha256:..."
  mirror_registry:
    url: "https://developers.redhat.com/content-gateway/file/pub/openshift-v4/clients/mirror-registry/1.3.11/mirror-registry.tar.gz"
    checksum: "sha256:..."
  oc_mirror:
    url: "https://mirror.openshift.com/pub/openshift-v4/x86_64/clients/ocp/4.19.17/oc-mirror.tar.gz"
    checksum: "sha256:..."
  opm:
    url: "https://mirror.openshift.com/pub/openshift-v4/clients/ocp/4.21.32/opm-linux-rhel9.tar.gz"
    checksum: "sha256:..."
```

## Detailed Configuration Reference

### Network Configuration

| Variable | Description | Example |
|----------|-------------|---------|
| `baseDomain` | Base domain for the cluster | `enclave-test.nodns.in` |
| `clusterName` | Short name of the cluster | `mgmt` |
| `apiVIP` | Virtual IP for API server | `192.168.2.201` |
| `ingressVIP` | Virtual IP for Ingress | `192.168.2.202` |
| `machineNetwork` | Network CIDR for cluster nodes | `192.168.2.0/24` |
| `defaultDNS` | DNS server IP | `192.168.2.10` |
| `defaultGateway` | Default gateway IP | `192.168.2.10` |
| `defaultPrefix` | Network prefix length | `24` |
| `rendezvousIP` | IP of first control plane node | `192.168.2.24` |

### Hardware Configuration

| Variable | Description | Example |
|----------|-------------|---------|
| `redfishUser` | Redfish API username | `admin` |
| `redfishPassword` | Redfish API password | `YourPassword` |
| `lzBmcIP` | IP address serving ISO files | `100.64.1.10` |
| `agent_hosts` | List of control plane nodes | See example above |

Each `agent_hosts` entry requires:
- `name`: Hostname for the node
- `macAddress`: MAC address for network identification (not required if using `networkConfig`)
- `ipAddress`: Static IP address for the node (not required if using `networkConfig`)
- `redfish`: BMC IP address for Redfish API
- `rootDisk`: Physical disk path for root filesystem (e.g., `/dev/disk/by-path/pci-0000:0011.4-ata-1.0`). **Important**: Use physical connection paths from `/dev/disk/by-path/` instead of `/dev/sda` as device names can change between reboots. **Disk Preparation**: The installer automatically repartitions and rewrites the target disk—no manual disk cleaning or preparation is required.

Optional fields for advanced network configuration:
- `mapInterfaces`: List of interface name to MAC address mappings
- `networkConfig`: Full nmstate network configuration (bonding, VLANs, etc.)

### Registry Configuration

| Variable | Description | Example |
|----------|-------------|---------|
| `quayUser` | Quay admin username | `quayadmin` |
| `quayPassword` | Quay admin password | `SecurePassword` |
| `quayHostname` | Quay registry hostname (auto-derived as `mirror.{{ baseDomain }}`) | `mirror.enclave-test.nodns.in` |
| `quayBackend` | Storage backend type | `RadosGWStorage` |
| `quayBackendRGWConfiguration` | Backend-specific configuration | See example above |

### Operator Configuration

Each operator in the `operators` list requires:
- `name`: Operator name (must match catalog package name)
- `channel`: Update channel (e.g., `stable-4.19`, `latest`)
- `namespace`: Target namespace for the operator
- `source`: Catalog source name (from oc-mirror)
- `config`: (Optional) Operator-specific configuration

### SSL Certificates

Certificates are stored in `config/certificates.yaml` and must be provided in PEM format:
- Private keys: `-----BEGIN EC PRIVATE KEY-----` or `-----BEGIN RSA PRIVATE KEY-----`
- Certificate chains: Full chain including intermediate certificates

## Running the Deployment

### Initial Setup

1. **Get the deployment files**:

   **Option A: Using Git Repository (Development)**

   If you're developing or need the latest code from the repository:
   ```bash
   git clone <repository-url>
   cd enclave
   ```

   **Option B: Using Quay Container Image (Production)**

   If you're using the published container image from Quay:
   ```bash
   podman login quay.io
   ID=$(podman create quay.io/edge-infrastructure/enclave:latest)
   mkdir -p enclave
   podman cp $ID:/enclave/. ./enclave/
   podman rm $ID &>/dev/null
   cd enclave
   ```

2. **Configure variables**:
   ```bash
   cp config/global.example.yaml config/global.yaml
   cp config/certificates.example.yaml config/certificates.yaml
   cp config/cloud_infra.example.yaml config/cloud_infra.yaml
   vi config/global.yaml       # Edit cluster, network, hardware and registry settings
   vi config/certificates.yaml # Add SSL certificates
   vi config/cloud_infra.yaml  # Add discovery hosts (leave discovery_hosts: [] if none)
   ```

3. **Run bootstrap**:
   ```bash
   bash bootstrap.sh
   ```

### Session Management

The installation process can take a considerable amount of time (potentially several hours depending on your environment, network speed, and storage performance). To prevent issues with session timeouts or disconnections, it is recommended to use a terminal multiplexer like `tmux` or `screen`.

**Using tmux** (recommended):

1. **Install tmux** (if not already installed):
   ```bash
   sudo dnf install tmux
   ```

2. **Start a new tmux session**:
   ```bash
   tmux new -s enclave-deployment
   ```

3. **Run your deployment commands** within the tmux session:
   ```bash
   bash bootstrap.sh
   # or any other deployment commands
   ```

4. **Detach from the session** (keeps it running in background):
   - Press `Ctrl+b`, then press `d`

5. **Reattach to the session** (after reconnecting to the server):
   ```bash
   tmux attach -t enclave-deployment
   ```

This ensures that the deployment continues running even if your SSH connection drops or you need to disconnect from the deployment host.

### Running Individual Phases

You can run individual deployment phases using `make`:

```bash
make deploy-cluster-prepare       # Phase 1: Download binaries and content
make deploy-cluster-mirror        # Phase 2: Mirror registry (disconnected only)
make deploy-cluster-pre-install-validate  # Validate servers are ready before install
make deploy-cluster-install       # Phase 3: Deploy OpenShift cluster
make deploy-cluster-post-install  # Phase 4: Post-install configuration
make deploy-cluster-operators     # Phase 5: Install operators
make deploy-cluster-day2          # Phase 6: Day-2 operations
make deploy-cluster-discovery     # Phase 7: Hardware discovery

# Deploy a single plugin
make deploy-plugin PLUGIN=openshift-ai

# Full deployment
make deploy-cluster
```

Configuration can be customized via environment variables:

```bash
WORKING_DIR=/home/cloud-user make deploy-cluster
DISCONNECTED=false make deploy-cluster    # Connected mode
```

Or use the raw `ansible-playbook` commands directly:

```bash
# Phase 1: Download binaries and content (oc, RHCOS images, etc.)
ansible-playbook playbooks/01-prepare.yaml -e workingDir=/home/cloud-user

# Phase 2: Setup mirror registry and mirror images (disconnected only)
ansible-playbook playbooks/02-mirror.yaml -e workingDir=/home/cloud-user

# Phase 3: Deploy OpenShift cluster (generate ISO, boot servers, wait for installation)
ansible-playbook playbooks/03-deploy.yaml -e workingDir=/home/cloud-user

# Phase 4: Post-install configuration (cluster config, secrets, certificates)
ansible-playbook playbooks/04-post-install.yaml -e workingDir=/home/cloud-user

# Phase 5: Install and configure operators (Quay, ACM, GitOps, etc.)
# Note: Storage operators (LVMS, ODF) are deployed via the plugin system in this phase
ansible-playbook playbooks/05-operators.yaml -e workingDir=/home/cloud-user

# Phase 6: Day-2 operations (Clair, ACM policies, model config)
ansible-playbook playbooks/06-day2.yaml -e workingDir=/home/cloud-user

# Phase 7: Configure hardware discovery (optional)
ansible-playbook playbooks/07-configure-discovery.yaml -e workingDir=/home/cloud-user

# Full disconnected deployment (all phases)
ansible-playbook playbooks/main.yaml -e workingDir=/home/cloud-user
```

## Troubleshooting

For diagnostic log collection, see the [Log Collection Tool](../ci/diagnostics/README.md).

### Common Issues

1. **Redfish API Connection Failures**:
   - Verify BMC IP addresses are correct
   - Check network connectivity to BMCs
   - Verify Redfish credentials
   - Ensure BMC firmware meets minimum requirements (see [Hardware Compatibility](#hardware-compatibility))
   - Try setting `redfish_legacy: true` for older BMCs

2. **ISO Boot Failures**:
   - Verify `lzBmcIP` is accessible from BMC network
   - Check HTTP server is running on deployment host
   - Verify ISO file exists at `/var/www/html/assisted/agent.x86_64.iso`

3. **Cluster Installation Failures**:
   - Check cluster logs: `{{ workingDir }}/ocp-cluster/.openshift_install.log`
   - Verify network configuration matches actual network
   - Check VIPs are not in use by other systems
   - Verify DNS resolution works
   - **Monitor installation progress**: During the management cluster installation phase, you can monitor the installation progress by running:
     ```bash
     cd ~/ocp-cluster && openshift-install agent wait-for install-complete --log-level debug
     ```
   - **View overall deployment logs**: For the overall deployment log, check the `logs/` directory and run:
     ```bash
     tail -f logs/$(ls -t logs/ | head -1)
     ```
   - **Re-running the deployment**: If you need to re-run the deployment for some reason, you'll need to remove the lock file if it already exists:
     ```bash
     rm ~/.lck-rh-lz
     ```

4. **Operator Installation Failures**:
   - Check operator catalog is available: `oc get catalogsource -n openshift-marketplace`
   - Verify operator subscriptions: `oc get subscription -A`
   - Check CSV status: `oc get csv -A`

5. **Mirror Registry Issues**:
   - Check Quay container is running: `podman ps`
   - Verify pull secrets are correctly configured
   - Check oc-mirror logs: `{{ workingDir }}/logs/oc-mirror.progress.log`

6. **Rerun stops because the OpenShift release changed (or can't be determined)**:
   - A deployment rerun (`bootstrap.sh` or the `03-deploy` playbook) stops at the
     start of the ISO-generation step (`configure-abi`), reporting that the
     existing cluster directory was built for a different OpenShift release than
     the one configured. `openshift-install` cannot reuse an installation
     directory across releases, so the rerun is refused up front.
   - **To upgrade** the management cluster to a new OpenShift version, follow the
     day-2 upgrade workflow in [UPGRADE.md](UPGRADE.md).
   - **To destroy and redeploy** from scratch with the new version, remove the
     cluster directory first, then rerun `bootstrap.sh`:
     ```bash
     rm -rf {{ workingDir }}/ocp-cluster
     ```
   - The built release is tracked in `{{ workingDir }}/ocp-cluster/.enclave-openshift-version`.
     Clusters created before this tracking existed have no marker; an upgrade
     migration backfills it from the running cluster on the next `upgrade.sh`, so
     this case normally only appears if you adopted the new code without running
     the upgrade migrations. If a rerun stops with "OpenShift release cannot be
     determined", either `rm -rf` the cluster directory to redeploy, or — only if
     you are certain the configured version matches what the cluster was installed
     with — seed the marker manually:
     ```bash
     echo <installed-version> > {{ workingDir }}/ocp-cluster/.enclave-openshift-version
     ```

### Log Files

- **Bootstrap logs**: `logs/<timestamp>`
- **OC Mirror logs**: `{{ workingDir }}/logs/oc-mirror.progress.log`
- **OpenShift Install logs**: `{{ workingDir }}/ocp-cluster/.openshift_install.log`

### Verification Steps

1. **Check cluster status**:
   ```bash
   export KUBECONFIG={{ workingDir }}/ocp-cluster/auth/kubeconfig
   oc get nodes
   oc get clusteroperators
   ```

2. **Verify operators**:
   ```bash
   oc get csv -A
   oc get subscription -A
   ```

3. **Check registry**:
   ```bash
   podman ps | grep quay
   curl -k https://{{ quayHostname }}:8443
   ```

## Discovering New Nodes

After the initial cluster deployment, you can discover and add new bare metal nodes to the cluster.

### Recommended Approach: Red Hat Advanced Cluster Management (ACM)

**Red Hat ACM is the recommended way to manage host discovery and bare metal infrastructure.** ACM provides a comprehensive interface for managing the complete lifecycle of bare metal hosts, including:

- Adding new hosts to the cluster
- Removing hosts from the cluster
- Modifying host configurations
- Monitoring host status and health
- Managing host scaling operations

For detailed information on managing bare metal hosts with ACM, refer to the official documentation:
- [Managing bare metal hosts using Red Hat ACM](https://docs.redhat.com/en/documentation/red_hat_advanced_cluster_management_for_kubernetes/2.15/html/clusters/cluster_mce_overview#cim-intro)

### Alternative: Enclave Configuration (One-Time Convenience)

As a convenience for initial setup, you can configure hosts in the Enclave configuration (`config/cloud_infra.yaml`) and use the discovery playbook to boot them. **However, this is intended as a one-time operation.**

**Important:** If you need to perform any of the following operations, you must use Red Hat ACM instead of the Enclave configuration:
- Add more nodes after initial deployment
- Remove nodes from the cluster
- Change node configurations
- Scale up or down the cluster
- Perform day-2 operations on bare metal hosts

The Enclave configuration method is provided only for initial convenience and is not suitable for ongoing infrastructure management.

### Prerequisites for Enclave Configuration Method

- The management cluster must be fully deployed and operational
- You must have access to the cluster's kubeconfig file
- The new nodes must have Redfish-compatible BMCs
- Network connectivity must be configured for the new nodes

### Configuration

If you have not created `config/cloud_infra.yaml` yet, copy the example file first:

```bash
cp config/cloud_infra.example.yaml config/cloud_infra.yaml
```

Then add or edit the `discovery_hosts` section with the details of the nodes you want to discover:

```yaml
# Discovery hosts for cloud infrastructure (CaaS)
# These are worker nodes that will be discovered and added to the cluster
discovery_hosts:
  - name: node01
    macAddress: 0c:c4:7a:d3:bc:30
    ipAddress: 192.168.2.21
    redfish: 100.64.1.21  # BMC IP address
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  - name: node02
    macAddress: 0c:c4:7a:65:d0:84
    ipAddress: 192.168.2.22
    redfish: 100.64.1.22
    rootDisk: "/dev/disk/by-path/pci-0000:0011.4-ata-1.0"
    redfishUser: admin
    redfishPassword: YourSecurePassword
  # Add more nodes as needed
```

### Configuration Fields

Each node in `discovery_hosts` requires:

| Field | Description | Example |
|-------|-------------|---------|
| `name` | Hostname for the node | `node01` |
| `macAddress` | MAC address of the primary network interface | `0c:c4:7a:d3:bc:30` |
| `ipAddress` | Static IP address for the node | `192.168.2.21` |
| `redfish` | BMC IP address for Redfish API access | `100.64.1.21` |
| `rootDisk` | Physical disk path for root filesystem (use `/dev/disk/by-path/` paths) | `/dev/disk/by-path/pci-0000:0011.4-ata-1.0` |
| `redfishUser` | Redfish username | `admin` |
| `redfishPassword` | Redfish password | `Password` |

### Running Discovery (One-Time Setup Only)

> **⚠️ Warning:** This method is intended for initial setup only. For any subsequent host management operations, use Red Hat ACM instead.

1. **Edit the configuration** in `config/cloud_infra.yaml`:
   ```bash
   vi config/cloud_infra.yaml
   # Add or update the discovery_hosts section
   ```

2. **Run the discovery playbook**:
   ```bash
   ansible-playbook playbooks/07-configure-discovery.yaml
   ```

   Or if you're on the Landing Zone and Enclave is installed:
   ```bash
   cd /home/cloud-user/enclave
   ansible-playbook playbooks/07-configure-discovery.yaml
   ```

### What the Discovery Process Does

The discovery process performs the following steps:

1. **Checks existing agents**: Queries the cluster for already discovered agents to avoid duplicates
2. **Creates NMStateConfig**: Creates network configuration for each new node
3. **Creates InfraEnv resource**: The InfraEnv generates the discovery ISO image
4. **Deploys Metal3 infrastructure**: Ensures the metal3-stack pod is running to handle host provisioning
5. **Creates BMC credentials**: Creates secrets with BMC credentials for each host
6. **Creates BareMetalHost resources**: Creates Metal3 BareMetalHost resources with:
   - BMC connection details
   - bootMACAddress field set to the node's MAC address
   - Reference to the InfraEnv for the discovery ISO
7. **Monitors for Host discovery**:
   - Each host boots from the discovery ISO and registers as an Agent

### Discovery ISO and Metal3 Provisioning

The discovery ISO is automatically generated by the Assisted Installer service running in the cluster through the InfraEnv resource. With the Metal3 integration:
- The InfraEnv generates a minimal discovery ISO
- Metal3 BareMetalHost resources reference the InfraEnv for the ISO location
- The Metal3 operator handles mounting the ISO to each host via Redfish virtual media
- Hosts automatically boot from the ISO and register as Agents

### Verifying Discovery

After running the discovery script, you can verify that nodes are being discovered:

```bash
export KUBECONFIG={{ workingDir }}/ocp-cluster/auth/kubeconfig

# Check agents in the infraenv namespace
oc get agents -n infraenv

# Check BareMetalHost resources
oc get baremetalhosts -n infraenv
```

### Notes

- The discovery process automatically skips nodes that are already discovered (based on BMC address)
- If the node is pending to be restarted (after cluster destroy), it will be discovered again
- Nodes will appear as "Agents" in the `infraenv` namespace
- BareMetalHost resources are created for each node with the MAC address in the bootMACAddress field
- Agents are automatically approved by the assisted-service controllers when their inventory MAC addresses match the bootMACAddress in the corresponding BareMetalHost resource
- Each node boots from the discovery ISO and registers with the Assisted Installer service
- After discovery and approval, nodes can be used for cluster expansion or creation
- **Important**: Always use physical disk paths from `/dev/disk/by-path/` for `rootDisk`. Device names like `/dev/sda` can change between reboots, but physical paths remain stable. To find the physical path, if you have the server booted, you can use: `ls -l /dev/disk/by-path/ | grep <disk>` or `lsblk -o NAME,PATH` on the target server.

## Additional Resources

- **Topology**: See `Topo.png` for network topology
- **Architecture**: See `ArchMap.png` for deployment architecture
- **Hardware Setup**: See `Topology.pdf` for expected hardware configuration

## Notes

- The deployment is **destructive** - running bootstrap.sh will destroy and recreate the entire environment
- A rerun that changes the OpenShift version is refused at the ISO-generation step; use `./sync.sh` + `./upgrade.sh` to change versions, or remove `{{ workingDir }}/ocp-cluster` to redeploy from scratch (see Troubleshooting)
- Some steps reuse local caches (downloaded binaries, images) for faster re-runs
- The deployment host must have internet access for initial downloads
- After mirror registry setup, the cluster operates in a disconnected/air-gapped mode
