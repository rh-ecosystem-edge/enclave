# External registry mode

In a disconnected installation, Enclave installs `mirror-registry` on the Landing Zone and
mirrors all content into it. In **external registry mode** a registry you own and operate is used
instead: you fill it with `external-registry.sh build`, and every Enclave flow (bootstrap, sync,
upgrade, plugin deployment) only reads from it, after checking that it holds what the
configuration needs. See the [design doc](design/external-mirror-registry.md) for the details.

## Requirements

- A container registry reachable from the Landing Zone and the cluster for the lifetime of the
  cluster (day 2, upgrades, node replacement), with TLS from a CA you provide.
- A **stable endpoint**: the registry `host:port` and optional path prefix are fixed when the
  installation is bootstrapped. You can move the registry, but it must keep the same endpoint
  (e.g. the same DNS name) and its content.
- **Pull-only credentials** for the installation, and separate **push credentials** for
  `external-registry.sh build`. Push credentials are never stored in the Enclave config.
- The host running `external-registry.sh build` needs upstream access (`registry.redhat.io`,
  `quay.io`, ...) and the Enclave content with the installation config.

The mode is fixed at bootstrap: an installation using the Landing Zone mirror cannot move to an
external registry, and the other way around.

## Configure

Add the `externalRegistry` block to `config/global.yaml` (see the
[configuration reference](CONFIGURATION_REFERENCE.md#external-registry-configuration)):

```yaml
externalRegistry:
  endpoint: registry.example.com:8443
  prefix: enclave
  username: enclave-pull
  password: YourPullPassword
  caBundle: |
    -----BEGIN CERTIFICATE-----
    ...
    -----END CERTIFICATE-----
```

## Build the registry

On a host with the Enclave content and the installation config, with an authfile holding the push
credentials of the registry:

```bash
./external-registry.sh build --push-authfile /path/to/push-auth.json
```

It mirrors every unit the configuration requires (one per OpenShift release in
`openshift_versions`, the core catalog and images, and each enabled plugin's catalog and images)
and publishes a small metadata image per unit (`enclave-metadata/<unit>:<key>`). Re-running it is
safe; content is only added, so other installations sharing the registry are not affected.

Check the result without changing anything:

```bash
./external-registry.sh verify
```

For each unit, `[OK]` means the registry holds it; `[FAIL]` lists why each candidate was rejected
(missing or unmapped images).

## Install

Run `bootstrap.sh` as usual. It validates the external registry before changing anything, then
trusts its CA and redirects the Landing Zone image pulls to it, and configures the cluster to pull
from it. Pulls fail instead of reaching upstream when an image is missing.

The bootstrap host itself cannot be prevented from falling back to upstream registries. If your
site requires strictly external-registry-only pulls, block the bootstrap host egress to upstream
registries.

## Day 2

- **Sync and upgrades:** build the registry with the new Enclave content first
  (`external-registry.sh build`), then run `sync.sh` and `upgrade.sh`. `sync.sh` validates the
  registry and stops before changing anything if a unit is missing. Catalogs are as fresh as the
  last build.
- **Plugins:** build the plugin first, then deploy it:

  ```bash
  ./external-registry.sh build --push-authfile /path/to/push-auth.json --plugin <name>
  make deploy-plugin PLUGIN=<name>
  ```

- Quay Enterprise in the management cluster is filled from the external registry.

## Limitations

- Changing the external registry endpoint of an installation is not supported.
- Control binaries, Helm charts and host packages are still fetched from upstream by the Landing
  Zone; only container images come from the external registry.
- Content is never removed from the registry by Enclave.
