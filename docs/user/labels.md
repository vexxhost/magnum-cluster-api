# Labels

Magnum cluster template labels are key-value pairs that are used to provide
metadata and configuration information for Kubernetes clusters created through
Magnum.

They can be used to define characteristics such as the operating system,
networking settings, container runtime, Kubernetes version, or any other custom
attributes relevant to the cluster deployment.

## Volumes

If you require your cluster to have the root filesystem on a volume, you can
specify the volume size and type using the following labels:

`boot_volume_size`

:   The size in gigabytes of the boot volume.  If you set this value, it will
    enable boot from volume.
    **Default value**: Unset

`boot_volume_type`

:   The volume type of the boot volume.
    **Default value**: Default volume

`boot_volume_availability_zone`

:   The availability zone for the boot volume.  This is useful when the volume
    type backend is tied to a specific availability zone that differs from the
    compute availability zone.
    **Default value**: Falls back to `availability_zone` label, then empty string.

`etcd_volume_size`

:   The size in gigabytes of the `etcd` volume.  If you set this value, it will
    create a volume for `etcd` specifically and mount it on the system.
    **Default value**: Unset

`etcd_volume_type`

:   The volume type of the `etcd` volume, this can be useful if you want to use an
    encrypted or high performance volume type.
    **Default value**: None

!!! note

    Volume labels cannot be changed once the cluster is deployed.  However, you
    generally do not need a large boot volume since the root filesystem is
    only used for the operating system and container runtime.

## Images

The Cluster API driver for Magnum relies on specific container images for the
deployment process.

`container_infra_prefix`

:   The prefix of the container images to use for the cluster.
    **Default value**: None, defaults to upstream images.

## Network

The way containers talk to each other and the outside world is defined by the networking setup.
This setup decides how information is shared among containers inside and outside the cluster, and
is often accomplished by deploying a driver on each node.

`calico_ipv4pool`

:   IPv4 network in CIDR format.
    It refers to the IPv4 address pool used by the Calico network plugin for allocating IP addresses to pods in Kubernetes clusters.
    **Default value**: 10.100.0.0/16.

`service_cluster_ip_range`

:   IPv4 network in CIDR format.
    Defines the range of IP addresses allocated for Kubernetes services within clusters managed by Magnum.
    These IP addresses are used to expose and connect services.
    **Default value**: 10.254.0.0/16

## Auditing

* `audit_log_enabled`

   Enable audit logs for the cluster.  The audit logs are stored in the
   `/var/log/kubernetes/audit/kube-apiserver-audit.log` file on the control
   plane hosts.

   Default value: `false`

* `audit_log_maxage`

   The number of days to retain audit logs.  This is only effective if the
   `audit_log_enabled` label is set to `true`.

   Default value: `30`

* `audit_log_maxbackup`

   The maximum number of audit log files to retain.  This is only effective if
   the `audit_log_enabled` label is set to `true`.

   Default value: `10`

* `audit_log_maxsize`

   The maximum size in megabytes of the audit log file before it gets rotated.
   This is only effective if the `audit_log_enabled` label is set to `true`.

   Default value: `100`

## Cloud Controller Manager

* `cloud_provider_tag`

   The tag to use for the OpenStack cloud controller provider when bootstrapping
   the cluster.

   Default value: Automatically detected based on `kube_tag` label.

* `octavia_provider`

   The Octavia provider to configure for the load balancers created by the cluster.

   Default value: Octavia default

* `octavia_lb_algorithm`

   The Octavia load balancer algorithm to configure for the load balancers
   created by the cluster (options are `ROUND_ROBIN`, `LEAST_CONNECTIONS`,
   `SOURCE_IP` & `SOURCE_IP_PORT`).

   It's important to note that the OVN provider supports only the `SOURCE_IP_PORT`
   driver as part of it's [limitations](https://docs.openstack.org/ovn-octavia-provider/latest/admin/driver.html).

   Default value (`amphora` provider): `ROUND_ROBIN`
   Default value (`ovn` provider): `SOURCE_IP_PORT`

* `octavia_lb_healthcheck`

   The Octavia Load Balancer members can be monitored with health monitor.
   This must be enabled when externalTrafficPolicy is set to `Local`.

   Default value: `True`

## Container Networking Interface (CNI)

CNI installation and upgrades are managed by
[cluster-api-addon-provider-cni](../admin/cni-lifecycle.md).  Leave the version
label unset to automatically track the newest CNI version compatible with the
cluster's Kubernetes version across upgrades.

### Calico

* `calico_tag`

   Optional Calico version override (for example `3.31` to track the latest
   patch of minor 3.31, or `v3.31.7` to pin a specific patch).  When unset,
   `cluster-api-addon-provider-cni` automatically picks and upgrades to the
   newest Calico version compatible with the cluster's Kubernetes version.

   Default value: Unset (auto-managed)

### Cilium

* `cilium_tag`

   Optional Cilium version override (for example `1.19` to track the latest
   patch of minor 1.19, or `1.19.11` to pin a specific patch).  When unset,
   `cluster-api-addon-provider-cni` automatically picks and upgrades to the
   newest Cilium version compatible with the cluster's Kubernetes version.

   Default value: Unset (auto-managed)

* `cilium_ipv4pool`

   IPv4 network in CIDR format used for the Cilium IPAM pod pool.

   Default value: `10.100.0.0/16`

* `cilium_hubble_ui_enabled`

   Enable the Cilium Hubble UI for network observability. When enabled, both
   the Hubble Relay and Hubble UI components are deployed, allowing users to
   visualize network flows and service dependencies in their clusters.

   Default value: `false`

## Container Storage Interface (CSI)

### Cinder

* `cinder_csi_plugin_tag`

   The version of the Cinder CSI container image to use when bootstrapping the
   cluster.

   Default value: Automatically detected based on `kube_tag` label.

* `cinder_csi_topology`

   Controls the `--feature-gates=Topology=...` flag on the Cinder CSI
   provisioner sidecar. Accepts `true` or `false`; any value other than
   `false` keeps topology enabled.

   Set to `false` when the Cinder availability zone names do not match the
   Nova compute availability zone names. Volumes are then created in the
   default Cinder availability zone and PersistentVolumes do not receive a
   `nodeAffinity` constraint, so pods can be scheduled to any node. This
   requires `[cinder]/cross_az_attach` to be enabled in Nova (the default).

   Default value: `true`

* `cinder_csi_volume_binding_mode`

   The `volumeBindingMode` for all generated `block-*` StorageClasses.
   Accepts `Immediate` or `WaitForFirstConsumer`; any value other than
   `WaitForFirstConsumer` uses `Immediate`.

   The default, `Immediate`, matches the Kubernetes default and the behaviour
   of earlier releases, so deployments with a single availability zone, or
   where volumes can be attached across availability zones, need no change.
   Deployments with multiple availability zones should consider setting
   `WaitForFirstConsumer`.

   With `Immediate`, the volume is created as soon as the PersistentVolumeClaim
   is, in the availability zone of an arbitrary node in the cluster (including
   control plane nodes). With `WaitForFirstConsumer`, the volume is created
   once a pod using it is scheduled, in the availability zone of that pod's
   node. Use `WaitForFirstConsumer` when the Cinder and Nova availability zone
   names match and `[cinder]/cross_az_attach` is disabled in Nova, or when
   node groups are spread across availability zones. PersistentVolumeClaims
   stay `Pending` until a pod uses them.

   This value is set when the cluster is created.

   Default value: `Immediate`

### Manila

* `manila_csi_plugin_tag`

   The version of the Manila CSI container image to use when bootstrapping the
   cluster.

   Default value: Automatically detected based on `kube_tag` label.

* `manila_csi_share_network_id`

   Manila [share network](https://wiki.openstack.org/wiki/Manila/Concepts#share_network) ID.

   Default value: `None`

## Kubernetes

* `api_server_cert_sans`

   Specify the additional Subject Alternative Names (SANs) for the Kubernetes API Server,
   separated by commas.

* `api_server_tls_cipher_suites`

   Specify the list of TLS cipher suites to use for the Kubernetes API server,
   separated by commas.  If not specified, the default list of cipher suites
   will be used using the [Mozilla SSL Configuration Generator](https://ssl-config.mozilla.org/#server=go&config=intermediate).

   Default value: `TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_RSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_RSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305,TLS_ECDHE_RSA_WITH_CHACHA20_POLY1305`

* `auto_healing_enabled`

   Enable auto-healing for the cluster.  This will automatically replace failed
   nodes in the cluster with new nodes (after 5 minutes of not being ready)
   and stops further remediation if more than 40% of the cluster is unhealthy.

   Default value: `true`

* `auto_scaling_enabled`

   Enable auto-scaling for the cluster.  This will automatically scale the
   cluster up and down based on the number of pods running in the cluster.

   Default value: `false`

* `kubelet_tls_cipher_suites`

   Specify the list of TLS cipher suites to use in communication between the
   kubelet and applications, separated by commas.  If not specified, the
   default list of cipher suites will be used.

   Default value: `TLS_ECDHE_ECDSA_WITH_AES_128_GCM_SHA256,TLS_ECDHE_ECDSA_WITH_AES_256_GCM_SHA384,TLS_ECDHE_ECDSA_WITH_CHACHA20_POLY1305`

* `config_profile`

   Select an operator-defined configuration profile rendered through CAPI
   kubeadm config fields.  Supported values depend on the
   `mcapi-config-profiles` ConfigMap in the management cluster.  Profiles can
   include `kubeletConfig`, `files`, `preKubeadmCommands`, and
   `postKubeadmCommands`.  Magnum adds `apiVersion` and `kind` when rendering
   the kubelet patch.  Each of those profile keys can be used on its own.
   String-typed kubelet fields must be quoted in profile YAML when they look
   numeric, for example `reservedSystemCPUs: "0"`.
   Users cannot create new profiles through Magnum labels.  Unknown profile
   names are rejected during cluster validation.  Magnum's cluster update API
   does not currently allow changing `labels`, so change this value after
   creation by upgrading to a cluster template that selects a different profile.
   Passing this label directly to `openstack coe cluster create --labels`
   is rejected unless the value matches the selected cluster template.

   Default value: unset

* `nodegroup_config_profile_set`

   Select an operator-defined nodegroup layout profile from the same
   `mcapi-config-profiles` ConfigMap.  The layout maps nodegroup names to
   profiles and renders MachineDeployment-level `configProfile` overrides.
   Unknown layout profiles or layouts that reference unknown profiles are
   rejected during cluster validation.  Passing this label directly to
   `openstack coe cluster create --labels` is rejected unless the value matches
   the selected cluster template.

   Default value: unset

   Example:

   ```bash
   openstack coe cluster template create k8s-bm-gpu \
     ...same base template options... \
     --labels config_profile=profile-standard \
     --labels nodegroup_config_profile_set=profile-bm-gpu-layout

   openstack coe cluster create bm-gpu \
     --cluster-template k8s-bm-gpu
   ```

   See [Use Cases](use-cases.md#gpu-and-numa-aware-kubelet-tuning) for a
   complete GPU and NUMA-aware cluster example.

* `kubelet_serving_cert_verification_enabled`

   Give every kubelet a serving certificate signed by the cluster CA and make
   the Kubernetes API server verify it whenever it connects to a kubelet, for
   example for `kubectl logs`, `exec`, `port-forward` and metrics.  Without this
   label, kubelets serve a self-signed certificate that the API server doesn't
   verify.

   The cloud needs a certificate approver set up by its operator, see
   [Kubelet serving certificate verification](../admin/kubelet-serving-certificates.md).

   This label can only be set when the cluster is created.

   Default value: `false`

* `kube_tag`

   The version of Kubernetes to use.

   Default value: `v1.25.3`

* `master_lb_floating_ip_enabled`

   Attach a floating IP to the load balancer that fronts the Kubernetes API
   servers.  In order to disable this, you must be running the
   `magnum-cluster-api-proxy` service on all your Neutron network nodes.

   Default value: `true`

## OIDC

* `oidc_issuer_url`

   The URL of the OpenID issuer, only HTTPS scheme will be accepted. If set, it
   will be used to verify the OIDC JSON Web Token (JWT).

   Default value: ``

* `oidc_client_id`

   The client ID for the OpenID Connect client, must be set if `oidc_issuer_url`
   is set.

   Default value: ``

* `oidc_username_claim`

   The OpenID claim to use as the user name.

   Default value: `sub`

* `oidc_username_prefix`

   If provided, all usernames will be prefixed with this value. If not provided,
   username claims other than 'email' are prefixed by the issuer URL to avoid
   clashes. To skip any prefixing, use the default value.

   Default value: `-`

* `oidc_groups_claim`

   If provided, the name of a custom OpenID Connect claim for specifying user
   groups. The claim value is expected to be a string or array of strings.

   Default value: ``

* `oidc_groups_prefix`

   If provided, all groups will be prefixed with this value to prevent conflicts
   with other authentication strategies.

   Default value: ``

## OpenStack

* `fixed_subnet_cidr`

   The CIDR of the fixed subnet to use for the cluster.

   Default value: `10.0.0.0/24`

* `different_failure_domain`

    Enable [failure domain filter](https://github.com/vexxhost/nova-scheduler-filters).
    This spreads cluster nodes across different failure domains.

   Default value: `false`

* `server_group_policies`

    Specify the server group policies. A server group is created for each cluster node group.
    Nodes in a node group are scheduled following the policies specified for the corresponding
    server group.

    Controlplane node group uses the cluster label while other node groups use labels at each
    node group level. If node group label is not configured, cluster level label is applied.

   Default value: `soft-anti-affinity`

## TODO

availability_zone
dns_cluster_domain
calico_ipv4pool
