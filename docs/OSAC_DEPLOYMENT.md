# OSAC Day-2 Deployment Guide

This guide describes how to deploy the Open Sovereign AI Cloud (OSAC) stack as day-2 addon plugins on an existing Enclave cluster.

## Table of Contents

1. [Overview](#overview)
2. [Prerequisites](#prerequisites)
3. [Configuration](#configuration)
4. [Deployment](#deployment)
5. [Verification](#verification)
6. [BYO Database](#byo-database)
7. [Profiles](#profiles)
8. [Post-Install Steps](#post-install-steps)
9. [Troubleshooting](#troubleshooting)

## Overview

OSAC is deployed as a set of Enclave plugins that are installed sequentially. Each plugin handles its own operator installation, resource creation, and validation.

| Plugin | Order | Purpose |
|--------|-------|---------|
| `trust-manager` | 100 | cert-manager ClusterIssuer and CA bundle sync |
| `rhbk` | 101 | Red Hat Build of Keycloak (identity provider) |
| `aap` | 103 | AAP operator installation (provides CRDs for the OSAC chart) |
| `amq-streams` | 104 | AMQ Streams (Strimzi) operator — provides the `kafka.strimzi.io` CRDs |
| `osac` | 200 | OSAC fulfillment service, operator, Kafka cluster, OpenBao secret store, chart-managed AAP instance, bootstrap |

The `aap` plugin installs the AAP operator and waits for it to be available (no configuration required). The `amq-streams` plugin installs the AMQ Streams operator cluster-wide (in `openshift-operators`); it is generic and owns no Kafka cluster of its own. The `osac` plugin then provisions its own `osac-kafka` Kafka cluster, deploys an OpenBao secret store (the fulfillment-service requires a Vault-compatible backend), and deploys the OSAC Helm chart, which creates its own AAP instance (`osac-aap`) in the `osac` namespace.

### What Gets Deployed

After a successful deployment, the `osac` namespace contains:

- **Fulfillment service**: grpc-server, rest-gateway, controller, ingress-proxy
- **OSAC operator**: manages tenant, networking, compute, and cluster order controllers
- **AAP instance** (`osac-aap`): gateway, controller, EDA, Redis, PostgreSQL (AAP internal)
- **PostgreSQL**: fulfillment database with mTLS (unless BYO database)
- **Bootstrap job**: configures AAP with execution environments and project templates

The `osac-kafka` namespace contains:

- **Kafka cluster** (`osac-kafka`): KRaft-based AMQ Streams cluster with an internal TLS
  listener (SCRAM-SHA-512), used by the fulfillment service to publish per-tenant events.
  The listener certificate is issued by the `default-ca` ClusterIssuer. The OSAC Helm chart
  creates the `fulfillment-service` `KafkaUser` here and copies its credentials into the
  `osac` namespace.

The `osac-infra` namespace contains:

- **OpenBao** (`openbao`): a single-node, Vault-compatible secret store required by the
  fulfillment service. The OSAC chart no longer bundles one, so the `osac` plugin deploys
  it (server + bootstrap sidecar) with a cert-manager server certificate and persistent
  raft storage. A bootstrap sidecar initialises and unseals it, then configures the `osac`
  logical namespace, JWT auth with Keycloak OIDC discovery (against the external `osac`
  realm issuer), the lifecycle policy, and the `lifecycle` role bound to the `osac-api`
  audience. The OSAC Helm chart is wired to it via `service.vault.*`.

## Prerequisites

Before starting, ensure:

- An Enclave cluster is fully deployed (Phases 1-7 complete)
- SSH access to the Landing Zone
- An AAP license `manifest.zip` file (obtain from [Red Hat Subscription Allocations](https://access.redhat.com/management/subscription_allocations))
- For VMaaS deployments: nodes with bare-metal or nested-virt capability

## Configuration

On the Landing Zone, create the OSAC plugin configuration file:

```bash
cd ~/enclave
cp config/plugins/osac.example.yaml config/plugins/osac.yaml
```

> **Note:** The `aap` plugin requires no configuration -- it only installs the AAP operator.

Edit `config/plugins/osac.yaml`:

```yaml
# Required: path to AAP license file on the Landing Zone
osacAapLicenseFile: "/home/<user>/aap-license.zip"

# Optional: enabled service profiles (default: [caas, bmaas])
# osacProfilesList:
#   - caas
#   - bmaas

# Optional: bring your own database
# osacBYODatabase: true
# osacDatabaseUrl: "postgres://user@host:5432/dbname?sslmode=require"
```

### OSAC Configuration Reference

| Field | Type | Required | Default | Description |
|-------|------|----------|---------|-------------|
| `osacAapLicenseFile` | string | Yes | — | Path to AAP license manifest.zip on the Landing Zone |
| `osacChartVersion` | string | No | `0.4.0` | OSAC Helm chart version to deploy |
| `osacAllowChartVersionChange` | boolean | No | `false` | Allow upgrading an installed OSAC release to a different chart version (unsupported: OSAC supports fresh installs only) |
| `osacProfilesList` | list | No | `[caas, bmaas]` | Enabled service profiles: `vmaas`, `caas`, `bmaas` |
| `osacBYODatabase` | boolean | No | `false` | Use an external database instead of the built-in dev postgres |
| `osacDatabaseUrl` | string | No | — | Connection URL for external database (requires `osacBYODatabase: true`) |
| `osac_aap_project_git_uri` | string | No | Chart default | Development-only override for the AAP config-as-code project Git URI |
| `osac_aap_project_git_branch` | string | No | Chart-stamped revision | Development-only override for the AAP config-as-code project revision |

The AAP config-as-code Git fields are development-only. Omit both to use the project source and revision packaged with the OSAC chart.

## Deployment

Deploy each plugin sequentially. Later plugins depend on resources created by earlier ones.

```bash
cd ~/enclave

# 1. Trust Manager — cert-manager ClusterIssuer and CA bundle sync
make deploy-plugin PLUGIN=trust-manager

# 2. Red Hat Build of Keycloak — identity provider
make deploy-plugin PLUGIN=rhbk

# 3. AAP — installs operator only, no config required (provides CRDs for OSAC)
make deploy-plugin PLUGIN=aap

# 4. AMQ Streams — installs the Strimzi operator (provides kafka.strimzi.io CRDs)
make deploy-plugin PLUGIN=amq-streams

# 5. Deploy the OSAC plugin
make deploy-plugin PLUGIN=osac
```

The `make deploy-plugin PLUGIN=osac` command runs the full plugin lifecycle:

1. **pre-validate** — checks Keycloak ready, AAP CRDs registered, license file exists, and (when `osacMetal3Enabled`) that the Metal3 CRDs are registered
2. **mirror** — mirrors images (disconnected environments only)
3. **post-operators** — creates the OSAC Keycloak realm, the `osac-ui-backend` client and credentials, PostgreSQL, secrets, the OpenBao secret store in `osac-infra` (waits for bootstrap to complete), the `osac-kafka` Kafka cluster (waits for it to be Ready), and (when `osacMetal3Enabled`) enables `watchAllNamespaces` on the `Provisioning` resource
4. **helm deploy** — installs the OSAC Helm chart
5. **deploy** — waits for AAP, creates access token, patches the OSAC operator
6. **post-validate** — verifies the OSAC UI, metering, and core components are healthy, and (when `osacMetal3Enabled`) that the `Provisioning` resource has `watchAllNamespaces` enabled

> **Note:** AAP takes 30+ minutes to become fully available. The deploy step waits up to 45 minutes for the AAP gateway.

### OSAC Keycloak realm configuration

The OSAC plugin reconciles the `osac` realm to the OSAC realm contract:

- Realm roles: `tenant-admin`, `tenant-reader`, `cloud-provider-reader`, `tenant-user-manager`, `tenant-idp-manager`, and `osac-csi-driver`.
- Public clients: `osac-cli` and `osac-ui`.
- Confidential service clients: `osac-controller`, `osac-admin`, `osac-csi-driver`, and `osac-ui-backend`.
- Client scopes: `groups`, `username`, `organization`, and `osac-api`.

The `osac-ui` redirect URIs and web origins are derived from the cluster ingress domain. The `osac-csi-driver` service account is mapped to the `osac-csi-driver` realm role. The `osac-ui-backend` client backs the UI proxy’s authenticated gRPC reflection and internal service calls; Enclave reconciles that client and stores its credentials in the `osac-ui-backend-credentials` Secret. Client-scope protocol mappers and default/optional client-scope assignments are reconciled idempotently, including moving a scope between those classifications.

### Experience Bundle

The `osac` experience defines the complete plugin stack:

```bash
# View the experience definition
cat experiences/osac/experience.yaml
```

Each plugin must still be deployed individually via `make deploy-plugin`.

## Verification

After deployment, verify all components:

```bash
# Check all pods in the osac namespace
oc get pods -n osac

# Expected pods (all Running/Completed):
# - fulfillment-grpc-server-*
# - fulfillment-rest-gateway-*
# - fulfillment-controller-*
# - fulfillment-ingress-proxy-*
# - osac-operator-*
# - osac-ui-*
# - osac-metering-*
# - osac-aap-* (multiple pods: web, task, eda, redis, etc.)
# - postgres-* (unless BYO database)
# - osac-aap-bootstrap-* (Completed)

# Check the OSAC UI and metering resources
oc get deployment osac-ui -n osac
oc get route osac-ui -n osac
oc get deployment osac-metering -n osac
oc get kafkauser osac-metering -n osac-kafka

# Check the Kafka cluster (Ready) and its pods
oc get kafka osac-kafka -n osac-kafka
oc get pods -n osac-kafka
# Expected: osac-kafka-dual-role-* (broker/controller), osac-kafka-entity-operator-*

# Check the OpenBao secret store (2/2 Running: server + bootstrap sidecar)
oc get pods -n osac-infra
# Expected: openbao-* (2/2 Running)

# Check Helm release
helm status osac -n osac

# Check AAP instance
oc get ansibleautomationplatform osac-aap -n osac

# Check fulfillment deployments
oc get deployments -n osac
```

### CLI smoke test

The checks above and the plugin’s `post-validate` confirm resource health. In
connected deployments, `post-validate` also registers the OSAC UI route on the
Landing Zone before checking its health endpoint. For an end-to-end check that
the fulfillment API is reachable through its route, that OAuth works, and that
the chart-managed metering reader can reach Kafka, run the OSAC CLI smoke test:

```bash
make -f Makefile.ci osac-smoke
```

The E2E OSAC job runs this automatically after the osac plugin deploys. The test
runs the following checks in order:

1. **Debug info** — dumps cluster and OSAC namespace state up front to aid triage.
2. **Deployment health** — gates on the core fulfillment/operator deployments
   being fully rolled out; on the OSAC UI Route answering `/health`; on the
   `osac-ui-backend` client exchanging its credentials for a token with the
   `osac-api` audience; on the metering Deployment being available and its
   KafkaUser being Ready; on the AAP gateway being reachable as admin (per the
   AAP access flow: resolve the route, read the admin password, and make
   an authenticated request); on the AAP controller API
   answering JSON at `/api/controller/v2/ping/`; on every OSAC operator's
   `OSAC_AAP_URL` matching that controller base (`<route>/api/controller`); and
   on an `osac-controller` token having the `osac` realm issuer and the
   `osac-api` audience. Keycloak checks use the OSAC trust-manager and OpenShift
   ingress CA bundle; the UI and AAP route checks use the connected CI route
   behavior because the cluster may provide an externally managed ingress
   certificate.
3. **Setup & login** — resolves the fulfillment-api route, extracts the `osac` CLI
   from the deployed image, and logs in with the controller credentials
   (`fulfillment-controller-credentials`, OAuth credentials flow).
4. **API read checks** — confirms identity (`whoami` maps to the controller
   service account with a role set) and performs read calls (`get clusters`, …)
   end-to-end.
5. **Tenant provisioning** — creates a Tenant CR (`tenants.osac.openshift.io`),
   waits for the osac-operator to mark it `Ready`, then verifies that the
   chart-managed metering reader can query heartbeat topics over SCRAM/TLS: the
   smoke test probes a guaranteed-absent heartbeat topic with the reader’s
   credentials, and the broker must report `UNKNOWN_TOPIC_OR_PARTITION`
   (authorized) rather than `TOPIC_AUTHORIZATION_FAILED` (not authorized). A
   bare smoke tenant produces no heartbeats — heartbeats are usage deltas for
   tenants with events, and the per-tenant topic is only created once metering
   sees the tenant’s fulfillment event topic — so the check exercises the
   reader’s Kafka access instead of consuming messages. This creates
   and deletes cluster-scoped resources, so it is meant for the ephemeral e2e
   cluster, not a shared one.

Credentials (controller and UI backend client secrets, KafkaUser credentials,
AAP/Keycloak admin passwords) are read and used with shell tracing disabled so
they never appear in the CI log.

The CLI is **extracted from the deployed `fulfillment-service` image** and needs
no external download. The image reference is the immutable digest a running pod
actually pulled (`containerStatuses[].imageID`), not the deployment's mutable
image tag, and `oc image extract` pulls the baked-in `osac` binary out of that
digest — so the CLI is always version-matched to the running service (the test
fails if no running pod exposes a digest). This requires a `fulfillment-service`
image that bakes in the CLI; images that predate that change will fail the
extraction step.

In connected/libvirt deployments the fulfillment-api route is not resolvable by
default (dnsmasq only resolves a fixed set of app hostnames); the smoke test adds
a temporary `/etc/hosts` entry pointing the route at the ingress VIP, mirroring
how the plugin registers its AAP and Keycloak routes. The UI health check uses
`curl --resolve` against the same ingress VIP, while `post-validate` registers the
UI route in `/etc/hosts` for the plugin lifecycle check.

The full smoke test is supported in connected deployments only. Disconnected
installs do not configure the chart-managed `enclave-smoke-reader` KafkaUser
that the metering check needs, and no OSAC step registers the Keycloak, AAP,
or UI route hostnames on the Landing Zone in disconnected mode, so the smoke
test would stop at its first route check. The E2E OSAC job runs the smoke test
automatically in connected mode.

## BYO Database

For production environments with an external PostgreSQL database:

1. Set `osacBYODatabase: true` in `config/plugins/osac.yaml`

2. **Option A** — provide the connection URL and let the plugin create the secret:
   ```yaml
   osacBYODatabase: true
   osacDatabaseUrl: "postgres://user@host:5432/dbname?sslmode=require"
   ```

3. **Option B** — pre-create the secret manually:
   ```bash
   oc create namespace osac
   oc create secret generic fulfillment-db -n osac \
     --from-literal=url="postgres://user@host:5432/dbname?sslmode=require"
   ```

4. If the external database requires mTLS, also create the client cert secret:
   ```bash
   oc create secret tls postgres-client-cert-service -n osac \
     --cert=client.crt --key=client.key
   # Add CA cert
   oc patch secret postgres-client-cert-service -n osac \
     --type merge -p '{"data":{"ca.crt":"'$(base64 -w0 ca.crt)'"}}'
   ```

5. Deploy OSAC normally:
   ```bash
   make deploy-plugin PLUGIN=osac
   ```

When BYO database is enabled:
- The built-in PostgreSQL Deployment, PVC, ConfigMap, and certificates are skipped
- The `postgres-client-cert-service` secret entry is omitted from the Helm values `service.database.connection` list
- Post-validate skips the PostgreSQL health check

## Profiles

The `osacProfilesList` config value controls which OSAC operator controllers are enabled. Multiple profiles can be combined:

The tenant, networking and storage controllers are always enabled. The
service-mapped controllers below are derived by the chart from
`global.services.*` (set from `osacProfilesList`):

| Profile | Service-mapped controller | Extra Prerequisites |
|---------|---------------------------|---------------------|
| `caas`  | clusterOrder | MCE; must be paired with `vmaas` or `bmaas` (chart requirement) |
| `vmaas` | computeInstance | Dedicated CNV-enabled workload cluster (the `cnv` plugin) |
| `bmaas` | bareMetalInstance | MCE; optionally a bare-metal inventory backend (BCM, Metal3, or NetBox) |

- **MCE** (Multicluster Engine) is part of Enclave core infrastructure (ACM-based platform) and is always available.
- **CaaS** cannot run alone: the chart requires it to be paired with a compute
  service (`vmaas` or `bmaas`). The default `[caas, bmaas]` satisfies this
  without OpenShift Virtualization.
- **VMaaS** requires a separate OpenShift cluster with CNV (OpenShift Virtualization) — VM workloads run on dedicated clusters, not on the management cluster.
- **BMaaS** enables the Bare Metal Fulfillment (BMF) subchart. When no inventory
  backend (`osacBcmEnabled`, `osacMetal3Enabled`, or `osacNetboxEnabled`) is
  configured, BMF is scaled to zero replicas — the service is registered for the
  caas pairing but does not run against absent bare-metal infrastructure
  Configure a backend to run a functional BMF.

### Bare-metal inventory backends

At most one of BCM (`osacBcmEnabled`), Metal3 (`osacMetal3Enabled`), or NetBox
(`osacNetboxEnabled`) may be enabled. Enabling any backend also requires
`bmaas` in `osacProfilesList`. Commented examples live in
`config/plugins/osac.example.yaml`.

#### Metal3 (`osacMetal3*`)

Metal3 uses locally-managed BareMetalHost CRs via the metal3.io API. Enclave
enables the bare-metal operators on the management cluster through the
`baremetal` cluster capability (enabled by default unless it was disabled at
install time; check with
`oc get clusterversion version -o jsonpath='{.status.capabilities.enabledCapabilities}'`).

When `osacMetal3Enabled` is true, Enclave ensures the cluster's `Provisioning`
resource (`provisioning-configuration`, `metal3.io/v1alpha1`) has
`spec.watchAllNamespaces: true`, so the bare-metal operator watches
BareMetalHosts in `osacMetal3Namespace` instead of only `openshift-machine-api`:

- If the resource does not exist, Enclave creates it with
  `provisioningNetwork: Disabled` (provisioning over the BMC virtual media; no
  separate provisioning network).
- If it already exists, Enclave merge-patches only `spec.watchAllNamespaces`;
  the provisioning-network settings (`provisioningNetwork`,
  `provisioningInterface`, `provisioningIPCIDR`, TLS) are never modified —
  including any provisioning network the management cluster itself uses. A
  failed API read aborts the deploy before any write is attempted.
- If the Metal3 CRDs are missing (capability disabled), the pre-validate step
  fails fast with an actionable message.

Prerequisites for the hosts and BMCs:

- Enroll the bare-metal hosts as `BareMetalHost` CRs in `osacMetal3Namespace`
  with their BMC credential Secrets colocated in the same namespace. Hosts must
  reach the `available` state and carry the labels OSAC matches on (for
  example `osac.openshift.io/host-type`, required).
- The management cluster (its Ironic/bare-metal operator) must be able to reach
  the BMC management addresses over the configured BMC protocol (Redfish over
  HTTPS is recommended; IPMI is supported). Enforce this with network policy /
  firewall rules source-restricted to the management cluster, not by opening BMC
  access globally.
- Each BMC must be able to reach the Ironic HTTP virtual-media endpoint on
  TCP 6180, or virtual-media boot fails (iDRAC reports a misleading
  "bad path/credential" error, e.g. RAC0720). See
  [OSAC-6796](https://redhat.atlassian.net/browse/OSAC-6796) for the firewall
  requirement and preflight work.
- Provisioning network: with `provisioningNetwork: Disabled`, no dedicated
  provisioning network is required and all provisioning happens over the BMC's
  virtual media. If the `Provisioning` resource is set to `Managed` (for
  example on a bare-metal management cluster with a dedicated provisioning
  VLAN), the interface, CIDR and addressing on that network must be configured
  there by the administrator — Enclave never sets them — and the BMCs must have
  a route from the provisioning network. Configure the resource to your
  topology before or after deploying; Enclave leaves those fields intact.

#### NetBox (`osacNetbox*`)

NetBox is the third exclusive BMaaS inventory backend. Provision and configure
NetBox outside Enclave before install; Enclave only connects to that endpoint.
Required fields when enabled: `osacNetboxUrl` and `osacNetboxBmhNamespace`.
Optional TLS/HTTP fields include `osacNetboxCaCert`, `osacNetboxCaSecret`, and
`osacNetboxAllowInsecureHTTP` (maps to `bmf.netbox.allowInsecureHTTP`). URL
scheme policy for the NetBox endpoint is enforced by the OSAC chart /
installer, not by Enclave.

Provide NetBox API token material with one of these paths:

1. **Bring-your-own Secret** — create the Kubernetes Secret in the OSAC release
   namespace yourself, then set `osacNetboxTokenSecret` /
   `osacNetboxTokenSecretKey` (chart defaults: `osac-netbox-token` / `token`).
2. **`osacNetboxTokenValue` passthrough** — set a plaintext token; Enclave maps
   it to `bmf.netbox.tokenValue` and the BMF chart creates the Secret when it
   is missing. Prefer
   placeholders in committed examples; never store real tokens in git.

If the named token Secret is missing and `osacNetboxTokenValue` is empty, Helm
render fails.

## Networking (`osacNetworking` → `global.networking`)

Configure networking only under nested `osacNetworking`. Enclave maps it to
Helm `global.networking`.

Values are fixed at installation (network manager contract); changing them
requires a fresh OSAC install with a new Fulfillment database. Fulfillment
stores `provisioningEnabled` at first start and refuses to start on a later
mismatch, so a reinstall against the existing database (and its data) fails.

**Defaults (no fabric):**

```yaml
osacNetworking:
  provisioningEnabled: false
  fabricManager: "netris"
```

Provider networking is off, so networking resources become READY without
provider work. The chart still requires a `fabricManager` name; `netris` only
names the manager. `k8sManager` defaults to `cudn_evpn`
when `vmaas` is in `osacProfilesList` (the chart requires one with VMaaS),
otherwise `""`.

**Netris:**

```yaml
osacNetworking:
  fabricManager: "netris"
  netris:
    controllerUrl: "https://ctl.netris.io"
    credentials:
      username: "netris"
      password: "<netris-password>"
    siteId: "1"
    tenantId: "1"
    tenantName: "Admin"
```

Setting `netris` turns provider networking on (`provisioningEnabled` defaults
to `true`). Enclave renders the settings into the AAP instance groups:
connection settings into `networkFulfillment` (networking jobs) and CaaS
settings into `clusterFulfillment`. The password is written to both
chart-managed instance-group Secrets (`network-fulfillment-ig`,
`cluster-fulfillment-ig`) in the `osac` namespace; networking jobs read only
`network-fulfillment-ig`, so an externally managed `netris-credentials`
Secret is not supported. See
the chart documentation for the full instance-group configuration.
`config/plugins/osac.yaml` then holds the password in plain text: restrict it
with `chmod 600 config/plugins/osac.yaml`.

Optional `networkClass` values (`defaults`, `eastWestCapabilities`,
`addressPlan`) pass through to `global.networking.networkClass`.

Other Netris settings (SSH keys, AWS keys, hosted-cluster domains) are not
part of `osacNetworking`, and Enclave does not set them; see the chart values reference for the available keys.

## Post-Install Steps

After deployment, hub registration and tenant creation require manual steps:

```bash
# These steps will be documented in a follow-up and may be automated in future versions
# 1. Register hub via osac CLI
# 2. Create initial tenant
```

## Troubleshooting

| Issue | Check | Fix |
|-------|-------|-----|
| pre-validate fails on ClusterIssuer | `oc get clusterissuer default-ca` | Deploy trust-manager plugin first |
| pre-validate fails on Keycloak | `oc get keycloak -n keycloak` | Deploy rhbk plugin first |
| pre-validate fails on AAP CRD | `oc get crd ansibleautomationplatforms.aap.ansible.com` | Deploy aap plugin first |
| AAP gateway not becoming available | `oc get pods -n osac -l app.kubernetes.io/component=aap-gateway` | AAP takes 30+ minutes; check operator logs |
| Helm chart install fails | `helm status osac -n osac` | Check post-operators secrets exist: `oc get secrets -n osac` |
| PostgreSQL not starting | `oc logs deployment/postgres -n osac` | Check PVC bound (`oc get pvc -n osac`), cert-manager certs issued (`oc get certificates -n osac`) |
| Fulfillment pods CrashLoopBackOff | `oc logs deployment/fulfillment-grpc-server -n osac` | Check `fulfillment-db` secret URL, PostgreSQL reachable, client cert valid |
| Keycloak realm creation fails | Check Keycloak pod logs in `keycloak` namespace | Verify Keycloak route resolves; check `/etc/hosts` in connected mode |
| Bootstrap job fails | `oc logs job -n osac -l app=osac-aap-bootstrap` | Check `config-as-code-ig` and `config-as-code-manifest-ig` secrets |
