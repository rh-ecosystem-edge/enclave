# Enclave Experiences

An Experience is a collection of plugins and functionality that together form a customer experience.

| Experience | Description |
|------------|-------------|
| **VMaaS** | VMs as a Service — virtual machine provisioning on OpenShift Virtualization |
| **CaaS** | Containers as a Service — OpenShift cluster provisioning with Hosted Control Planes |
| **BMaaS** | Bare Metal as a Service — bare metal server provisioning and lifecycle management |

The `vmaas` experience includes the `cnv` plugin (OpenShift Virtualization) before `osac`. It does not select a storage backend. The cluster needs a dynamic StorageClass, normally from the Enclave `storage_plugin`. Set `osacProfilesList` so it includes `vmaas`. The Wizard writes that list when the VMaaS flavor is selected. OSAC chart 0.4.0 expects CNV on the same cluster that OSAC targets.
