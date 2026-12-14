# Landing Zone RPM lock

`rpms.in.yaml` lists the Landing Zone prerequisites. MintMaker refreshes
`rpms.lock.yaml` with `rpm-lockfile-prototype`. Its Konflux tenant needs a RHEL
activation key with access to BaseOS and AppStream.

The bootstrap reader accepts the generated v1 layout for x86_64. It requires
binary RPMs with SHA-256 checksums from RHEL 10 BaseOS or AppStream.

To generate the lock manually, use a registered RHEL 10 host and
[`rpm-lockfile-prototype` v0.31.0](https://github.com/konflux-ci/rpm-lockfile-prototype/releases/tag/v0.31.0)
installed with the system Python's DNF bindings. Get the `sslclientkey` and
`sslclientcert` paths from the host's BaseOS repo configuration
(`dnf config-manager --dump rhel-10-for-x86_64-baseos-rpms`). From the repository
root, run:

```sh
sudo env DNF_VAR_SSL_CLIENT_KEY=/path/to/entitlement-key.pem \
    DNF_VAR_SSL_CLIENT_CERT=/path/to/entitlement.pem \
    "$(command -v rpm-lockfile-prototype)" \
    --outfile rpm/landing-zone/rhel10/rpms.lock.yaml \
    rpm/landing-zone/rhel10/rpms.in.yaml
```

