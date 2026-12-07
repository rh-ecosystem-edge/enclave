# Design doc: External mirror registry

## Author/date

rporresm / 2026-10-28

## Tracking JIRA

[OSAC-6929](https://redhat.atlassian.net/browse/OSAC-6929)

## Table of contents

- [Problem Statement](#problem-statement)
- [Goals](#goals)
- [Non-objectives](#non-objectives)
- [Proposal](#proposal)
  - [Overview](#overview)
  - [Design principle](#design-principle)
  - [Terminology](#terminology)
  - [Configuration and mode](#configuration-and-mode)
  - [Mirroring units and unit keys](#mirroring-units-and-unit-keys)
  - [Unit metadata](#unit-metadata)
  - [Building the external registry](#building-the-external-registry)
  - [Validating an external registry](#validating-an-external-registry)
  - [Fail-closed source policy](#fail-closed-source-policy)
  - [Configuring the cluster](#configuring-the-cluster)
  - [Configuring the Landing Zone](#configuring-the-landing-zone)
  - [Mirroring to Quay Enterprise](#mirroring-to-quay-enterprise)
  - [Plugin deployment](#plugin-deployment)
  - [Upgrades](#upgrades)
  - [Security](#security)
  - [Differences from LZ mode](#differences-from-lz-mode)
- [CI](#ci)
- [Testing](#testing)
- [Alternatives considered](#alternatives-considered)
- [Milestones](#milestones)

## Problem Statement

A disconnected Enclave installation always installs mirror-registry on the Landing Zone and
mirrors all content into it, at bootstrap (phase 02) and again on every `sync.sh`.

1. **Disconnected e2e is slow.** Every testing or CI run installs a fresh LZ mirror and mirrors
   the full content from upstream. This also increases our CI costs.
1. **The LZ mirror is hardwired.** It cannot be reused by a different enclave installation.
1. **Customer request.** Customers ask to deploy and operate disconnected clusters from an
   external registry they own instead
   ([GoRI #609](https://github.com/gori-project/GoRI/issues/609), parent
   [GoRI #608](https://github.com/gori-project/GoRI/issues/608)).

## Goals

- Enclave can deploy and operate a disconnected cluster using a customer-owned registry (the
  "external registry") instead of the Landing Zone mirror-registry.
- The external registry is read-only for every enclave flow (bootstrap, sync, upgrade, plugin
  deployment).
- Enclave can tell, before changing anything, whether an external registry is valid for the current
  enclave content and configuration, without depending on a version file.
- The external registry operation and lifecycle are separate from an enclave installation.
- CI exercises the external registry code path and uses it to speed up disconnected e2e.

## Non-objectives

- **Using the external registry as an upstream source for the LZ mirror-registry.**
- **Non-image content from the external registry.** Control binaries, Helm charts and host packages
  keep being fetched from upstream (see
  [Configuring the Landing Zone](#configuring-the-landing-zone)). OCI charts could live in the
  external registry later; repo charts would need repackaging.
- **IBM content.** The IBM-side `icr.io` override and IBM content as mirroring units are a
  follow-up.
- **External registry pruning.** `build` only adds content (see [Upgrades](#upgrades)). The design
  keeps pruning possible: each unit's metadata records its canonical imageset and the list of images
  it mirrored, enough to drive a later `oc-mirror delete` or tag removal per unit. This includes
  removing cluster objects (IDMS/ITMS, CatalogSources) of units a config no longer requires. CI does
  not need it: snapshots are rebuilt from scratch weekly.
- **Delivering the LZ mode convergence with external registry mode.** This design lists every
  difference and how LZ mode is ported to match it (see
  [Differences from LZ mode](#differences-from-lz-mode)); the porting is delivered separately, in
  the LZ convergence milestone (see [Milestones](#milestones)).
- **Changing the external registry endpoint of an installation.** The endpoint is embedded in the
  units' IDMS/ITMS and CatalogSources, the installer-created `image-digest-mirror` IDMS (not managed
  by enclave), the cluster pull secret and CA trust, and on the LZ in the persistent registries.conf
  drop-in, the containers CA trust and the authfile. Supporting it would mean re-pointing all of
  them, including the IDMS/ITMS of units no longer required but kept on the cluster, after checking
  that the new endpoint holds their content.
- **Long-lived CI external registry host.** It avoids per-run restores, but a per-run build is still
  needed for key misses. To be revisited after measuring restore times.

## Proposal

### Overview

An external registry is a container registry owned and operated by the customer, outside the
enclave installation, that holds every container image an installation needs:

1. **The registry operator builds it** with `external-registry.sh build`, from the enclave content
   and the installation's config. This is the only flow that writes to it (see
   [Building the external registry](#building-the-external-registry)).
1. **Every enclave flow validates it first.** `bootstrap.sh`, `sync.sh`, `upgrade.sh` and
   `deploy-plugin` check, before changing anything, that it holds what the config needs. Validity is
   decided by content, not by an enclave version: the content is split into
   [mirroring units](#mirroring-units-and-unit-keys), each identified by a unit key and described by
   a [metadata image](#unit-metadata) stored in the registry; each unit is resolved into
   images and enclave checks every one is there (see
   [Validating an external registry](#validating-an-external-registry)).
1. **Every enclave flow then consumes it read-only**, configuring the cluster and the LZ to pull
   from it (see [Configuring the cluster](#configuring-the-cluster) and
   [Configuring the Landing Zone](#configuring-the-landing-zone)).

The **external registry guarantee**: every container image used by the cluster or the LZ comes from
the external registry, and a pull of an image missing from it fails instead of reaching upstream
(see [Fail-closed source policy](#fail-closed-source-policy)).

When no external registry is configured, behaviour is unchanged: enclave installs and uses the LZ
mirror (LZ mode).

### Design principle

External registry mode behaves like LZ mode, with the same objects, names and code paths, except
where that would break the external registry guarantee (see [Overview](#overview)) or prevent
several installations from sharing an external registry. Every exception is listed in
[Differences from LZ mode](#differences-from-lz-mode). Where external registry mode does better, LZ
mode is fixed separately to match it, rather than keeping two ways of working.

### Terminology

- **External registry:** a customer-owned registry that holds the installation's images, used
  instead of the LZ mirror.
- **LZ mode / external registry mode:** an installation that uses the LZ mirror, or an external
  registry. The mode is fixed at bootstrap.
- **Registry operator:** whoever operates the external registry and runs `external-registry.sh`.
- **Mirroring unit** (or unit): the smallest piece of external registry content that enclave
  builds, keys and validates on its own. Each unit is one oc-mirror imageset with its own unit key,
  metadata image and cluster resources (IDMS/ITMS, CatalogSources). The content of a config is split
  into units so that a config change only affects the units whose content it changes. A unit is
  defined by a filter, and oc-mirror resolves it into images (see
  [Resolving a unit's images](#resolving-a-units-images)).
- **Unit key:** a hash of a unit's definition (see [Key contents](#key-contents)).
- **Unit metadata:** a small image per unit and key, stored in the external registry, that describes
  what a build of that unit produced (see [Unit metadata](#unit-metadata)).
- **Filtered catalog:** the catalog image oc-mirror builds for a catalog unit, containing only the
  selected packages (see [Resolving a unit's images](#resolving-a-units-images)).
- **Fail closed:** a pull of an image missing from the external registry fails with an error,
  instead of falling back to the upstream registry (fail open, the default for IDMS/ITMS and
  registries.conf).

Unit examples:

- A config with `openshift_versions` 4.20.21 and 4.20.32 and `enabled_plugins: [lvms, cnv]`
  requires `ocp-4.20.21`, `ocp-4.20.32`, `catalog-core`, `images-core`, `catalog-lvms` and
  `catalog-cnv`, plus `images-<plugin>` for plugins that declare additional images.
- Changing the channel of the `cnv` operator changes only the `catalog-cnv` key; the other units
  keep their keys, so the metadata and catalogs already in the external registry for them still
  match.
- Deploying `openshift-ai` on day 2 only needs `catalog-openshift-ai` (and `images-openshift-ai` if
  it declares additional images), built with `external-registry.sh build --plugin openshift-ai`,
  whatever the rest of the config is.

### Configuration and mode

New optional config (schema-validated):

- external registry endpoint (host:port, optional namespace/prefix)
- pull-only credentials (secret)
- CA bundle used to trust the external registry (no `tls-verify=false`)

The installation never holds credentials that can write to the external registry. Push credentials
belong to `external-registry.sh build` only and are not part of an installation's config. The
pull-only credentials go where LZ mode puts the LZ mirror credentials: merged into the LZ pull
secret file (`pullSecretPath`) and into the cluster pull secret.

When an external registry is configured it is an **external, runtime dependency**:

- The LZ does not install mirror-registry and the disconnected mirror phase is skipped.
- The cluster (IDMS/ITMS, CatalogSources, install-config mirrors) points at the external registry.
- The external registry must stay reachable for the cluster lifetime: day 2, upgrades, node
  replacement.
- `bootstrap.sh`, `sync.sh`, `upgrade.sh` and `deploy-plugin` treat it as **read only**.

**No mode or endpoint switching.** The mode is fixed at bootstrap: an installation using an
external registry always uses it, and an installation using the LZ mirror never moves to an
external registry. In external registry mode the endpoint (host:port and prefix) is fixed too.
`sync.sh`, `upgrade.sh` and `deploy-plugin` refuse to run if the configured mode or endpoint differs
from the one the installation was bootstrapped with. The registry can be relocated as long as it
keeps the same endpoint (e.g. the same DNS name) and its content; changing the endpoint is a
non-objective (see [Non-objectives](#non-objectives)).

The mode and endpoint are recorded on the LZ following the `migrationTasksFilePath` pattern: a
state file whose path is a default in `defaults/deployment.yaml` (e.g.
`mirrorModeFilePath: "{{ workingDir }}/state/mirror-mode"`, content `lz`, or `external` plus the
endpoint), overridable in config and covered by the schema.

- `bootstrap.sh` writes it in an early step (before any mirroring), not at the end like the
  migration control file, so a failed bootstrap that is re-run with a different mode or endpoint
  is caught too. If the file exists with a different mode or endpoint, bootstrap fails.
- `sync.sh`, `upgrade.sh` and `deploy-plugin` compare it with the configured mode and endpoint and
  exit before changing anything on mismatch.
- An upgrade migration (`playbooks/tasks/migrations/`) writes `lz` for installations that predate
  external registry mode. From then on every flow requires the file: if it is missing (e.g. a
  rebuilt LZ or a wiped `workingDir`), flows fail before changing anything instead of assuming a
  mode. The only exception is a `sync.sh` run before the `upgrade.sh` that applies the migration
  (enclave runs `sync.sh` first): it treats a missing file as `lz` only when the config sets no
  external registry, and fails otherwise.

### Mirroring units and unit keys

The content an installation needs is split into mirroring units so that each part can be built,
identified and validated on its own. A **unit key** identifies the content of one unit: it is a
hash of the unit's definition (what the unit selects), computed without contacting any registry.
Two builds with the same key were built from the same inputs, and a change to what a unit selects
changes that unit's key only.

#### Mirroring units

| Unit | Content | Defined by |
|---|---|---|
| `ocp-<version>` | one OpenShift release payload (+ graph data) | one `openshift_versions` entry (`defaults/platforms.yaml`, config) as a `platform.channels` entry with `minVersion` = `maxVersion` |
| `catalog-core` | core operators from `redhat-operator-index` | catalog `rh_operator_catalog:rh_operator_catalog_version` (`defaults/catalogs.yaml`); packages, channels and version ranges from `operators` (`defaults/operators.yaml`), incl. `csvNames` and `extraMirrorPackages` |
| `catalog-<plugin>` | operators of one plugin, selected from `redhat-operator-index` (or the certified index) and published as `redhat-operator-index-<plugin>` / `mirror-certified-operators-<plugin>` | `operators` and `catalog` of `plugins/<plugin>/plugin.yaml` |
| `images-core` | core `additionalImages` / `blockedImages` (ubi, argocd, vault) | hardcoded in `templates/imagesetconfiguration.yaml.j2` |
| `images-<plugin>` | plugin `additionalImages` incl. Helm-extracted images | `additionalImages` / `blockedImages` of `plugins/<plugin>/plugin.yaml` plus `helm_extract_images.yaml` |

The plugin catalog target name is the same whether the plugin is enabled at bootstrap or deployed
with `make deploy-plugin`, so a plugin unit means the same thing in both paths. A per-unit build
reads the upstream index directly, with `targetCatalog: redhat/redhat-operator-index-<plugin>`: the
intermediate copy of the full index that phase 02 makes today is only needed by its combined run
(see [Differences from LZ mode](#differences-from-lz-mode)).

OCP releases are keyed per release, not per channel range: bootstrap (`fresh=true`) mirrors only
the default version while `sync.sh` (`fresh=false`) mirrors the `openshift_versions` range, so the
same enclave and config render different imagesets depending on the entry point.

#### Key contents

```text
key = hash(canonical unit definition + oc-mirror version + key schema version)
```

- **Canonical unit definition:** the structured, fully expanded unit content (after plugin operator
  collection and Helm extraction), serialized with sorted keys and sorted lists. Not the rendered
  template text: template whitespace or dict iteration order must not change the key.
- **oc-mirror version:** a build with a new oc-mirror gets its own key and metadata instead of
  republishing those of the old one. After an oc-mirror upgrade no key matches exactly until the
  registry is rebuilt, but earlier builds stay usable while they pass the presence check, which
  resolves catalogs with the current oc-mirror (see [Validation procedure](#validation-procedure)).
- **Key schema version:** bumped when the key algorithm or unit semantics change.

Deployment-specific values are excluded from the key:

| Value | Where it appears | Rule |
|---|---|---|
| `quayHostname` / external registry endpoint | skopeo destination of intermediate indexes; `sed` rewrite of `catalog:` to `<host>:8443/redhat/...`; oc-mirror destination | Normalize to a placeholder before hashing |
| External registry path prefix (customer namespace) | oc-mirror destination | Excluded; affects outputs only |
| Credentials / pull secrets / CA | authfiles | Excluded; never stored in metadata |
| `workingDir`, workspace paths, log paths | oc-mirror flags | Excluded |
| `fresh` | changes `openshift_versions` | Neutralized by per-release OCP units |
| oc-mirror tuning (`parallel-*`, retries, timeouts) | oc-mirror flags | Excluded |

Config values that legitimately change content and therefore select units/keys: `enabled_plugins`
(including the auto-added `storage_plugin`), `config/platforms.yaml`,
`config/plugins/<name>.yaml`, operator and catalog overrides.

#### Computing unit keys

The render, canonicalize and hash logic lives in Python under `src/enclave/tools/`, as an
`enclave tools unit-key` subcommand, not in Jinja inside Ansible, so it is covered by pytest like
the rest of `src/` (see [Testing](#testing)). This shared render step is reused by
`external-registry.sh`, `bootstrap.sh`, `sync.sh` and `deploy-plugin`. Keys are never computed by
hashing repo files (too broad: doc changes invalidate; too narrow: misses Helm rendering).

#### Resolving a unit's images

A unit is defined by a filter, known before any mirroring: the catalog and the package, channel
and version ranges (or release versions, or image names) above. Its unit key hashes that
definition. The images that belong to it are only known once oc-mirror resolves the filter
against the source:

- **Catalog units:** oc-mirror reads the index image at its tag, keeps the bundles of each package
  inside the channel and version range, collects each bundle image and its `relatedImages`
  (operator and operand images), and builds a **filtered catalog**: a catalog image whose
  file-based catalog (`/configs`) only contains the selected packages, channels and bundles. It
  pushes it to `targetCatalog`, which is what the CatalogSource serves. The filtered catalog is the
  source index image plus two layers: a whiteout removing `/configs` and the filtered `/configs`.
  The source layers stay in the image as shared blobs, so reading the filtered catalog from the
  image must apply the whiteout (extracting `/configs` with `oc image extract` returns the union
  of both).
- **OCP units:** oc-mirror resolves the release through the update graph to the release image
  and every component image of the payload, by digest, plus the graph image.
- **Image units:** the listed images, as written.

The unit's image list stored in its metadata is read from that resolution: for catalog units, the
bundle images and `relatedImages` of the filtered catalog that oc-mirror leaves in its workspace
(`working-dir/operator-catalogs/<catalog>/<source digest>/filtered-catalogs/<filter hash>/`),
minus `blockedImages`. oc-mirror names that directory after the filter only, not the source
digest, which matches keying units by their definition. As a reference, `catalog-core` for the
current 4.20 content resolves to 34 bundles and 564 images in 300 repositories, and
`ocp-4.20.32` to 191 release images.

### Unit metadata

Each build publishes one small metadata image per unit to the external registry itself, tagged with
the unit key: `enclave-metadata/<unit>:<key>`. It is a plain container image (`FROM scratch`, one
layer with the files), not a custom OCI artifact type: enclave reads it with `oc image extract`,
which it already ships (no new binary such as `oras` on the LZ), and any registry accepts it. It
contains:

- the unit key, metadata format version and build timestamp
- the canonical unit imageset and resolved catalog index digests (traceability)
- for catalog units, the digest of the filtered catalog the build pushed
- for `ocp-<version>` units, the release image digest and the graph image digest (see
  [Validation procedure](#validation-procedure) and
  [Configuring the Landing Zone](#configuring-the-landing-zone))
- the list of images the unit mirrored, read from oc-mirror's resolution (see
  [Resolving a unit's images](#resolving-a-units-images)), for traceability and to keep a later
  per-unit pruning possible
- the oc-mirror `cluster-resources/` that enclave applies to the cluster (IDMS, ITMS,
  CatalogSources, signature ConfigMaps), as oc-mirror generated them for the unit, with a
  placeholder for the registry host and prefix (see [What a build writes](#what-a-build-writes))

There is no moving tag such as `<unit>:latest`: it would point at the metadata of the last build,
which can describe less than another config needs (fewer packages, so IDMS/ITMS missing
repositories it pulls from) even when its images are present because other builds mirrored them.

The registry is the only server; no extra service, no version file in the repo.

### Building the external registry

#### external-registry.sh

A separate entry point (working name `external-registry.sh`) owned by the registry operator:

- `build` — mirror the content required by an enclave config into the external registry, reusing the
  existing mirroring tasks (see [Shared mirroring code](#shared-mirroring-code)).
- `verify` — the same check `bootstrap.sh` / `sync.sh` run (see
  [Validating an external registry](#validating-an-external-registry)), usable standalone.

`build` is the only writer, and the only user of push credentials, which it takes separately from
the installation's config. It is also what CI uses to create an external registry.

It runs on any host with the enclave content and the installation's config, using the same config
layout as the LZ:

- `external-registry.sh build` — every unit the config requires (`enabled_plugins`, platforms,
  overrides). Used for bootstrap and upgrades.
- `external-registry.sh build --plugin <name>` — only that plugin's units (`catalog-<plugin>`,
  `images-<plugin>`), whether or not it is in `enabled_plugins`, reading
  `config/plugins/<name>.yaml` if present as `deploy_plugin.yaml` does. The external registry mode
  counterpart of `make mirror-plugin PLUGIN=<name>`.

`build` is idempotent and safe to re-run: for every requested unit it runs oc-mirror (which skips
images already in the destination, and restores any deleted after a previous build) and
republishes the unit's metadata image.

#### What a build writes

**Nothing a build writes replaces what another key published.** Images are only added, and
everything a build writes under a tag (filtered catalogs and metadata images) is tagged with the
unit key, so builds from different configs sharing the external registry cannot replace each
other's content. Filtered catalogs are pushed with `targetTag` derived from the unit key, never to
the source tag; otherwise a build for a config with fewer packages would remove operators from
catalogs that other installations already use. Re-running `build` with the same key republishes
that key's catalog and metadata together; for catalog units this refreshes the catalog from the
current upstream index.

**Catalogs are consumed by digest.** `build` records the digest of each filtered catalog it pushes
in the unit metadata, and also tags the catalog with that digest (`sha256-<hex>`), so a later
republish under the same key never leaves a catalog untagged while clusters still use it. Flows
validate and apply the catalog by that digest, so a republished key reaches an installation only
at its next `sync.sh`, after validation (see [Validation procedure](#validation-procedure)).

**Tag references in `additionalImages`** (e.g. `registry.redhat.io/ubi8/ubi:latest`) are mirrored
under their source tag, not keyed. A later build may move the tag to the current upstream digest.
Unlike filtered catalogs, configs never disagree on what such a tag selects, only on when it was
resolved, so no build removes content another config chose. Content that must not move is
referenced by digest or by a versioned tag in enclave.

**Stored cluster resources** (in the unit metadata) embed the destination host and prefix.
Different installations may reach the same external registry under different names, so they use a
placeholder for host/prefix that consumers substitute with their configured endpoint. oc-mirror
names a CatalogSource after the destination tag, which here is the key, so `build` stores it
renamed to the name LZ mode gets, derived from the catalog source tag (see
[Configuring the cluster](#configuring-the-cluster)).

#### Shared mirroring code

`mirror_registry.yaml` is split, without behaviour change, into:

- **install registry** — mirror-registry install and Postgres migration (LZ mode only)
- **mirror one imageset** — oc-mirror one imageset to a destination and collect its
  `cluster-resources`

Both modes mirror one unit at a time through "mirror one imageset", so there is one mirroring code
path. `external-registry.sh build` calls it once per mirroring unit, which gives each unit its own
`cluster-resources` without post-processing. Phase 02 in LZ mode is ported to do the same, writing
to the LZ mirror; with the same file and object names produced by the materialize step (see
[Configuring the cluster](#configuring-the-cluster)), the per-unit runs are invisible to the
cluster. Until it is ported, phase 02 calls it once with the combined imageset (see
[Differences from LZ mode](#differences-from-lz-mode)).

The prior art, `playbooks/tasks/mirror_cache.yaml` (the opt-in `mirror-cache` tag of
`02-mirror.yaml`), is replaced by `external-registry.sh` and removed once external registry mode
lands.

#### TLS verification

TLS verification is an input of "mirror one imageset", not hardcoded:

- In external registry mode every access to the external registry verifies TLS against the
  configured CA bundle: `external-registry.sh build` pushes, validation (catalog reads and presence
  checks) and Quay Enterprise mirroring reads. The CA is installed in the containers trust for the
  registry host (`/etc/containers/certs.d/<host:port>/`), never bypassed. Upstream access verifies
  against the system trust.
- Phase 02 in LZ mode passes its current values, so its behaviour does not change (see
  [Differences from LZ mode](#differences-from-lz-mode)).

### Validating an external registry

An external registry is **valid** for an installation when, for every unit the installation needs,
it holds unit metadata and (for catalog units) a filtered catalog that describe that unit, and every
image the unit resolves to. Validity is decided by content, not by an enclave version:

- It is **config aware**: it depends on the enclave content *and* the deployment config (enabled
  plugins, platform/operator overrides).
- One external registry can serve several enclave installations with different configs. Its content
  is the union of what they need.
- **The presence check always decides.** A matching key only proves a unit was built from the same
  inputs, not that its images are still in the registry (deleted or garbage collected after the
  build). A key mismatch is not a failure by itself: the external registry may hold a superset (e.g.
  a wider operator version range).

Keys select the metadata to use, drive CI snapshot lookup (see [CI](#ci)), and give diagnostics
("unit `catalog-odf` has no matching key").

#### Validation procedure

Every product flow validates the units it needs before changing anything: `bootstrap.sh` (all
required units, before generating the ISO), `sync.sh` (all required units, also before
`upgrade.sh`), `deploy-plugin` / `mirror-plugin` (the plugin's units), and
`external-registry.sh verify` standalone. For each unit:

1. **Compute the unit key** with the shared render step (see
   [Computing unit keys](#computing-unit-keys)).
1. **List candidates:** the metadata tagged with the exact key first, then the unit's other metadata
   tags, newest build first.
1. **Resolve the unit's images**, without contacting upstream, depending on the kind of unit:
   - **Catalog units:** build the candidate's resolved imageset, the unit imageset from the shared
     render step with each `catalog:` rewritten to the keyed catalog in the external registry by
     the digest recorded in the candidate's metadata
     (`<registry>/<prefix>/redhat/<targetCatalog>@<catalog digest>`, with `targetTag` set), the
     same rewrite the `*.internal.yaml` imagesets do today for the LZ mirror. Run oc-mirror
     `--dry-run` (mirror-to-mirror, with the external registry as destination) on it: it reads the
     catalog from the external registry and writes the unit's image list to
     `working-dir/dry-run/mapping.txt`, one `source=destination` line per image, without contacting
     the image sources or the destination.
   - **OCP units:** run `oc adm release info --idms-file` on the release digest recorded in the
     candidate's metadata (`quay.io/openshift-release-dev/ocp-release@<digest>`), with the
     candidate's IDMS set to `NeverContactSource`: it reads the payload from the external registry
     and lists every component image by digest. The graph image digest comes from the metadata. A
     dry-run is not used for these units: oc-mirror resolves platform content through the
     Cincinnati graph and reads the release from its source, so validation would depend on upstream,
     and would fail for a release later dropped from its channel.
   - **Image units:** the listed images, as written.
1. **Check presence:** for each image, compute its pull location by applying the candidate's
   IDMS/ITMS to the source reference, as a node would, and request its manifest from the external
   registry (`skopeo inspect --raw`, by digest for digest references; enclave already ships
   skopeo). Every image must be present. An image whose repository the candidate's IDMS/ITMS do not
   map fails too, so the check also proves they cover every repository the config pulls from.
1. **Select** the first candidate that passes. Its catalog, cluster resources and resolved imageset
   are used together by everything that follows: the materialized cluster resources, the
   CatalogSource `image:` (the same digest reference) and Quay Enterprise mirroring. The catalog
   that was validated is the one deployed and mirrored.
1. **No candidate passes:** fail before changing anything, naming the unit and pointing to
   `external-registry.sh build`.

Measured with oc-mirror v2 4.20 and oc 4.20 against an LZ mirror, which is why presence is checked
by enclave and not by oc-mirror, and why OCP units are resolved with oc:

- A mirror-to-mirror `--dry-run` writes only `mapping.txt` (there is no `missing.txt` in this mode)
  and contacts neither the image sources nor the destination: images already in the destination
  are listed as well. It does read the catalog to resolve it (about one minute for a one-package
  catalog). A mirror-to-disk dry-run only checks oc-mirror's local storage.
- Digest references get a `sha256-<hex>` tag at the destination, so presence is checked by digest at
  the location the IDMS gives, which is what nodes pull. On that LZ mirror the check found all 12
  images of the `lvms-operator` catalog present and reported an image never mirrored as missing.
- A platform-only dry-run queries `api.openshift.com/api/upgrades_info/v1/graph`, copies the
  release image from `quay.io` and builds the graph image. With every network access except the LZ
  mirror blocked, `oc adm release info --idms-file` on the 4.20.32 release digest returned its 189
  component digests from the LZ mirror in under a second, and the presence check found all 189.
- oc-mirror v2 resolves a catalog referenced by digest to the same images as by tag.

#### Floating inputs

Catalogs are referenced by floating tags (`redhat-operator-index:v4.20`). Once the external registry
is built, it defines what those tags point to for every installation using it:

- The key hashes the tag as written. Computing it never resolves the tag upstream.
- Packages listed without channels (e.g. `kubevirt-hyperconverged`, an `extraMirrorPackages` entry
  of `metallb-operator`) float the same way: they resolve to the head of their default channel at
  build time.
- Images are resolved against the catalog stored in the external registry, not the current
  upstream index, otherwise any newer upstream publish would report missing images.
- `sync.sh` does not mirror, so catalog content is as fresh as the last `external-registry.sh build`
  of that key, and reaches an installation at its next `sync.sh`.

### Fail-closed source policy

Every pull from the external registry fails closed (see [Terminology](#terminology)). Otherwise an
image missing from the external registry (e.g. deleted after validation) is silently pulled from
upstream whenever it is reachable (CI hosts, sites with some egress), and the gap goes unnoticed.

| Where the pull happens | What enclave does | Fail closed |
|---|---|---|
| LZ: podman and oc-mirror (persistent drop-in; per-run files for Quay Enterprise mirroring) | every source `[[registry]]` in the generated registries.conf has `blocked = true` next to its external registry mirror, which is how MCO renders `NeverContactSource` on nodes | yes |
| LZ: `oc adm release info`, `oc image extract` | `--idms-file` with `NeverContactSource`, which oc honors (oc 4.20) | yes |
| Hosts during discovery (agent ISO: agent, assisted-service, release image) | `bootstrap.sh` supplies `mirror/registries.conf` in the agent installer asset directory, generated from the unit IDMS/ITMS with `blocked = true`; the agent installer loads it instead of rendering one from install-config | yes |
| Bootstrap host | nothing possible (below); relies on the validation before the ISO is generated | no: known limitation |
| Masters and installed cluster | IDMS/ITMS with `mirrorSourcePolicy: NeverContactSource` on every source (see [Configuring the cluster](#configuring-the-cluster)) | yes, from first boot |

**Bootstrap host.** assisted-service writes the cluster install-config with `imageDigestSources`
carrying only source and mirrors (the install-config `sourcePolicy` field only exists from 4.21,
and assisted-service drops it anyway), and the bootstrap host's registries.conf is rendered from
it. `bootstrap.sh` relies instead on the validation it runs for every required unit,
including `ocp-<version>`, before generating the ISO. Known limitation: an image removed from the
external registry during bootstrap can be pulled from upstream by the bootstrap host at a site with
egress. Sites that require strictly external-registry-only pulls block the bootstrap host's egress
to upstream registries.

**Masters.** The installer also creates an `image-digest-mirror` IDMS from `imageDigestSources`,
without a policy. MCO merges all IDMS per source and blocks a source if any of them sets
`NeverContactSource`, and the bootstrap machine-config controller renders from both the installer
manifests and the ABI extra manifests, so masters are fail closed from their first boot. This needs
the install-config sources to match the unit IDMS sources exactly, which holds because
`imageDigestSources` is generated from the `ocp-<version>` unit IDMS.

The external registry is a runtime dependency, so not falling back when it is unavailable is
consistent.

### Configuring the cluster

Applying cluster resources is decoupled from mirroring: "mirror one imageset" only mirrors and
collects, and the apply step moves out of `mirror_registry.yaml`. A **materialize cluster
resources** step fills one mode-independent directory (e.g.
`{{ workingDir }}/config/cluster-resources/`), rebuilt from scratch on every run:

- LZ mode: copied from the oc-mirror workspace.
- External registry mode: resolve the units the config requires (shared render step), extract the
  cluster resources of each unit's [selected metadata](#validation-procedure), substitute the
  host/prefix placeholder with the configured endpoint, set `mirrorSourcePolicy: NeverContactSource`
  on every IDMS/ITMS source, and write them with the LZ mode file and object names (below). Each
  IDMS/ITMS is merged with the object of the same name already on the cluster, keeping every
  existing source→mirror entry, so applying it never removes a mapping (see below).

Every consumer (`configure_ocp_abi.yaml`, `install-config-disconnected.yaml.j2`,
`mirror_registry_cluster_resources.yaml`, `mirror_plugin.yaml`) reads only that directory, with
the same file names (`cs-*.yaml`, `signature-configmap.yaml`, `idms-*.yaml`, `itms-*.yaml`) in both
modes:

| Entry point | Units | Action |
|---|---|---|
| `bootstrap.sh` | all required | copy IDMS/ITMS/CatalogSources/signatures into the ABI manifests; install-config `imageDigestSources` from the `ocp-<version>` unit IDMS (instead of the hardcoded LZ mirror), `additionalTrustBundle` from the configured external registry CA (instead of `quayCAPath`); ABI `mirror/registries.conf` generated from the IDMS/ITMS with `blocked = true` |
| `sync.sh` (and before `upgrade.sh`) | all required | apply CatalogSources, signatures and `idms-oc-mirror` / `itms-oc-mirror`; wait for CatalogSources ready; refresh their catalog pods |
| `deploy-plugin` / `mirror-plugin` | the plugin's units | apply in the single MCO rollout |
| Quay Enterprise mirroring, LZ redirection | IDMS/ITMS | generate the per-run registries.conf and the persistent drop-in |

`sync.sh` applies the IDMS/ITMS on every run so that the external registry is a mirror for every
repository the config needs, not only the ones present at install. Applying an unchanged IDMS does
not trigger an MCO rollout.

`sync.sh` then refreshes the catalog pods of the CatalogSources it applied, versioned and stable,
with the same `restart_catalog_pods.yaml` step as LZ mode. A republished catalog already reaches the
cluster through a new digest in `image:`, which makes OLM recreate the pod. LZ mode derives the
CatalogSource names from the rendered `config/imagesetconfiguration.yaml`; both modes take them from
the materialized directory instead, since external registry mode renders no combined imageset.

Object names are the same in both modes (see [Design principle](#design-principle)):

- **IDMS/ITMS:** the units required by the config (OCP, core catalog and images, enabled plugins)
  are merged into `idms-oc-mirror.yaml` / `itms-oc-mirror.yaml`, with the object names oc-mirror
  generates for the combined phase 02 run. They depend on the content, one per kind of source (e.g.
  `idms-release-0`, `idms-operator-0`, `itms-release-0`, `itms-operator-0`, `itms-generic-0` for the
  current 4.20 content). The units of a plugin deployed with `make deploy-plugin` go to
  `idms-oc-mirror-plugin-<name>.yaml` / `itms-oc-mirror-plugin-<name>.yaml`, with the
  `-plugin-<name>` suffix `mirror_plugin.yaml` adds. The per-unit oc-mirror runs stay internal to
  `external-registry.sh build`.
- **CatalogSources:** the versioned `cs-<targetCatalog>-v<y>` (e.g.
  `cs-redhat-operator-index-v4-20`), followed by the stable alias `cs-<index>` /
  `cs-<index>-<plugin>` that `create_stable_catalog_source_aliases.yaml` creates from it (enclave PR
  #977), and that Subscriptions use. Only the versioned CatalogSource's `image:` differs from LZ
  mode: it points at the validated catalog by digest. A new key, or a republished one, within a
  y-stream updates the versioned CatalogSource in place, and the alias step copies it. A y-stream
  change (e.g. catalog `v4.20` to `v4.21`) adds `cs-<index>-v4-21`, the alias switches to it at
  `sync.sh`, and `cs-<index>-v4-20` is left on the cluster, as in LZ mode.

oc-mirror also generates `cc-*.yaml` (OLMv1 ClusterCatalogs) and `updateService.yaml`. Neither mode
applies them: Subscriptions use CatalogSources, and OSUS reads the graph and release images from
Quay Enterprise. External registry mode does not store them in the unit metadata either.

Units no longer required by the config are not removed from the cluster, consistent with the
external registry being additive and with LZ mode, where sync never removes CatalogSources or IDMS
either. Removing a mirror entry still in use (installed operator, node on an older release) would
break pulls; removal belongs with pruning (see [Non-objectives](#non-objectives)). Since the units
share the merged IDMS/ITMS objects, re-applying them only with the units required now would drop
the repositories of a unit no longer required (e.g. a plugin removed from `enabled_plugins`); the
merge with the objects on the cluster keeps them.

### Configuring the Landing Zone

No image the LZ uses may bypass the external registry. The LZ pulls three images from the release
payload:

| Image | Where | Phase |
|---|---|---|
| `machine-os-images` (RHCOS ISO via `oc image extract`) | `download_content_single_version.yaml` | 01-prepare (`download-content`) |
| `ironic` | `deploy_ironic.yaml` | 07 / hardware setup / upgrade |
| `baremetal-operator` | `deploy_bmo.yaml` | 07 / hardware setup / upgrade |

All three are resolved with `oc adm release info quay.io/openshift-release-dev/ocp-release:<v>` (a
tag) and pulled by digest, so they are already part of the `ocp-<version>` unit: no new units, the
LZ is redirected to the external registry using the same source→mirror mapping as the cluster. IDMS
only applies to digest references, so a tagged release lookup would still go upstream: consumers
reference the release by the digest recorded in the `ocp-<version>` unit metadata
(`ocp-release@sha256:...`) instead of the tag, so the release lookup and the component pulls all go
through the IDMS mapping. The tag is never resolved, as for catalogs. With an external registry the
content exists before phase 01.

The upstream→mirror mapping exists only once: the IDMS/ITMS stored per unit. Every LZ consumer
derives its format from it at consume time:

- `oc adm release info` / `oc image extract` take the IDMS directly (`--idms-file`), with the
  release referenced by digest; they do not read registries.conf.
- podman and oc-mirror get a registries.conf generated from IDMS/ITMS (digest-only for IDMS
  entries, tag-only for ITMS), with the external registry endpoint substituted.
  `templates/registries.conf.j2` and the plugin descriptor `registries:` entries are not used for LZ
  redirection (see [Alternatives considered](#alternatives-considered)).

File ownership:

- **Persistent LZ redirection** (release-payload images) goes in a system drop-in, e.g.
  `/etc/containers/registries.conf.d/enclave-external-registry.conf`, since ironic/BMO run as root
  with `metal3_persistent`.
- **No user-level `~/.config/containers/registries.conf`.** Verified on a RHEL LZ: root and rootless
  podman honor the system drop-in, but rootless podman ignores system drop-ins entirely when the
  user-level file exists, and silently pulls upstream. External registry mode validation fails if it
  exists.
- **oc-mirror runs** (Quay Enterprise mirroring, plugins) use a per-run file via
  `CONTAINERS_REGISTRIES_CONF`; required by the previous point. Verified with oc-mirror v2 (4.20): a
  source on a non-resolvable host mirrored successfully only when the variable pointed to a per-run
  file with a mirror for it.

**Decision:** non-image upstream fetches do not go through the external registry. The LZ keeps
upstream access for:

- Control binaries from `mirror.openshift.com` (`oc`, `helm`, `oc-mirror`; `mirror-registry` not
  needed in external registry mode).
- Helm charts from remote repos (e.g. `charts.jetstack.io`) and OCI charts (e.g. `ghcr.io`).
- Host setup (`dnf`, ansible collections).

### Mirroring to Quay Enterprise

Quay Enterprise in the management cluster is filled from the enclave mirror during bootstrap and on
every `sync.sh` (`quay-disconnected` in `06-day2.yaml`), and for plugins deployed with
`make deploy-plugin` (`mirror_plugin.yaml`). In external registry mode the external registry is that
source. Quay Enterprise is a write target; the external registry stays read only.

- Source catalogs and the upstream→mirror mapping point to the external registry endpoint/prefix.
- For catalog and image units, the imageset is the resolved imageset of each unit's selected
  metadata (see [Validation procedure](#validation-procedure)).
- OCP units are not mirrored with oc-mirror's platform section, which queries the Cincinnati graph
  and reads the release from its source. They are copied by digest from the external registry: the
  release image and the graph image (digests from the unit metadata) and every component image
  (listed with `oc adm release info --idms-file`, as in validation), to the Quay Enterprise
  repositories LZ mode uses (`openshift/release-images`, `openshift/release`,
  `openshift/graph-image`). Enclave generates the matching `idms-release-0-internal` /
  `itms-release-0-internal` objects, with the same names as in LZ mode.
- The oc-mirror run uses a per-run registries.conf generated from the IDMS/ITMS stored in the
  external registry (see [Configuring the Landing Zone](#configuring-the-landing-zone)), and does
  not touch the persistent LZ redirection.
- The external registry CA is trusted wherever the LZ mirror CA is trusted today.

### Plugin deployment

Plugins are deployed in two ways:

- **At bootstrap**, through `enabled_plugins` (`05-operators.yaml` → `deploy_plugins.yaml`): the
  plugin's units are part of the units the config requires, so `external-registry.sh build` builds
  them and the flow validates and applies them with the rest.
- **With `make deploy-plugin`** (`playbooks/deploy-plugin.yaml`), for a plugin not yet in
  `enabled_plugins`. Once deployed, an addon whose operators install on the management cluster is
  recorded in `enabled_plugins` (`enclave tools add-enabled-plugin`), so from then on its units are
  required by the config like those of any enabled plugin: every `sync.sh` and `upgrade.sh`
  validates them, and `external-registry.sh build` without `--plugin` builds them.
- **With `make mirror-plugin`** (`playbooks/mirror-plugin.yaml`), which only mirrors: it deploys
  nothing and does not record the plugin in `enabled_plugins`.

Both share `mirror_plugin_steps.yaml`. Per-unit keys make them cheap to validate: a plugin only
needs `catalog-<plugin>` and `images-<plugin>`, independent of the rest of the config.

For `make deploy-plugin` in external registry mode:

1. Adding a plugin is a registry operator job first: `external-registry.sh build --plugin <name>`.
1. `deploy-plugin` / `mirror-plugin` validate the plugin units and exit before changing anything if
   they are missing. Helm image extraction runs as part of the shared render step, so the plugin
   units are resolved exactly as in `build`.
1. No oc-mirror run into an LZ mirror. The plugin's cluster resources come from the unit metadata,
   named `*-plugin-<name>` as `mirror_plugin.yaml` names them, with the host placeholder
   substituted, and are applied in a single MCO rollout. Once the plugin is recorded in
   `enabled_plugins`, later syncs also merge its repositories into `idms-oc-mirror` /
   `itms-oc-mirror`; the duplicate entries are harmless, since MCO merges mirrors per source.
1. Quay Enterprise mirroring reads from the external registry (see
   [Mirroring to Quay Enterprise](#mirroring-to-quay-enterprise)), with a per-run registries.conf.
1. MCE custom registries are unchanged: they already point spokes to Quay Enterprise.
1. A plugin that declares operators but does not install them on the management cluster
   (`installOperators: false`) and has no Helm charts only targets managed clusters: as in LZ mode,
   its IDMS/ITMS are not applied to the management cluster (they would only roll out its nodes),
   and its managed clusters keep getting their mirrors from the ACM policy of
   `configure_plugin_fleet_mirrors.yaml`, which points at Quay Enterprise.
1. Subscriptions use the stable CatalogSource name `cs-<index>-<plugin>` (enclave PR #977).

`mirror-plugin` no longer mirrors into a registry it owns; it becomes "validate, apply mirror
manifests, mirror to Quay Enterprise". If the plugin units are missing it fails and points to
`external-registry.sh build --plugin <name>`.

### Upgrades

Preparing the external registry for an upgrade is the registry operator's job; enclave only
verifies.

1. The registry operator runs `external-registry.sh build` with the new enclave content and the
   installation's config (`fresh=false`, full `openshift_versions` range).
1. `sync.sh` validates the external registry. If it is not suitable, it exits before changing
   anything. Otherwise it runs as in LZ mode, minus mirroring.
1. `upgrade.sh` runs as in LZ mode.

`external-registry.sh build` is additive only: the running cluster (partially upgraded nodes, node
replacement, rollback, catalogs on old digests) and other installations sharing the external
registry may still need the previous content.

### Security

- Credentials handled as secrets end to end (`no_log`, not in artifacts).
- Installations only hold pull-only credentials: a compromised LZ cannot overwrite external registry
  images or metadata that other installations share.
- User-provided CA bundle trusted by LZ and cluster.
- Diagnostics bundle redacts external registry credentials.

### Differences from LZ mode

External registry mode meets the [external registry guarantee](#overview), over verified TLS. The
current disconnected flow does not: some images bypass the LZ mirror, TLS is not verified, and
mirror misses fall back to upstream whenever it is reachable. Following the
[Design principle](#design-principle), the rows below are the only places where external registry
mode differs, either to meet that guarantee or to let several installations share an external
registry. This is also the only place that describes how LZ mode works today. Every difference is
temporary unless its porting column says otherwise: LZ mode is ported to match in the LZ
convergence milestone (see [Milestones](#milestones)), each row in its own ticket.

| Area | LZ mode today | External registry mode | Porting to LZ mode |
|---|---|---|---|
| LZ release-payload pulls (ISO, ironic, BMO) | pulled from upstream | redirected to the external registry by digest (see [Configuring the Landing Zone](#configuring-the-landing-zone)) | needs ISO extraction moved after phase 02 |
| registries.conf for Quay Enterprise mirroring | `quay_disconnected_start.yaml` and `mirror_plugin.yaml` write a temporary user-level `~/.config/containers/registries.conf` from the hand-maintained `templates/registries.conf.j2` plus plugin `registries` entries, pointing at the LZ mirror, deleted after the run (and left behind on failure); source catalogs from an `*.internal.yaml` imageset rewritten to `{{ quayHostname }}:8443/redhat/...` | per-run file generated from IDMS/ITMS, no user-level file, resolved imageset (see [Mirroring to Quay Enterprise](#mirroring-to-quay-enterprise)) | needs the LZ redirection above |
| TLS verification | `mirror_registry.yaml` runs oc-mirror with `--src-tls-verify=false` and `--dest-tls-verify=false`, and the intermediate index `skopeo copy` with `--dest-tls-verify=false` | verified against the external registry CA and the system trust (see [TLS verification](#tls-verification)) | needs TLS trust for the LZ mirror |
| Source policy | no `mirrorSourcePolicy` or `blocked`: a mirror miss silently falls back to upstream when it is reachable | fail closed: `NeverContactSource` on the cluster, `blocked = true` on the LZ (see [Fail-closed source policy](#fail-closed-source-policy)) | quick fix; a latent bug today, tracked in [OSAC-7042](https://redhat.atlassian.net/browse/OSAC-7042) |
| Agent ISO registries.conf | rendered by the agent installer from install-config `imageDigestSources`, without `blocked` | `mirror/registries.conf` supplied by `bootstrap.sh`, generated from the unit IDMS/ITMS with `blocked = true` (see [Fail-closed source policy](#fail-closed-source-policy)) | part of [OSAC-7042](https://redhat.atlassian.net/browse/OSAC-7042) |
| Images of enabled plugins (`additionalImages`, Helm-extracted) | not mirrored at bootstrap; only `make deploy-plugin` mirrors them | `images-<plugin>` built by `external-registry.sh build` and validated for every enabled plugin | a latent bug today, tracked in [OSAC-7046](https://redhat.atlassian.net/browse/OSAC-7046) |
| Catalog destination tags | the source tag (`v4.20`): the skopeo step copies the full upstream index into the LZ mirror and oc-mirror pushes the filtered catalog over it, at the same repository and tag; any oc-mirror run that does not repeat the skopeo copy first (e.g. an Ansible retry after a partial run) reads the already filtered catalog as its source and stacks a second whiteout and filtered layer pair on top | a tag derived from the unit key; the source is the upstream index and is never overwritten, and builds for different configs never overwrite each other (see [What a build writes](#what-a-build-writes)) | not needed: an LZ mirror serves one installation |
| Catalog references on the cluster | CatalogSources reference the catalog by tag | by the digest of the validated catalog, so a key republished by a later build reaches an installation only after its next `sync.sh` validates it (see [What a build writes](#what-a-build-writes)) | not needed: the installation is the only writer of its LZ mirror |
| Catalog freshness | every `sync.sh` run re-resolves the tags and mirrors the latest upstream index into the LZ mirror | as fresh as the last `external-registry.sh build` of that key (see [Floating inputs](#floating-inputs)) | inherent: `sync.sh` does not write to an external registry |
| IDMS/ITMS applied by `sync.sh` | `sync.sh` applies only CatalogSources and signatures from the oc-mirror workspace (`mirror_registry_cluster_resources.yaml`); the LZ mirror IDMS/ITMS reach the cluster only through the ABI manifests at install and `make deploy-plugin`. Repositories added later still work because `quay-disconnected`, also run by `sync.sh`, applies IDMS/ITMS mapping the same sources to Quay Enterprise, seeded from the LZ mirror | `sync.sh` also applies `idms-oc-mirror` / `itms-oc-mirror`, so the external registry mirrors every repository (see [Configuring the cluster](#configuring-the-cluster)) | apply them on sync too |
| OCP content in Quay Enterprise | oc-mirror's platform section, which queries the Cincinnati graph at `api.openshift.com` and reads the release through the LZ mirror | copied by digest from the external registry, no Cincinnati (see [Mirroring to Quay Enterprise](#mirroring-to-quay-enterprise)) | optional |
| Plugin catalog source | phase 02 copies the full upstream index into the LZ mirror as `redhat-operator-index-<plugin>` with skopeo, then filters it, so its combined run produces one CatalogSource per plugin | each per-unit build reads the upstream index directly with `targetCatalog: redhat/redhat-operator-index-<plugin>`; same CatalogSource names | comes with phase 02 per-unit runs |
| oc-mirror runs | one combined run in phase 02, whose imageset bundles OCP (`platform`), core operators and all enabled plugins' catalogs (`catalog_operators` in `02-mirror.yaml`, plugin operators collected by `collect_core_plugin_operators.yaml`) and core images (so "core" is not a stable unit: enabling a plugin changes it); `make deploy-plugin` renders one imageset per plugin | one run per unit, for per-unit keys and metadata; internal, the cluster gets the same objects (see [Shared mirroring code](#shared-mirroring-code)) | port phase 02 to per-unit runs; no migration needed, since object names are the same |

Not a difference: the bootstrap host cannot fail closed in either mode (see
[Fail-closed source policy](#fail-closed-source-policy)).

## CI

CI-only snapshot/restore. Purpose: test the external registry path and speed up disconnected e2e.

### Where the external registry runs

On the **hypervisor host** (the AWS host), not inside the LZ VM, created per run from an EBS
snapshot:

- it is genuinely external to the enclave, which makes the test representative of a customer
  external registry
- the EBS volume mounts directly, no disk passthrough into the guest
- LZ cleanup/reinstall cannot affect it

`vm_infra.py` owns it: stable registry hostname, DNS record, endpoint and CA emitted in
`cluster-env.sh`. The hostname and CA must be **stable across runs** (independent of the generated
cluster name) so the snapshot's certs stay valid; the CI CA lives in CI secrets.

### Storage: EBS snapshot with Provisioned Rate for Volume Initialization

- The snapshot holds all registry state: Quay storage (blobs, ~150 GB), Postgres, config.
- Restore with provisioned initialization rate (~$0.0036/GB, ~$0.55 per run at 150 GB), not FSR.
  Predictable time to fully initialized volume.
- S3 → EC2 in the same region has no transfer charge, so S3 remains a fallback if EBS proves
  awkward, but EBS avoids a download/extract step.
- Requires IAM permissions on the runner (create/attach/detach/delete volume, create/describe
  snapshot) and reliable cleanup to avoid orphaned volumes.

### Snapshot lookup and publishing

- A snapshot holds the union of the units needed by the CI configs. Its **snapshot key** is a hash
  of the sorted unit keys of that union; snapshots are tagged with it and a `ready` marker set only
  after `verify` passes. Lookup = describe snapshots by snapshot key + ready.
- **Only post-merge runs on protected branches (`main`, `stable`) publish snapshots.** PR runs
  never do.
- Weekly rebuild from scratch on each protected branch to pick up new catalog content.
- **Retention:** snapshots older than 14 days are deleted. The weekly rebuild guarantees every
  protected branch always has a snapshot younger than 14 days, so no "last used" tracking is
  needed. A run whose key was deleted (e.g. an old unrebased PR) misses and builds on the host.

### Flows

| Run | Snapshot key found | Behaviour |
|---|---|---|
| PR | yes | Restore snapshot, deploy via external registry path |
| PR | no (PR changes mirror inputs, or main snapshot not ready yet) | Build external registry as pre-install step on the host, deploy via external registry path, report the miss |
| protected branch post-merge | no | Build, verify, snapshot, tag ready |
| nightly | n/a | No external registry: exercise LZ mirror-registry install end to end |

The content key removes the race condition: a PR that needs content not yet published misses and
builds its own; once the protected branch publishes, later PRs hit. No moving "latest" snapshot
pointer to coordinate.

### Mirror validation gate

The e2e "Phase 2.5 - Validate mirror artifacts" step (`make -f Makefile.ci validate-mirror`,
`mirror_validation.yaml`) checks LZ Quay health, the LZ pull secret and the oc-mirror workspace
IDMS/ITMS/CatalogSource manifests. None of these exist in external registry mode. External registry
mode runs replace it with `external-registry.sh verify` plus checks on the materialized
`cluster-resources` directory; LZ-mode runs (nightly) keep the current gate.

## Testing

### Unit tests

`enclave tools unit-key` (see [Computing unit keys](#computing-unit-keys)) is covered by pytest:

- **Stable:** reordering plugins or packages, template whitespace, hostname, prefix, `workingDir`,
  oc-mirror tuning → same key.
- **Sensitive:** changing an operator version range, an OCP release, additional or blocked images,
  Helm-extracted images, enabling a plugin, an oc-mirror upgrade → only the affected unit's key
  changes.
- **Schema version bump** → every key changes.
- Floating tags are hashed as written, never resolved.

End to end, the CI flows already exercise the hit path (PRs), the miss-and-build path (PRs changing
mirror inputs) and LZ mode (nightly).

### Integration tests

A separate GitHub Actions workflow, delivered with external registry mode (see
[Milestones](#milestones)), runs on PRs touching the external registry code (the unit key command,
`external-registry.sh`, and the validation and materialize tasks). It needs no cluster, OCP payload
or hardware, so it runs on a standard runner in minutes:

- a throwaway registry container with TLS from a test CA, standing in for the external registry
- a fixture catalog image with one or two tiny operator bundles, and a few tiny additional images
- fixture enclave configs that select them as units

Each scenario runs `external-registry.sh build` and the validation procedure (through
`external-registry.sh verify`, or the product flow entry point where the scenario needs it) against
that registry:

- exact hit → valid
- superset (wider range, extra plugin) → key mismatch, presence check passes → valid
- newest candidate's IDMS/ITMS do not map a required repository, an older one does → older one
  selected
- two configs build the same unit with different packages → neither catalog nor metadata is
  overwritten
- missing unit → fails before changing anything
- release image missing from the external registry → `bootstrap.sh` fails at validation, before
  generating the ISO
- day-2 plugin with units missing / present
- oc-mirror version change → key mismatch, presence check decides
- key republished while an installation uses it → the installation keeps its validated catalog
  until its next `sync.sh`
- unit no longer required by the config → its mappings stay in the IDMS/ITMS on the cluster
- mode file missing after the migration → `sync.sh`, `upgrade.sh` and `deploy-plugin` fail before
  changing anything
- OCP unit validated with upstream unreachable → resolved and checked from the external registry
- key matches but an image was deleted after the build → fails
- host alias / prefix → placeholder substituted correctly
- wrong CA or credentials → clear error, not an oc-mirror failure
- LZ release lookups in external registry mode → no request to upstream registries
- configured external registry endpoint differs from the recorded one → `sync.sh`, `upgrade.sh` and
  `deploy-plugin` fail before changing anything
- image missing from the external registry while upstream is reachable → validation fails

## Alternatives considered

**Extending the prior art**
([enclave PR #34](https://github.com/rh-ecosystem-edge/enclave/pull/34)). It pushes to an external
registry from inside the installation workflow, duplicating `mirror_registry.yaml`, and nothing
consumes the result. The external registry lifecycle must be separate from an installation, and the
mirroring code must be shared, not copied.

**An enclave version attached to the external registry.** It needs a version for an enclave that is
not delivered as a git repository, i.e. a version file in the repo, which the team has been
reluctant to add. It is also too coarse: any enclave change would invalidate the external registry,
while only changes to mirrored content should. Unit keys plus a presence check remove that moving
part.

**A key alone, without a presence check.** A matching key proves a unit was built from the same
inputs, not that its images are still in the registry. A key mismatch is also not proof of a missing
image when the external registry holds a superset.

**Hashing repo files for the key.** Too broad (documentation changes invalidate the external
registry) and too narrow (misses Helm rendering and config-driven content).

**A dedicated metadata service, or a custom OCI artifact type.** Both add a moving part: an extra
server next to the registry, or a new binary such as `oras` on the LZ and a dependency on registry
artifact support. A plain image read with `oc image extract` works with any registry and with what
enclave already ships.

**Storing registries.conf in the unit metadata.** It would be a second, podman-specific copy of
the upstream→mirror mapping that can drift from the IDMS/ITMS.

**Reusing `templates/registries.conf.j2` for LZ redirection.** The template is a hand-maintained
list of upstream namespaces hardcoded to `{{ quayHostname }}:8443`, duplicating what oc-mirror
records in IDMS/ITMS; `oc adm release info` / `oc image extract` do not read registries.conf at all;
and the user-level file it is written to disables system-wide redirection for rootless podman (see
[Configuring the Landing Zone](#configuring-the-landing-zone)), so it conflicts with a permanent
redirection.

**A moving `<unit>:latest` metadata tag and catalogs pushed to their source tag.** Each build
would replace what the previous one published, so a build for a config with fewer packages
would remove operators from catalogs and repositories from IDMS/ITMS that other installations
sharing the external registry rely on. Everything a build tags is keyed instead (see
[What a build writes](#what-a-build-writes)).

**Consuming catalogs by tag.** A key republished by a later build would replace the catalog under
running installations, which could serve it before any flow validates it.

**Keying OCP per channel range.** Bootstrap and `sync.sh` mirror different ranges, so the same
enclave and config would produce different keys depending on the entry point.

**Switching modes on an existing installation.** The mirror entries, CatalogSource images and LZ
redirection all point at a different registry in each mode, so moving between modes would need
re-pointing all of them, as for an external registry endpoint change.

**Following external registry endpoint changes on sync.** Re-applying only the required units'
IDMS/ITMS leaves units no longer required, but kept on the cluster, pointing at the previous
endpoint, and with `NeverContactSource` their pulls fail once it is retired. Doing it safely needs
the work listed in [Non-objectives](#non-objectives), for an operation a stable registry DNS name
avoids.

**Running the CI external registry inside the LZ VM.** It would avoid nothing (the LZ is a VM
anyway), needs a disk passthrough into the guest, is less representative of a customer external
registry, and LZ cleanup/reinstall could affect it.

**Restoring the CI external registry from S3, or from EBS with FSR.** S3 needs a download/extract
step. FSR costs more than a provisioned initialization rate and does not give a predictable time to
a fully initialized volume. S3 stays as a fallback.

**Failing PRs that miss the CI snapshot.** A PR that changes mirror inputs, or runs before the
protected branch publishes, would always fail. Building on the host keeps those PRs green; strict
misses for PRs that do not touch mirror inputs are a later milestone (see
[Milestones](#milestones)).

## Milestones

1. **External registry mode**, delivered together and tested manually in the baremetal
   environment; CI keeps running LZ mode unchanged:
   - split `mirror_registry.yaml` into "install registry" and "mirror one imageset", and introduce
     the materialize cluster resources step consumed by bootstrap and sync, with no change in
     behaviour for existing installations
   - shared render step and unit key (`enclave tools unit-key`) with its unit tests
   - `external-registry.sh build` / `verify`, external registry configuration and mode file, and
     external registry mode consumption in `bootstrap.sh`, `sync.sh` and `upgrade.sh`, including
     LZ registry redirection; removal of `playbooks/tasks/mirror_cache.yaml`
   - external registry mode for day 2: Quay Enterprise mirroring and `deploy-plugin` /
     `mirror-plugin`
   - the integration tests workflow (see [Integration tests](#integration-tests))
1. **CI**: the PR e2e runs go through an external registry: registry host owned by `vm_infra.py`,
   EBS snapshot publishing and lookup, and the external registry mode mirror validation gate.
1. **LZ convergence**: port LZ mode to match every row of
   [Differences from LZ mode](#differences-from-lz-mode) that is not marked as not needed or
   inherent, each in its own ticket: fail-closed source policy and agent ISO registries.conf
   ([OSAC-7042](https://redhat.atlassian.net/browse/OSAC-7042)), images of enabled plugins
   ([OSAC-7046](https://redhat.atlassian.net/browse/OSAC-7046)), TLS verification, LZ
   redirection and generated registries.conf for Quay Enterprise mirroring (needs ISO extraction
   after phase 02), IDMS/ITMS applied by `sync.sh`, phase 02 per-unit runs (which drop the
   intermediate plugin index copy), and optionally OCP content in Quay Enterprise without
   Cincinnati.
1. **Strict CI misses**: fail PRs that miss the CI snapshot without touching mirror inputs, which
   signals a broken publishing pipeline, instead of building the external registry on the host.
