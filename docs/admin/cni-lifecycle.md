# CNI lifecycle management

The Cluster API driver delegates CNI installation, adoption, and upgrades to
[cluster-api-addon-provider-cni][cni-provider], which runs next to Cluster API
in the management cluster.  For every Magnum cluster, the driver creates and
reconciles a `ClusterCNI` (`cni.vexxhost.com/v1alpha1`) custom resource named
after the cluster's `stack_id`, and reads its status back into Magnum.

## Requirements

Before creating or upgrading clusters with this release, install the following
components on the management cluster:

1. **Cluster API v1.12 or later** with the `RuntimeSDK` feature gate enabled
   (`EXP_RUNTIME_SDK=true`) for upgrade sequencing hooks.
2. **Cluster API Add-on Provider for Helm (CAAPH)** v0.6.2 or later
   (`clusterctl init --addon helm`).
3. **[cluster-api-addon-provider-cni][cni-provider]** v0.1.1 or later
   (`clusterctl init --addon cni`) and its `ExtensionConfig`
   (`extensionconfig.yaml`).
4. **RBAC for `magnum-conductor`:** ensure the service account used by
   `magnum-conductor` has `get`, `create`, `update`, and `delete` permissions
   on `clustercnis` in API group `cni.vexxhost.com` within the `magnum-system`
   namespace.

See the [provider README][cni-install] for the `clusterctl.yaml` snippet and
installation commands.

[cni-provider]: https://github.com/vexxhost/cluster-api-addon-provider-cni
[cni-install]: https://github.com/vexxhost/cluster-api-addon-provider-cni#installing

## What the driver does

- **Cluster creation:** creates a `ClusterCNI` matching `network_driver`
  (`cilium` or `calico`) in `magnum-system`.  The legacy `ApplyOnce`
  `ClusterResourceSet` no longer includes Cilium or Calico manifests.
- **Version selection:** when `cilium_tag` or `calico_tag` is unset,
  `ClusterCNI.spec.version` is left empty so the controller selects the newest
  catalog version compatible with the cluster's Kubernetes version and steps it
  forward automatically during Kubernetes upgrades.  Setting a minor
  (for example `1.19` or `3.32`) tracks that minor's latest patch; setting a
  full version pins that patch.
- **Status mapping:** Magnum holds `CREATE_IN_PROGRESS` and `UPDATE_IN_PROGRESS`
  until `ClusterCNI` converges on the current generation with `Ready=True`,
  surfaces progress messages in `status_reason`, and fails fast on terminal CNI
  errors (`NoUpgradePath`, `NoCompatibleVersion`, `DowngradeRejected`,
  `UnknownVersion`, `ConflictingClusterResourceSet`).  Health monitoring also
  reports `cni: ok|nok` in `health_status_reason`.
- **Cluster deletion:** deletes the `ClusterCNI` resource; the underlying
  `HelmReleaseProxy` is owned by the Cluster API `Cluster` and removed with it.

## Adopting existing clusters

Clusters created by earlier releases already have Cilium or Calico installed by
the legacy `ApplyOnce` `ClusterResourceSet`.  When such a cluster is upgraded:

- The driver creates its `ClusterCNI` and removes any CNI manifests from the
  legacy `ClusterResourceSet` Secret.
- `cluster-api-addon-provider-cni` detects the running version on the workload
  cluster, takes over at that exact version (Helm ownership takeover for
  Cilium; Tigera operator migration from `kube-system` to `calico-system` for
  Calico), and then upgrades step-by-step alongside the Kubernetes upgrade.
- If the cluster inherited a pinned `cilium_tag` or `calico_tag` from its
  previous template and the new template omits that label, the pin is cleared
  automatically so the controller can advance the CNI.  To clear an explicit
  cluster-level pin (or a stale pin from an earlier template), set
  `cilium_tag=""` or `calico_tag=""` on the target cluster template.

Legacy clusters that have not yet been upgraded continue to function normally;
status polling and health checks treat a missing `ClusterCNI` as a no-op.

## Private registries and chart mirrors

- **Container images (`container_infra_prefix`):** for Calico, the driver sets
  `ClusterCNI.spec.imageRepository`.  Because `cluster-api-addon-provider-cni`
  deploys Calico via `tigera-operator`, private mirrors must mirror
  `tigera/operator` under `<prefix>/tigera/operator` and operator-managed
  Calico images (such as `calico/node`, `calico/cni`,
  `calico/kube-controllers`, `calico/typha`, `calico/apiserver`, `calico/csi`,
  `calico/node-driver-registrar`, and `calico/pod2daemon-flexvol`) under
  `<prefix>/calico/*`.  For Cilium, the driver maps every Cilium component
  repository through `ClusterCNI.spec.providerConfig` using Magnum's
  `<prefix>/cilium-<component>` naming with `useDigest: false` and leaves
  image tags unmanaged so the chart controls tags across upgrades.
- **Helm chart mirrors:** configure `--catalog-dir` on
  `cluster-api-addon-provider-cni` to point the built-in catalogs at an
  internal HTTP or OCI chart mirror.  Any `chartRepository`,
  `chartCredentials`, or `chartTLSConfig` set directly on an existing
  `ClusterCNI` is preserved across Magnum upgrades.

## Troubleshooting

Check the `ClusterCNI` resources in `magnum-system`:

```console
$ kubectl -n magnum-system get clustercnis
NAME         TYPE     VERSION   TARGET    READY   REASON     AGE
kube-abcde   cilium   1.18.17   1.19.11   False   Upgrading  3d
```

Inspect conditions and events with `kubectl -n magnum-system describe clustercni <stack-id>`,
and check the corresponding `<stack-id>-cni` `HelmReleaseProxy` in `magnum-system`.
