use crate::{
    clients::kubernetes,
    cluster_api::{
        clustercnis::ClusterCni, kubeadmcontrolplane::KubeadmControlPlane, machines::Machine,
    },
    cni,
};
use k8s_openapi::apimachinery::pkg::apis::meta::v1::{Condition, LabelSelector};
use kube::{api::ListParams, Api};
use maplit::btreemap;
use pyo3::{create_exception, exceptions::PyException, prelude::*, types::PyDict};
use pyo3_async_runtimes::tokio::get_runtime;
use std::collections::HashMap;
use thiserror::Error;

/// Whether a condition is true.
///
/// The conditions of the v1beta1 API keep their last status when Cluster API
/// loses the connection to a cluster, so they call a dead one healthy.  Only
/// those of the v1beta2 API become unknown.  Older releases don't have them.
fn condition_is_true(
    type_: &str,
    v1beta2: Option<&Vec<Condition>>,
    v1beta1: Option<&Vec<Condition>>,
) -> bool {
    [v1beta2, v1beta1]
        .into_iter()
        .flatten()
        .find_map(|conditions| conditions.iter().find(|c| c.type_ == type_))
        .is_some_and(|condition| condition.status == "True")
}

trait KubeadmControlPlaneExt {
    fn is_ready(&self) -> bool;
}

impl KubeadmControlPlaneExt for KubeadmControlPlane {
    fn is_ready(&self) -> bool {
        self.status.as_ref().is_some_and(|status| {
            condition_is_true(
                "Available",
                status.v1beta2.as_ref().and_then(|s| s.conditions.as_ref()),
                status.conditions.as_ref(),
            )
        })
    }
}

trait MachineExt {
    fn is_ready(&self) -> bool;
}

impl MachineExt for Machine {
    fn is_ready(&self) -> bool {
        self.status.as_ref().is_some_and(|status| {
            condition_is_true(
                "NodeHealthy",
                status.v1beta2.as_ref().and_then(|s| s.conditions.as_ref()),
                status.conditions.as_ref(),
            )
        })
    }
}

trait ClusterCniExt {
    fn is_ready(&self) -> bool;
}

impl ClusterCniExt for ClusterCni {
    fn is_ready(&self) -> bool {
        cni::evaluate_status(self).ready
    }
}

struct MachineHealthStatusReason(HashMap<String, bool>);

impl<'py> IntoPyObject<'py> for MachineHealthStatusReason {
    type Target = PyDict;
    type Output = Bound<'py, Self::Target>;
    type Error = PyErr;

    fn into_pyobject(self, py: Python<'py>) -> Result<Self::Output, Self::Error> {
        let dict = PyDict::new(py);

        for (name, ready) in self.0 {
            let ready = if ready { "True" } else { "False" };
            dict.set_item(name, ready).unwrap();
        }

        Ok(dict)
    }
}

trait MachineListExt {
    fn to_health_status_reason(&self) -> MachineHealthStatusReason;
}

impl MachineListExt for [Machine] {
    fn to_health_status_reason(&self) -> MachineHealthStatusReason {
        MachineHealthStatusReason(
            self.iter()
                .filter_map(|machine| {
                    machine
                        .spec
                        .infrastructure_ref
                        .name
                        .as_ref()
                        .map(|name| (format!("{}.Ready", name), machine.is_ready()))
                })
                .collect(),
        )
    }
}

create_exception!(magnum_cluster_api, PyMonitorError, PyException);

#[derive(Debug, Error)]
enum MonitorError {
    #[error("Failed to parse label selector: {0}")]
    ParseLabelSelector(#[from] kube::core::ParseExpressionError),

    #[error("Failed to get machines: {0}")]
    GetMachines(kube::Error),

    #[error("Failed to get KubeadmControlPlane: {0}")]
    GetKubeadmControlPlane(kube::Error),

    #[error("Failed to get ClusterCNI: {0}")]
    GetClusterCNI(kube::Error),

    #[error("Failed to get find KubeadmControlPlane: {0}")]
    NoKubeadmControlPlane(String),
}

impl From<MonitorError> for PyErr {
    fn from(err: MonitorError) -> PyErr {
        PyErr::new::<PyMonitorError, _>(err.to_string())
    }
}

#[derive(Debug, PartialEq, Eq)]
struct HealthStatus {
    is_healthy: bool,
    api_ready: bool,
    cni_ready: Option<bool>,
    machines: HashMap<String, bool>,
}

async fn poll_health_status_async(
    client: &kube::Client,
    namespace: &str,
    stack_id: &str,
) -> Result<HealthStatus, MonitorError> {
    let list_params = ListParams::default().labels_from(
        &LabelSelector {
            match_labels: Some(btreemap! {
                "cluster.x-k8s.io/cluster-name".to_string() => stack_id.to_string(),
            }),
            ..Default::default()
        }
        .try_into()
        .map_err(MonitorError::ParseLabelSelector)?,
    );

    let machine_api: Api<Machine> = Api::namespaced(client.clone(), namespace);
    let kcp_api: Api<KubeadmControlPlane> = Api::namespaced(client.clone(), namespace);
    let cni_api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);

    let (machines, kcp_list, cluster_cni) = futures::join!(
        machine_api.list(&list_params),
        kcp_api.list(&list_params),
        cni::get_cluster_cni_opt(&cni_api, stack_id),
    );

    let machines = machines.map_err(MonitorError::GetMachines)?;
    let kcp = kcp_list
        .map_err(MonitorError::GetKubeadmControlPlane)?
        .items
        .into_iter()
        .next()
        .ok_or_else(|| MonitorError::NoKubeadmControlPlane(stack_id.to_string()))?;
    let cni_ready = cluster_cni
        .map_err(MonitorError::GetClusterCNI)?
        .map(|c| c.is_ready());

    let api_ready = kcp.is_ready();
    let is_healthy = api_ready
        && cni_ready.unwrap_or(true)
        && machines.items.iter().all(|machine| machine.is_ready());

    Ok(HealthStatus {
        is_healthy,
        api_ready,
        cni_ready,
        machines: machines.items.to_health_status_reason().0,
    })
}

impl HealthStatus {
    fn into_py_dict<'py>(self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let data = PyDict::new(py);
        data.set_item(
            "health_status",
            if self.is_healthy {
                "HEALTHY"
            } else {
                "UNHEALTHY"
            },
        )?;

        let health_status_reason = MachineHealthStatusReason(self.machines).into_pyobject(py)?;
        health_status_reason.set_item("api", if self.api_ready { "ok" } else { "nok" })?;
        if let Some(ready) = self.cni_ready {
            health_status_reason.set_item("cni", if ready { "ok" } else { "nok" })?;
        }
        data.set_item("health_status_reason", health_status_reason)?;
        Ok(data)
    }
}

#[pyclass]
pub struct Monitor {
    client: kube::Client,
    stack_id: Option<String>,
}

#[pymethods]
impl Monitor {
    #[new]
    #[pyo3(signature = (cluster))]
    fn new(py: Python<'_>, cluster: Py<PyAny>) -> PyResult<Self> {
        let client = kubernetes::shared_client()?;
        let stack_id: Option<String> = cluster
            .bind(py)
            .getattr("stack_id")?
            .extract::<Option<String>>()?
            .filter(|s| !s.is_empty());
        Ok(Self { client, stack_id })
    }

    fn poll_health_status(&self, py: Python<'_>) -> PyResult<Py<PyAny>> {
        let stack_id = match &self.stack_id {
            Some(id) => id,
            None => {
                let data = PyDict::new(py);
                data.set_item("health_status", "UNKNOWN")?;
                data.set_item("health_status_reason", PyDict::new(py))?;
                return Ok(data.into());
            }
        };

        let status = Python::detach(py, || {
            get_runtime().block_on(poll_health_status_async(
                &self.client,
                "magnum-system",
                stack_id,
            ))
        })?;

        Ok(status.into_py_dict(py)?.into())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cluster_api::{
        kubeadmcontrolplane::{KubeadmControlPlaneStatus, KubeadmControlPlaneStatusV1beta2},
        machines::{MachineSpec, MachineStatus, MachineStatusV1beta2},
    };
    use k8s_openapi::{
        api::core::v1::ObjectReference,
        apimachinery::pkg::apis::meta::v1::Time,
    };
    use kube::api::ObjectMeta;
    use maplit::hashmap;
    use pretty_assertions::assert_eq;

    fn build_conditions(conditions: HashMap<&str, &str>) -> Option<Vec<Condition>> {
        Some(
            conditions
                .iter()
                .map(|(type_, status)| Condition {
                    type_: type_.to_string(),
                    status: status.to_string(),
                    last_transition_time: Time(k8s_openapi::jiff::Timestamp::now()),
                    message: "".to_string(),
                    reason: "".to_string(),
                    observed_generation: None,
                })
                .collect::<Vec<_>>(),
        )
        .filter(|vec| !vec.is_empty())
    }

    #[test]
    fn test_kcp_is_not_ready_when_the_connection_is_down() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {"Available" => "True"}),
                v1beta2: Some(KubeadmControlPlaneStatusV1beta2 {
                    conditions: build_conditions(hashmap! {"Available" => "Unknown"}),
                    ..Default::default()
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_machine_is_not_ready_when_the_connection_is_down() {
        let machine = Machine {
            status: Some(MachineStatus {
                conditions: build_conditions(hashmap! {"NodeHealthy" => "True"}),
                v1beta2: Some(MachineStatusV1beta2 {
                    conditions: build_conditions(hashmap! {"NodeHealthy" => "Unknown"}),
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), false);
    }

    #[test]
    fn test_v1beta2_condition_wins_when_it_is_healthy() {
        let machine = Machine {
            status: Some(MachineStatus {
                conditions: build_conditions(hashmap! {"NodeHealthy" => "False"}),
                v1beta2: Some(MachineStatusV1beta2 {
                    conditions: build_conditions(hashmap! {"NodeHealthy" => "True"}),
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), true);
    }

    #[test]
    fn test_kcp_is_ready_when_available_condition_is_true() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {
                    "Available" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert!(kcp.is_ready());
    }

    #[test]
    fn test_kcp_is_not_ready_when_available_condition_is_false() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {
                    "Available" => "False",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_kcp_is_not_ready_when_available_condition_not_present() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {
                    "Ready" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_kcp_is_not_ready_when_conditions_empty() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: Some(vec![]),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_kcp_is_not_ready_when_conditions_none() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {}),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_kcp_is_not_ready_when_status_none() {
        let kcp = KubeadmControlPlane {
            status: None,
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), false);
    }

    #[test]
    fn test_kcp_multiple_conditions_only_cares_about_available() {
        let kcp = KubeadmControlPlane {
            status: Some(KubeadmControlPlaneStatus {
                conditions: build_conditions(hashmap! {
                    "Ready" => "True",
                    "Available" => "True",
                    "CertificatesAvailable" => "True",
                    "ControlPlaneComponentsHealthy" => "True",
                    "EtcdClusterHealthy" => "True",
                    "MachinesCreated" => "True",
                    "MachinesReady" => "True",
                    "Resized" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(kcp.is_ready(), true);
    }

    #[test]
    fn test_machine_is_ready_when_healthy() {
        let machine = Machine {
            status: Some(MachineStatus {
                conditions: build_conditions(hashmap! {
                    "NodeHealthy" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), true);
    }

    #[test]
    fn test_machine_is_not_ready_when_unhealthy() {
        let machine = Machine {
            status: Some(MachineStatus {
                conditions: build_conditions(hashmap! {
                    "NodeHealthy" => "False",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), false);
    }

    #[test]
    fn test_machine_is_not_ready_when_no_condition() {
        let machine = Machine {
            status: Some(MachineStatus::default()),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), false);
    }

    #[test]
    fn test_machine_is_not_ready_with_other_conditions() {
        let machine = Machine {
            status: Some(MachineStatus {
                conditions: build_conditions(hashmap! {
                    "InfrastructureReady" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };

        assert_eq!(machine.is_ready(), false);
    }

    #[test]
    fn test_machine_is_not_ready_with_no_status() {
        let machine = Machine::default();

        assert_eq!(machine.is_ready(), false);
    }

    #[test]
    fn test_machines_to_health_status_dict() {
        let machines = vec![
            Machine {
                metadata: ObjectMeta {
                    name: Some("kube-yx7ky-default-worker-srknv-6l6l2-9dlcm".to_string()),
                    ..Default::default()
                },
                spec: MachineSpec {
                    infrastructure_ref: ObjectReference {
                        name: Some("kube-yx7ky-default-worker-srknv-6l6l2".to_string()),
                        ..Default::default()
                    },
                    ..Default::default()
                },
                status: Some(MachineStatus {
                    conditions: build_conditions(hashmap! {
                        "NodeHealthy" => "True",
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            },
            Machine {
                metadata: ObjectMeta {
                    name: Some("kube-yx7ky-default-worker-7rs4w-wpcdc-h9ln8".to_string()),
                    ..Default::default()
                },
                spec: MachineSpec {
                    infrastructure_ref: ObjectReference {
                        name: Some("kube-yx7ky-default-worker-7rs4w-wpcdc".to_string()),
                        ..Default::default()
                    },
                    ..Default::default()
                },
                status: Some(MachineStatus {
                    conditions: build_conditions(hashmap! {
                        "NodeHealthy" => "False",
                    }),
                    ..Default::default()
                }),
                ..Default::default()
            },
        ];

        let health_status_reason = machines.to_health_status_reason();

        assert_eq!(
            health_status_reason.0,
            hashmap! {
                "kube-yx7ky-default-worker-srknv-6l6l2.Ready".to_string() => true,
                "kube-yx7ky-default-worker-7rs4w-wpcdc.Ready".to_string() => false,
            }
        );
    }

    #[test]
    fn test_cluster_cni_is_ready() {
        use crate::cluster_api::clustercnis::ClusterCniStatus;

        let ready_cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.19.11".to_string()),
                target_version: Some("1.19.11".to_string()),
                conditions: build_conditions(hashmap! {
                    "Ready" => "True",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        assert!(ready_cni.is_ready());

        let upgrading_cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.18.17".to_string()),
                target_version: Some("1.19.11".to_string()),
                conditions: build_conditions(hashmap! {
                    "Ready" => "False",
                }),
                ..Default::default()
            }),
            ..Default::default()
        };
        assert!(!upgrading_cni.is_ready());
    }

    mod poll_health_status_api {
        use super::*;
        use http::{Request, Response, StatusCode};
        use kube::{client::Body, Client};
        use pretty_assertions::assert_eq;
        use rstest::rstest;
        use serde_json::{json, Value};

        fn respond_json(
            send: tower_test::mock::SendResponse<Response<Body>>,
            status: StatusCode,
            body: &Value,
        ) {
            send.send_response(
                Response::builder()
                    .status(status)
                    .body(Body::from(serde_json::to_vec(body).unwrap()))
                    .unwrap(),
            );
        }

        #[derive(Clone, Copy)]
        enum CniResponse {
            Ready,
            Unready,
            JsonNotFound,
            PlainTextNotFound,
        }

        #[rstest]
        #[case::ready_cni(CniResponse::Ready, true, Some(true))]
        #[case::unready_cni(CniResponse::Unready, false, Some(false))]
        #[case::missing_cni_legacy(CniResponse::JsonNotFound, true, None)]
        #[case::missing_crd_plain_text_404(CniResponse::PlainTextNotFound, true, None)]
        #[tokio::test]
        async fn polls_machines_kcp_and_cluster_cni(
            #[case] cni_state: CniResponse,
            #[case] expected_healthy: bool,
            #[case] expected_cni_ready: Option<bool>,
        ) {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");

            let handle = tokio::spawn(async move {
                // futures::join! issues 3 requests concurrently in any order.
                for _ in 0..3 {
                    let (req, send) = server.next_request().await.unwrap();
                    let path = req.uri().path();
                    if path.ends_with("/machines") {
                        respond_json(
                            send,
                            StatusCode::OK,
                            &json!({
                                "apiVersion": "cluster.x-k8s.io/v1beta1",
                                "kind": "MachineList",
                                "metadata": {},
                                "items": [{
                                    "apiVersion": "cluster.x-k8s.io/v1beta1",
                                    "kind": "Machine",
                                    "metadata": { "name": "node-1" },
                                    "spec": {
                                        "clusterName": "kube-abcde",
                                        "bootstrap": {},
                                        "infrastructureRef": { "name": "node-1-infra" },
                                    },
                                    "status": {
                                        "conditions": [{
                                            "type": "NodeHealthy",
                                            "status": "True",
                                            "lastTransitionTime": "2026-12-06T00:00:00Z",
                                            "reason": "",
                                            "message": "",
                                        }],
                                    },
                                }],
                            }),
                        );
                    } else if path.ends_with("/kubeadmcontrolplanes") {
                        respond_json(
                            send,
                            StatusCode::OK,
                            &json!({
                                "apiVersion": "controlplane.cluster.x-k8s.io/v1beta1",
                                "kind": "KubeadmControlPlaneList",
                                "metadata": {},
                                "items": [{
                                    "apiVersion": "controlplane.cluster.x-k8s.io/v1beta1",
                                    "kind": "KubeadmControlPlane",
                                    "metadata": { "name": "kube-abcde-cp" },
                                    "spec": {
                                        "kubeadmConfigSpec": {},
                                        "machineTemplate": { "infrastructureRef": {} },
                                        "version": "v1.34.8",
                                    },
                                    "status": {
                                        "conditions": [{
                                            "type": "Available",
                                            "status": "True",
                                            "lastTransitionTime": "2026-12-06T00:00:00Z",
                                            "reason": "",
                                            "message": "",
                                        }],
                                    },
                                }],
                            }),
                        );
                    } else if path.ends_with("/clustercnis/kube-abcde") {
                        match cni_state {
                            CniResponse::Ready | CniResponse::Unready => {
                                let ready = matches!(cni_state, CniResponse::Ready);
                                respond_json(
                                    send,
                                    StatusCode::OK,
                                    &json!({
                                        "apiVersion": "cni.vexxhost.com/v1alpha1",
                                        "kind": "ClusterCNI",
                                        "metadata": { "name": "kube-abcde", "generation": 1 },
                                        "spec": { "type": "cilium" },
                                        "status": {
                                            "observedGeneration": 1,
                                            "observedVersion": "1.19.11",
                                            "targetVersion": "1.19.11",
                                            "conditions": [{
                                                "type": "Ready",
                                                "status": if ready { "True" } else { "False" },
                                                "reason": if ready { "Ready" } else { "Upgrading" },
                                                "message": "",
                                                "lastTransitionTime": "2026-12-06T00:00:00Z",
                                            }],
                                        },
                                    }),
                                );
                            }
                            CniResponse::JsonNotFound => respond_json(
                                send,
                                StatusCode::NOT_FOUND,
                                &json!({
                                    "kind": "Status",
                                    "apiVersion": "v1",
                                    "status": "Failure",
                                    "reason": "NotFound",
                                    "code": 404,
                                }),
                            ),
                            CniResponse::PlainTextNotFound => {
                                send.send_response(
                                    Response::builder()
                                        .status(StatusCode::NOT_FOUND)
                                        .header("content-type", "text/plain; charset=utf-8")
                                        .body(Body::from("404 page not found\n".as_bytes().to_vec()))
                                        .unwrap(),
                                );
                            }
                        }
                    } else {
                        panic!("unexpected request path: {path}");
                    }
                }
            });

            let status = poll_health_status_async(&client, "magnum-system", "kube-abcde")
                .await
                .expect("poll_health_status_async failed");
            handle.await.unwrap();

            assert_eq!(status.is_healthy, expected_healthy);
            assert!(status.api_ready);
            assert_eq!(status.cni_ready, expected_cni_ready);
            assert_eq!(status.machines.get("node-1-infra.Ready"), Some(&true));
        }

        #[rstest]
        #[case::cni_ready(Some(true), "HEALTHY", Some("ok"))]
        #[case::cni_unready(Some(false), "UNHEALTHY", Some("nok"))]
        #[case::cni_absent(None, "HEALTHY", None)]
        fn health_status_into_py_dict_formats_cni_reason(
            #[case] cni_ready: Option<bool>,
            #[case] expected_health: &str,
            #[case] expected_cni: Option<&str>,
        ) {
            Python::initialize();
            Python::attach(|py| {
                let status = HealthStatus {
                    is_healthy: cni_ready.unwrap_or(true),
                    api_ready: true,
                    cni_ready,
                    machines: hashmap! { "node-1.Ready".to_string() => true },
                };
                let dict = status.into_py_dict(py).unwrap();
                let health: String = dict.get_item("health_status").unwrap().unwrap().extract().unwrap();
                assert_eq!(health, expected_health);

                let reason = dict
                    .get_item("health_status_reason")
                    .unwrap()
                    .unwrap()
                    .cast_into::<PyDict>()
                    .unwrap();
                let api: String = reason.get_item("api").unwrap().unwrap().extract().unwrap();
                assert_eq!(api, "ok");

                let cni: Option<String> = reason
                    .get_item("cni")
                    .unwrap()
                    .map(|v| v.extract().unwrap());
                assert_eq!(cni.as_deref(), expected_cni);
            });
        }
    }
}
