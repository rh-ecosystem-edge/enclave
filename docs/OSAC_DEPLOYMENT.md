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
8. [Metering readers and lag monitoring](#metering-readers-and-lag-monitoring)
9. [Post-Install Steps](#post-install-steps)
10. [Troubleshooting](#troubleshooting)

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
  `osac` namespace. With `osacMetering.kafkaExporter.enabled: true` the cluster also runs
  Strimzi's Kafka Exporter, which reports consumer-group lag; reader `KafkaUser`s
  configured via `osacMetering.readers` are created here as well.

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
| `osacStorageCsiChartVersion` | string | No | `0.4.0` | Version of the separately published `csi-backends` chart (deployed only when `osacStorage.backends` is non-empty) |
| `osacAllowChartVersionChange` | boolean | No | `false` | Allow upgrading an installed OSAC release to a different chart version (unsupported: OSAC supports fresh installs only) |
| `osacProfilesList` | list | No | `[caas, bmaas]` | Enabled service profiles: `vmaas`, `caas`, `bmaas` |
| `osacBYODatabase` | boolean | No | `false` | Use an external database instead of the built-in dev postgres |
| `osacDatabaseUrl` | string | No | — | Connection URL for external database (requires `osacBYODatabase: true`) |
| `osac_aap_project_git_uri` | string | No | Chart default | Development-only override for the AAP config-as-code project Git URI |
| `osac_aap_project_git_branch` | string | No | Chart-stamped revision | Development-only override for the AAP config-as-code project revision |
| `osacMetering.readers` | list | No | `[]` | Readers (outside consumers) for the metering heartbeat topics; one `KafkaUser` per reader (see [Metering readers and lag monitoring](#metering-readers-and-lag-monitoring)) |
| `osacMetering.m360Adapter` | object | No | disabled | Monetize360 adapter settings (`enabled`, `m360.apiUrl`, `m360.apiKeySecret`, `m360.apiVersion`, optional `image`) |
| `osacMetering.kafkaExporter` | object | No | disabled | Strimzi Kafka Exporter settings (`enabled`); enables the exporter and a `PodMonitor` (see [Metering readers and lag monitoring](#metering-readers-and-lag-monitoring)) |
| `osacMetering.kafkaExporter.lagAlert` | object | No | disabled | Settings (`enabled`) for the `MeteringConsumerLag` alert rule; requires `osacMetering.kafkaExporter.enabled: true` and a Prometheus instance to evaluate it (see [Metering readers and lag monitoring](#metering-readers-and-lag-monitoring)) |
| `osacMetering.lagThreshold` | integer | No | `15` | Heartbeat records a consumer may lag before the `MeteringConsumerLag` alert fires (requires `osacMetering.kafkaExporter.lagAlert.enabled: true`) |

The AAP config-as-code Git fields are development-only. Omit both to use the project source and revision packaged with the OSAC chart.

### Storage

```yaml
osacStorage:
  vendorControllers:                 # -> operator.vendorControllers
    netapp: "trident-controller.trident.svc:8001"
    lvms: "none"                     # node-local LVMS: no remote controller
  storageFulfillment:                # -> aap.instanceGroups.storageFulfillment
    enabled: true
    config: {}                       # storage-operations-ig ConfigMap (plain)
    secret: {}                       # storage-operations-ig Secret
  backends:                          # deploy the separately published csi-backends chart
    - vast
  backendValues:                     # rendered verbatim into the csi-backends chart
    vast:
      enabled: true
```

- `vendorControllers` routes the OSAC Volume controller to vendor CSI controller endpoints; it does not install a controller. Keys: `netapp` (Trident), `vast`, `pure`, `lvms` (only `none`).
- `storageFulfillment` populates the `storage-operations-ig` ConfigMap/Secret for the AAP storage jobs. It does not install CSI charts.
- `osacStorageCsiChartVersion` must match the `csi-backends` entry in the pinned `osacChartVersion` release notes ("Separately published standalone charts"); the two charts version independently.
- `backends` deploys the standalone `csi-backends` chart (`oci://ghcr.io/osac-project/charts/csi-backends`, not a dependency of the umbrella chart). Each entry in `backends` (`trident`, `vast`, `pure`) maps to a same-named block in the chart's values and must set `enabled: true` in `backendValues`, and every enabled `backendValues` vendor must be listed in `backends` (both enforced in pre-validate). CSP-managed NetApp leaves `backends` empty; the CSP operates Trident. The chart deploys its controllers into the `osac-csi-backends` namespace, which the plugin creates. Removing the last `backends` entry stops deploying the chart but does not uninstall the existing release; run `helm uninstall osac-csi-backends -n osac` manually (and delete the `osac-csi-backends` namespace if desired).
- The OSAC CSI routing meta-driver (`osac-csi-driver`) is not deployed by Enclave; upstream storage docs list it as Planned.
- Disconnected deployments: the `csi-backends` vendor images are not mirrored yet — add them to `additionalImages` in `plugins/osac/plugin.yaml` after verifying with `helm template`.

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

1. **pre-validate** — checks Keycloak ready, AAP CRDs registered, license file exists, and that no configured metering reader takes the connected smoke reader's name
2. **mirror** — mirrors images (disconnected environments only)
3. **post-operators** — creates the OSAC Keycloak realm, the `osac-ui-backend` client and credentials, PostgreSQL, secrets, the OpenBao secret store in `osac-infra` (waits for bootstrap to complete), and the `osac-kafka` Kafka cluster (waits for it to be Ready)
4. **helm deploy** — installs the OSAC Helm chart
5. **deploy** — waits for AAP, creates access token, patches the OSAC operator
6. **post-validate** — verifies the OSAC UI, metering, and core components are healthy, and waits for any configured metering reader KafkaUsers

> **Note:** AAP takes 30+ minutes to become fully available. The deploy step waits up to 45 minutes for the AAP gateway.

### OSAC Keycloak realm configuration

The OSAC plugin reconciles the `osac` realm to the OSAC realm contract:

- Realm roles: `tenant-admin`, `tenant-reader`, `cloud-provider-reader`, `tenant-user-manager`, `tenant-idp-manager`, and `osac-csi-driver`.
- Public clients: `osac-cli` and `osac-ui`.
- Confidential service clients: `osac-controller`, `osac-admin`, `osac-csi-driver`, and `osac-ui-backend`.
- Client scopes: `groups`, `username`, `organization`, and `osac-api`.

The `osac-ui` redirect URIs and web origins are derived from the cluster ingress domain. The `osac-csi-driver` service account is mapped to the `osac-csi-driver` realm role. The `osac-ui-backend` client backs the UI proxy’s authenticated gRPC reflection and internal service calls; Enclave reconciles that client and stores its credentials in the `osac-ui-backend-credentials` Secret. Client-scope protocol mappers and default/optional client-scope assignments are reconciled idempotently, including moving a scope between those classifications.

### External tenant OIDC IdP CA trust

RHBK requires the trust-manager plugin (order 100) to be deployed first; the shared `ca-bundle` ConfigMap trust-manager distributes is Keycloak's outbound truststore. To trust a private-CA external tenant OIDC IdP, set `rhbk_oidc_idp_ca_pem` in `config/plugins/rhbk.yaml` as a YAML block scalar (the same format as the certificates.yaml fields) before deploying RHBK:

```yaml
rhbk_oidc_idp_ca_pem: |
  -----BEGIN CERTIFICATE-----
  ...
  -----END CERTIFICATE-----
```

Every PEM block must be an unexpired CA certificate (basicConstraints CA:TRUE). Pre-validation fails the deployment if the bundle is malformed, expired, or not a CA; post-validation checks the CA reached the bundle mounted by Keycloak. Enclave merges the bundle into the shared trust-manager bundle and removes it when the setting is unset. Rerun the RHBK deployment after changing the setting; the RHBK operator rolls Keycloak automatically when the bundle rotates. Keycloak uses the bundle for outbound TLS to the IdP.

To validate the bundle manually before deploying: `enclave tools check-certificate-authority --file config/plugins/rhbk.yaml --key rhbk_oidc_idp_ca_pem`.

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
# KafkaUsers: the metering service's user plus one per configured reader
oc get kafkausers -n osac-kafka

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
the metering readers can reach Kafka, run the OSAC CLI smoke test:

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
   osac-installer "Accessing AAP" flow: resolve the route, read the admin
   password, and make an authenticated request); on the AAP controller API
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
6. **Configured metering readers** — probes every metering reader configured
   for the install (the `KafkaUser`s the chart creates for
   `osacMetering.readers`, discovered by the `metering-reader` component
   label) with the same authorization check, skipping the chart-managed
   `enclave-smoke-reader` probed in step 5. This runs after the tenant test;
   an empty reader list logs a skip.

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
| `vmaas` | computeInstance | `cnv` plugin on the target cluster |
| `bmaas` | bareMetalInstance | MCE; optionally a bare-metal inventory backend (BCM, Metal3, or NetBox) |

- **MCE** (Multicluster Engine) is part of Enclave core infrastructure (ACM-based platform) and is always available.
- **CaaS** cannot run alone: the chart requires it to be paired with a compute
  service (`vmaas` or `bmaas`). The default `[caas, bmaas]` satisfies this
  without OpenShift Virtualization.
- **VMaaS** requires OpenShift Virtualization on the cluster that OSAC targets. OSAC chart 0.4.0 does not treat a separate workload cluster as a supported path.
- **BMaaS** enables the Bare Metal Fulfillment (BMF) subchart. When no inventory
  backend (`osacBcmEnabled`, `osacMetal3Enabled`, or `osacNetboxEnabled`) is
  configured, BMF is scaled to zero replicas — the service is registered for the
  caas pairing but does not run against absent bare-metal infrastructure
  (mirrors upstream caas-ci). Configure a backend to run a functional BMF.

### Bare-metal inventory backends

At most one of BCM (`osacBcmEnabled`), Metal3 (`osacMetal3Enabled`), or NetBox
(`osacNetboxEnabled`) may be enabled. Enabling any backend also requires
`bmaas` in `osacProfilesList`. Commented examples live in
`config/plugins/osac.example.yaml`.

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
   is missing (same create-on-missing contract as osac-installer). Prefer
   placeholders in committed examples; never store real tokens in git.

If the named token Secret is missing and `osacNetboxTokenValue` is empty, Helm
render fails.

## Networking (`osacNetworking` → `global.networking`)

Configure networking only under nested `osacNetworking`. Enclave maps it to
Helm `global.networking`, mirroring osac-installer
[`$defs/globalNetworking`](https://github.com/osac-project/osac/blob/main/osac-installer/charts/osac/values.schema.json)
([network-backend.md](https://github.com/osac-project/osac/blob/main/osac-installer/docs/network-backend.md)).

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
names it, as in upstream installer CI. `k8sManager` defaults to `cudn_evpn`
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
[AAP Configuration](https://github.com/osac-project/osac/blob/main/osac-installer/docs/aap-configuration.md).
`config/plugins/osac.yaml` then holds the password in plain text: restrict it
with `chmod 600 config/plugins/osac.yaml`.

Optional `networkClass` values (`defaults`, `eastWestCapabilities`,
`addressPlan`) pass through to `global.networking.networkClass`; see
[network-backend.md](https://github.com/osac-project/osac/blob/main/osac-installer/docs/network-backend.md).

Other Netris settings (SSH keys, AWS keys, hosted-cluster domains) are not
part of `osacNetworking`, and Enclave does not set them; see
[network-backend.md](https://github.com/osac-project/osac/blob/main/osac-installer/docs/network-backend.md)
for the chart keys.

## Metering readers and lag monitoring

OSAC metering publishes per-tenant CloudEvents to `osac.metering.heartbeat.<tenant>` topics
on the `osac-kafka` cluster. External consumers (for example a billing system) are
registered as readers: Enclave renders one Strimzi `KafkaUser` per configured reader with
SCRAM-SHA-512 credentials and a read ACL on the `osac.metering.heartbeat.` topic prefix,
plus a read ACL on a consumer group named after the reader. The reader name is also its
KafkaUser name and its consumer group. A reader can read current and future tenants'
heartbeat topics, but never the `system` and `shared` tenants' topics, and gets no write
ACLs and no access to the raw event-log or dead-letter topics.

Configure readers in `config/plugins/osac.yaml`:

```yaml
osacMetering:
  readers:
    - name: acme-billing
    - name: globex.billing
  kafkaExporter:
    enabled: true    # default: false
    # lagAlert:
    #   enabled: true  # default: false; additionally creates the MeteringConsumerLag rule
```

- Reader names must be lowercase DNS names (`a-z`, `0-9`, `-`, `.`), at most 253 characters,
  unique, and must not start with `osac-` or `osac.` (reserved for OSAC-managed identities) or
  be `fulfillment-service` (the fulfillment service's `KafkaUser`). `enclave-smoke-reader` is
  reserved in connected installs for the smoke check.
- The OSAC Helm chart creates one `KafkaUser` per reader in the `osac-kafka` namespace;
  Strimzi creates a same-named Secret there with `password` and `sasl.jaas.config` keys once
  the user reconciles. `post-validate` waits for each configured reader `KafkaUser` to be
  Ready. A reader spec that Strimzi rejects stays `NotReady`, so the deploy fails. `Ready`
  does not prove that the ACLs grant the intended topics or consumer group. The connected
  smoke test also probes each configured reader with the heartbeat-topic authorization
  check after the tenant test (see [CLI smoke test](#cli-smoke-test)).
- Grant or revoke a reader by editing the list and re-deploying. Metering and the
  fulfillment service do not restart; the identity change is just a `KafkaUser` apply.

The Kafka Exporter is opt-in: set `osacMetering.kafkaExporter.enabled: true` to enable
Strimzi's Kafka Exporter on the Kafka cluster, which reports `kafka_consumergroup_lag`
per group and topic. That flag covers the exporter and its metrics only; the
MeteringConsumerLag alert is a separate opt-in. Set
`osacMetering.kafkaExporter.lagAlert.enabled: true` as well to create the alert rule.
The lag alert only fires if a Prometheus instance both scrapes the exporter and
evaluates the rule — creating the objects is not enough. Enclave does not install or
enable a monitoring stack; make sure one of these holds before relying on the alert:

- OpenShift user-workload monitoring is enabled (`cluster-monitoring-config` with
  `enableUserWorkload: true`) — it scrapes user namespaces and evaluates rules placed
  in them, so the `osac-kafka` namespace is covered; or
- a Prometheus Operator instance is configured to select the `osac-kafka` namespace
  (or all namespaces) for the `PodMonitor`, and for the `PrometheusRule` when the lag
  alert is enabled.

With the exporter enabled and the cluster having the `monitoring.coreos.com/v1`
PodMonitor CRD, the deploy also creates the `PodMonitor` `osac-kafka-exporter` in the
`osac-kafka` namespace — it scrapes the exporter on its `tcp-prometheus` port every
60 seconds. With the lag alert enabled as well and the PrometheusRule CRD present, the
deploy additionally creates the `PrometheusRule` `osac-kafka-exporter` with the
`MeteringConsumerLag` alert: fires when a consumer group is more than
`osacMetering.lagThreshold` (default `15`) heartbeat records behind on a heartbeat topic
for 15 minutes and its lag has not fallen in that window. A consumer that has never
consumed has no lag series, so the alert only fires for live but stalled consumers.

If the lag alert is enabled and no `Ready` user-workload Prometheus pods are found in
`openshift-user-workload-monitoring` (or the pods cannot be listed), the deploy logs a
warning: the resources are still created, but nothing may be scraping or evaluating them
yet. On a cluster running its own monitoring instead of user-workload monitoring the
warning may be spurious — verify your stack selects the `osac-kafka` namespace. Without
the CRDs the corresponding resources are skipped (the deploy logs the skip and succeeds);
the exporter stays enabled and the skipped resources are created on a later deploy once
a monitoring stack is installed. With the exporter disabled the deploy removes the
exporter spec from the `Kafka` custom resource and deletes any `osac-kafka-exporter`
PodMonitor and `MeteringConsumerLag` rule created by an earlier enable. With only the lag
alert disabled the deploy deletes the rule and keeps the exporter and PodMonitor.
Readers and their ACLs work regardless.

### Monetize360 (m360) adapter

To forward usage to a Monetize360 Usage API, enable the m360 adapter:

```yaml
osacMetering:
  m360Adapter:
    enabled: true
    m360:
      apiUrl: "https://m360.example.com/usage"
      apiKeySecret: m360-api-key
      # apiVersion: v1   # default
```

- `apiKeySecret` is the name of a Secret in the `osac` namespace holding the Monetize360
  API key; create it **before** deploying. The adapter mounts it as a required volume, so
  enabling the adapter without the Secret wedges the install.
- `image.repository`, `image.tag` and `image.pullPolicy` optionally override the adapter
  image.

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
| pre-validate fails on trust-manager Bundle | `oc get bundle.trust.cert-manager.io ca-bundle` | Deploy trust-manager plugin first |
| pre-validate fails on `rhbk_oidc_idp_ca_pem` | `enclave tools check-certificate-authority --file config/plugins/rhbk.yaml --key rhbk_oidc_idp_ca_pem` on the Landing Zone | Fix the PEM: blocks must parse, be unexpired, and carry basicConstraints CA:TRUE |
| External tenant IdP TLS fails in Keycloak | `oc get configmap ca-bundle -n keycloak -o jsonpath='{.data.bundle\.pem}'` and check the `keycloak-oidc-idp-ca` Secret in `cert-manager` has label `osac.openshift.io/ca-bundle=additional` | Rerun the RHBK deployment so the shared bundle is updated |
| pre-validate fails on Keycloak | `oc get keycloak -n keycloak` | Deploy rhbk plugin first |
| pre-validate fails on AAP CRD | `oc get crd ansibleautomationplatforms.aap.ansible.com` | Deploy aap plugin first |
| AAP gateway not becoming available | `oc get pods -n osac -l app.kubernetes.io/component=aap-gateway` | AAP takes 30+ minutes; check operator logs |
| Helm chart install fails | `helm status osac -n osac` | Check post-operators secrets exist: `oc get secrets -n osac` |
| PostgreSQL not starting | `oc logs deployment/postgres -n osac` | Check PVC bound (`oc get pvc -n osac`), cert-manager certs issued (`oc get certificates -n osac`) |
| Fulfillment pods CrashLoopBackOff | `oc logs deployment/fulfillment-grpc-server -n osac` | Check `fulfillment-db` secret URL, PostgreSQL reachable, client cert valid |
| Keycloak realm creation fails | Check Keycloak pod logs in `keycloak` namespace | Verify Keycloak route resolves; check `/etc/hosts` in connected mode |
| Bootstrap job fails | `oc logs job -n osac -l app=osac-aap-bootstrap` | Check `config-as-code-ig` and `config-as-code-manifest-ig` secrets |
