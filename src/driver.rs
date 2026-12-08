use std::collections::BTreeMap;

use crate::{
    addons::{self, ClusterAddon},
    clients::kubernetes::{self, ClientHelpers},
    cluster_api::clusterresourcesets::ClusterResourceSet,
    cni,
    features,
    magnum::{self},
    resources::ClusterClassBuilder,
};
use k8s_openapi::api::apps::v1::{DaemonSet, Deployment, StatefulSet};
use k8s_openapi::api::core::v1::{Namespace, Secret};
use kube::{
    api::{Api, ListParams, ObjectMeta},
    core::Expression,
    Client,
};
use log::debug;
use pyo3::{create_exception, exceptions::PyException, prelude::*, types::PyType};
use pyo3_async_runtimes::tokio::get_runtime;

create_exception!(magnum_cluster_api, ImmutableFieldError, PyException);

impl From<crate::immutable_fields::Error> for PyErr {
    fn from(err: crate::immutable_fields::Error) -> PyErr {
        PyErr::new::<ImmutableFieldError, _>(err.to_string())
    }
}

#[pyclass]
pub struct Driver {
    client: Client,

    // NOTE(mnaser): The following are legacy values that we need to inject
    //               while we are still in the transition phase.
    namespace: String,
}

/// For this driver, the function that are prefixed with `apply_` can always
/// be called as they are idempotent and will not cause any issues if called
/// multiple times.  On the other hand, functions prefixed with `create_` are
/// not idempotent and should only be called once.
impl Driver {
    fn create_legacy_cluster_resource_set(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
    ) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                // TODO(mnaser): The secret is still being created by the Python
                //               code, we need to move this to Rust.
                self.client
                    .create_or_update_namespaced_resource(
                        &self.namespace,
                        ClusterResourceSet::from(cluster),
                    )
                    .await?;

                Ok(())
            })
        })
    }

    fn apply_cloud_provider_cluster_resource_set(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
        upgrade: bool,
    ) -> PyResult<()> {
        let addon = addons::cloud_controller_manager::Addon::new(cluster.clone());

        Python::detach(py, || {
            get_runtime().block_on(async {
                // NOTE(mnaser): The updated cloud provider resource uses a different set of
                //               labels and annotations (from the Helm chart) than the legacy
                //               ones which was created by manifests. We need to clean up the
                //               legacy resources otherwise it will generate a conflict during
                //               the upgrade.
                //
                //               https://github.com/vexxhost/magnum-cluster-api/issues/580
                if upgrade {
                    debug!("Detecting cluster upgrade, ensuring that the legacy resource set is deleted");

                    let client = cluster.client().await?;

                    let api: Api<Deployment> = Api::namespaced(client.clone(), "kube-system");
                    client.delete_resource(api, "csi-cinder-controllerplugin").await?;

                    let api: Api<DaemonSet> = Api::namespaced(client.clone(), "kube-system");
                    client.delete_resource(api.clone(), "csi-cinder-nodeplugin").await?;
                    client.delete_resource(api.clone(), "openstack-manila-csi-nodeplugin").await?;
                    client.delete_resources(
                        api.clone(),
                        &ListParams::default().labels_from(
                            &Expression::Equal(
                                "k8s-app".into(),
                                "openstack-cloud-controller-manager".into()
                            ).into(),
                        ),
                    ).await?;

                    let api: Api<StatefulSet> = Api::namespaced(client.clone(), "kube-system");
                    client.delete_resource(api, "openstack-manila-csi-controllerplugin").await?;
                }

                // TODO(mnaser): The secret is still being created by the Python
                //               code, we need to move this to Rust.
                self.client
                    .create_or_update_namespaced_resource(
                        &self.namespace,
                        cluster.cluster_addon_cluster_resource_set(&addon)?,
                    )
                    .await?;

                Ok(())
            })
        })
    }

    fn delete_legacy_cluster_resource_set(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
    ) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                let resource_name = ClusterResourceSet::from(cluster).metadata.name.unwrap();

                self.client
                    .delete_resource(
                        Api::<ClusterResourceSet>::namespaced(self.client.clone(), &self.namespace),
                        &resource_name,
                    )
                    .await?;
                self.client
                    .delete_resource(
                        Api::<Secret>::namespaced(self.client.clone(), &self.namespace),
                        &resource_name,
                    )
                    .await?;

                Ok(())
            })
        })
    }

    fn delete_cloud_provider_cluster_resource_set(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
    ) -> PyResult<()> {
        let addon = addons::cloud_controller_manager::Addon::new(cluster.clone());

        Python::detach(py, || {
            get_runtime().block_on(async {
                self.client
                    .delete_resource(
                        Api::<ClusterResourceSet>::namespaced(self.client.clone(), &self.namespace),
                        &addon.secret_name()?,
                    )
                    .await?;
                self.client
                    .delete_resource(
                        Api::<Secret>::namespaced(self.client.clone(), &self.namespace),
                        &addon.secret_name()?,
                    )
                    .await?;

                Ok(())
            })
        })
    }

    fn preflight_cluster_cni(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
        is_single_node: bool,
    ) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                cni::preflight_cluster_cni(&self.client, &self.namespace, cluster, is_single_node)
                    .await?;
                Ok(())
            })
        })
    }

    fn apply_cluster_cni(
        &self,
        py: Python<'_>,
        cluster: &magnum::Cluster,
        is_single_node: bool,
    ) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                cni::apply_cluster_cni(&self.client, &self.namespace, cluster, is_single_node)
                    .await?;
                Ok(())
            })
        })
    }

    fn delete_cluster_cni(&self, py: Python<'_>, cluster: &magnum::Cluster) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                cni::delete_cluster_cni(&self.client, &self.namespace, cluster).await?;
                Ok(())
            })
        })
    }
}

#[pymethods]
impl Driver {
    #[new]
    fn new(namespace: String) -> Result<Self, kubernetes::Error> {
        let client = kubernetes::shared_client()?;

        Ok(Self { client, namespace })
    }

    // TODO(mnaser): We should move this out of the Python-facing implementation once we have
    //               migrated all the code to Rust.
    fn apply_cluster_class(&self, py: Python<'_>) -> Result<(), kubernetes::Error> {
        let metadata = ObjectMeta {
            name: Some(crate::CLUSTER_CLASS_NAME.clone()),
            namespace: Some(self.namespace.clone()),
            ..Default::default()
        };

        let mut openstack_cluster_template = features::OPENSTACK_CLUSTER_TEMPLATE.clone();
        openstack_cluster_template.metadata = metadata.clone();

        let mut openstack_machine_template = features::OPENSTACK_MACHINE_TEMPLATE.clone();
        openstack_machine_template.metadata = metadata.clone();

        let mut kubeadm_control_plane_template = features::KUBEADM_CONTROL_PLANE_TEMPLATE.clone();
        kubeadm_control_plane_template.metadata = metadata.clone();

        let mut kubeadm_config_template = features::KUBEADM_CONFIG_TEMPLATE.clone();
        kubeadm_config_template.metadata = metadata.clone();

        let cluster_class = ClusterClassBuilder::default(metadata.clone());

        Python::detach(py, || {
            get_runtime().block_on(async move {
                self.client
                    .create_or_update_cluster_resource(Namespace::from(self))
                    .await?;
                self.client
                    .create_or_update_namespaced_resource(
                        &self.namespace,
                        openstack_cluster_template,
                    )
                    .await?;
                self.client
                    .create_or_update_namespaced_resource(
                        &self.namespace,
                        openstack_machine_template,
                    )
                    .await?;
                self.client
                    .create_or_update_namespaced_resource(
                        &self.namespace,
                        kubeadm_control_plane_template,
                    )
                    .await?;
                self.client
                    .create_or_update_namespaced_resource(&self.namespace, kubeadm_config_template)
                    .await?;
                self.client
                    .create_or_update_namespaced_resource(&self.namespace, cluster_class)
                    .await?;

                Ok(())
            })
        })
    }

    // TODO(mnaser): We should move this out of the Python-facing implementation once we have
    //               migrated all the code to Rust.
    #[classmethod]
    #[pyo3(signature = (cluster))]
    fn get_cloud_provider_cluster_resource_secret_data(
        _cls: &Bound<'_, PyType>,
        cluster: Py<PyAny>,
        py: Python<'_>,
    ) -> PyResult<Option<BTreeMap<String, String>>> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        let addon = addons::cloud_controller_manager::Addon::new(cluster.clone());
        Ok(cluster.cluster_addon_secret(&addon)?.string_data)
    }

    // TODO(mnaser): We should move this out of the Python-facing implementation once we have
    //               migrated all the code to Rust.
    #[classmethod]
    #[pyo3(signature = (cluster))]
    fn get_cinder_csi_cluster_resource_secret_data(
        _cls: &Bound<'_, PyType>,
        cluster: Py<PyAny>,
        py: Python<'_>,
    ) -> PyResult<Option<BTreeMap<String, String>>> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        let addon = addons::cinder_csi::Addon::new(cluster.clone());
        Ok(cluster.cluster_addon_secret(&addon)?.string_data)
    }

    // TODO(mnaser): We should move this out of the Python-facing implementation once we have
    //               migrated all the code to Rust.
    #[classmethod]
    #[pyo3(signature = (cluster))]
    fn get_manila_csi_cluster_resource_secret_data(
        _cls: &Bound<'_, PyType>,
        cluster: Py<PyAny>,
        py: Python<'_>,
    ) -> PyResult<Option<BTreeMap<String, String>>> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        let addon = addons::manila_csi::Addon::new(cluster.clone());
        Ok(cluster.cluster_addon_secret(&addon)?.string_data)
    }

    #[pyo3(signature = (cluster, is_single_node=false))]
    fn create_cluster(
        &self,
        py: Python<'_>,
        cluster: Py<PyAny>,
        is_single_node: bool,
    ) -> PyResult<()> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        // Validate CNI spec and confirm the ClusterCNI CRD is installed before
        // creating any Kubernetes resources.
        self.preflight_cluster_cni(py, &cluster, is_single_node)?;

        self.apply_cluster_class(py)?;
        self.create_legacy_cluster_resource_set(py, &cluster)?;
        self.apply_cloud_provider_cluster_resource_set(py, &cluster, false)?;
        self.apply_cluster_cni(py, &cluster, is_single_node)?;

        Ok(())
    }

    /// Read-only CNI preflight check (spec validation, CRD reachability, and
    /// immutable `type` check) before mutating Magnum DB or Kubernetes state.
    #[pyo3(signature = (cluster, is_single_node=false))]
    fn preflight_cluster_cni_check(
        &self,
        py: Python<'_>,
        cluster: Py<PyAny>,
        is_single_node: bool,
    ) -> PyResult<()> {
        let cluster: magnum::Cluster = cluster.extract(py)?;
        self.preflight_cluster_cni(py, &cluster, is_single_node)
    }

    #[pyo3(signature = (cluster, is_single_node=false, apply_cluster_class=true))]
    fn upgrade_cluster(
        &self,
        py: Python<'_>,
        cluster: Py<PyAny>,
        is_single_node: bool,
        apply_cluster_class: bool,
    ) -> PyResult<()> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        // Run a read-only CNI preflight check (spec validation, CRD presence,
        // immutable type check) before deleting live workload CCM/CSI pods, and
        // write ClusterCNI only once the earlier upgrade steps succeed.
        self.preflight_cluster_cni(py, &cluster, is_single_node)?;
        if apply_cluster_class {
            self.apply_cluster_class(py)?;
        }
        self.apply_cloud_provider_cluster_resource_set(py, &cluster, true)?;
        self.apply_cluster_cni(py, &cluster, is_single_node)?;

        Ok(())
    }

    /// Snapshot an existing `ClusterCNI` spec as JSON (or `None` if absent)
    /// so an upgrade can restore it if a later step fails.
    fn snapshot_cluster_cni(&self, py: Python<'_>, cluster_name: String) -> PyResult<Option<String>> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                Ok(cni::snapshot_cluster_cni(&self.client, &self.namespace, &cluster_name).await?)
            })
        })
    }

    /// Restore a `ClusterCNI` spec from a snapshot (or delete it when
    /// `snapshot_spec_json` is `None`).
    #[pyo3(signature = (cluster_name, snapshot_spec_json=None))]
    fn restore_cluster_cni(
        &self,
        py: Python<'_>,
        cluster_name: String,
        snapshot_spec_json: Option<String>,
    ) -> PyResult<()> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                cni::restore_cluster_cni(
                    &self.client,
                    &self.namespace,
                    &cluster_name,
                    snapshot_spec_json.as_deref(),
                )
                .await?;
                Ok(())
            })
        })
    }

    /// Reconcile an existing `ClusterCNI` (no-op if none exists) to keep
    /// Cilium's single-node `operator.replicas` aligned after nodegroup changes.
    #[pyo3(signature = (cluster, is_single_node=false))]
    fn reconcile_existing_cluster_cni(
        &self,
        py: Python<'_>,
        cluster: Py<PyAny>,
        is_single_node: bool,
    ) -> PyResult<()> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        Python::detach(py, || {
            get_runtime().block_on(async {
                cni::reconcile_existing_cluster_cni(
                    &self.client,
                    &self.namespace,
                    &cluster,
                    is_single_node,
                )
                .await?;
                Ok(())
            })
        })
    }

    fn delete_cluster(&self, py: Python<'_>, cluster: Py<PyAny>) -> PyResult<()> {
        let cluster: magnum::Cluster = cluster.extract(py)?;

        self.delete_cluster_cni(py, &cluster)?;
        self.delete_cloud_provider_cluster_resource_set(py, &cluster)?;
        self.delete_legacy_cluster_resource_set(py, &cluster)?;

        Ok(())
    }

    /// Return the evaluated `ClusterCNI` status summary for `cluster_name`, or
    /// `None` when no `ClusterCNI` exists (for example on legacy clusters).
    fn get_cluster_cni_status(
        &self,
        py: Python<'_>,
        cluster_name: String,
    ) -> PyResult<Option<Py<PyAny>>> {
        let summary = Python::detach(py, || {
            get_runtime().block_on(async {
                cni::get_cluster_cni_status(&self.client, &self.namespace, &cluster_name).await
            })
        })?;

        summary
            .map(|s| pythonize::pythonize(py, &s).map(|d| d.unbind()))
            .transpose()
            .map_err(Into::into)
    }

    /// Remove `failureDomain: ""` (invalid since Cluster API v1.10) from all
    /// Cluster API objects of a cluster.
    fn clear_empty_failure_domains(
        &self,
        py: Python<'_>,
        cluster_name: String,
    ) -> Result<(), kubernetes::Error> {
        Python::detach(py, || {
            get_runtime().block_on(async {
                crate::failure_domains::clear_empty_failure_domains(
                    &self.client,
                    &self.namespace,
                    &cluster_name,
                )
                .await?;

                Ok(())
            })
        })
    }

    fn resolve_immutable_fields(
        &self,
        py: Python<'_>,
        cluster_name: String,
        labels: std::collections::HashMap<String, String>,
        variables: Py<PyAny>,
    ) -> PyResult<Py<PyAny>> {
        let json_variables: serde_json::Value = pythonize::depythonize(variables.bind(py))?;
        let client = self.client.clone();
        let namespace = self.namespace.clone();

        let json_variables = Python::detach(py, || {
            get_runtime().block_on(async {
                crate::immutable_fields::OPENSTACK_CLUSTER_FIELDS
                    .resolve(
                        &client,
                        &namespace,
                        &cluster_name,
                        &labels,
                        json_variables,
                    )
                    .await
            })
        })?;

        let result = pythonize::pythonize(py, &json_variables)?;
        Ok(result.unbind())
    }
}

impl From<&Driver> for Namespace {
    fn from(driver: &Driver) -> Self {
        Namespace {
            metadata: ObjectMeta {
                name: Some(driver.namespace.to_owned()),
                ..Default::default()
            },
            ..Default::default()
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::clients::kubernetes::fixtures;
    use k8s_openapi::api::core::v1::Namespace;
    use pretty_assertions::assert_eq;

    #[tokio::test]
    async fn test_namespace_for_driver() {
        let (client, api_server) = fixtures::get_test_client();
        api_server.run(fixtures::Scenario::RadioSilence);

        let cluster = Driver {
            client: client.clone(),
            namespace: "magnum-system".to_owned(),
        };

        let namespace = Namespace::from(&cluster);

        assert_eq!(namespace.metadata.name, Some("magnum-system".to_owned()),);
    }
}
