//! CNI lifecycle management via `cluster-api-addon-provider-cni`.
//!
//! Instead of bundling static Calico manifests or a single vendored Cilium
//! Helm chart in the legacy `ApplyOnce` `ClusterResourceSet`, Magnum declares
//! a `ClusterCNI` (`cni.vexxhost.com/v1alpha1`) per cluster and reads back its
//! status. The standalone controller installs, adopts, and upgrades the CNI
//! alongside Kubernetes upgrades.

use std::{collections::BTreeMap, str::FromStr};

use json_patch::{Patch as JsonPatch, PatchOperation};
use kube::{
    api::{Api, ObjectMeta, Patch, PatchParams},
    Client, Resource,
};
use maplit::btreemap;
use pyo3::{
    create_exception,
    exceptions::{PyException, PyRuntimeError},
    prelude::*,
};
use serde::Serialize;
use serde_json::{json, Value};
use strum::{AsRefStr, EnumString};
use thiserror::Error;

use crate::{
    clients::kubernetes::ClientHelpers,
    cluster_api::clustercnis::{ClusterCni, ClusterCniSpec},
    magnum::{self, ClusterError},
};

/// Server-Side Apply field manager for Magnum-owned `ClusterCNI` fields.
const FIELD_MANAGER: &str = "magnum-cluster-api";

/// Supported CNI drivers managed via `cluster-api-addon-provider-cni`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, EnumString, AsRefStr)]
#[strum(serialize_all = "lowercase")]
pub enum CniDriver {
    Calico,
    Cilium,
}

impl CniDriver {
    pub const fn tag_label(self) -> &'static str {
        match self {
            Self::Calico => "calico_tag",
            Self::Cilium => "cilium_tag",
        }
    }
}

/// `ClusterCNI` `Ready=False` reasons that require user or operator action and
/// will not resolve on their own (matching `hooks/hooks.go` in
/// `cluster-api-addon-provider-cni`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, EnumString, AsRefStr)]
pub enum TerminalReadyReason {
    NoUpgradePath,
    NoCompatibleVersion,
    DowngradeRejected,
    UnknownVersion,
    ConflictingClusterResourceSet,
}

create_exception!(magnum_cluster_api, CniValidationError, PyException);

#[derive(Debug, Error)]
pub enum CniError {
    #[error(transparent)]
    Cluster(#[from] ClusterError),

    #[error("unsupported CNI network driver: {0}")]
    UnsupportedDriver(String),

    #[error("invalid CNI version {0:?}: expected MAJOR.MINOR or MAJOR.MINOR.PATCH (with optional leading 'v')")]
    InvalidVersion(String),

    #[error("cannot change immutable ClusterCNI type from {existing:?} to {requested:?}")]
    ImmutableTypeChange { existing: String, requested: String },

    #[error(
        "ClusterCNI CRD (cni.vexxhost.com/v1alpha1) is not installed on the management cluster"
    )]
    CrdNotInstalled,

    #[error("failed to serialize or deserialize ClusterCNI snapshot: {0}")]
    Snapshot(#[from] serde_json::Error),

    #[error(transparent)]
    Kubernetes(#[from] kube::Error),

    #[error(transparent)]
    Client(#[from] crate::clients::kubernetes::Error),
}

impl From<CniError> for PyErr {
    fn from(err: CniError) -> Self {
        match err {
            CniError::UnsupportedDriver(_)
            | CniError::InvalidVersion(_)
            | CniError::ImmutableTypeChange { .. }
            | CniError::CrdNotInstalled => PyErr::new::<CniValidationError, _>(err.to_string()),
            other => PyErr::new::<PyRuntimeError, _>(other.to_string()),
        }
    }
}

/// Summary of a `ClusterCNI`'s observed state exposed to Python status polling
/// and Rust health monitoring.
#[derive(Clone, Debug, PartialEq, Eq, Serialize)]
pub struct ClusterCNIStatusSummary {
    pub ready: bool,
    pub generation_current: bool,
    pub terminal_failure: bool,
    pub upgrade_compatible: Option<bool>,
    pub reason: Option<String>,
    pub message: Option<String>,
    pub observed_version: Option<String>,
    pub target_version: Option<String>,
}

/// Return the Magnum label key holding an optional version override for the
/// given `network_driver`, if supported.
pub fn tag_label_for_driver(network_driver: &str) -> Option<&'static str> {
    CniDriver::from_str(network_driver)
        .ok()
        .map(CniDriver::tag_label)
}

/// Python-callable wrapper around [`tag_label_for_driver`].
#[pyfunction(name = "cni_tag_label")]
pub fn py_cni_tag_label(network_driver: &str) -> Option<&'static str> {
    tag_label_for_driver(network_driver)
}

/// Validate an optional CNI version override (`calico_tag` or `cilium_tag`)
/// for `network_driver`, returning the normalized version (`None` when unset
/// or blank).
///
/// Pure function with no Kubernetes client or Tokio runtime, safe to invoke
/// synchronously from `magnum-api` validation hooks.
pub fn validate_cni_version(
    network_driver: &str,
    version: Option<&str>,
) -> Result<Option<String>, CniError> {
    CniDriver::from_str(network_driver)
        .map_err(|_| CniError::UnsupportedDriver(network_driver.to_owned()))?;
    normalize_version(version)
}

/// Python-callable wrapper around [`validate_cni_version`].
#[pyfunction(name = "validate_cni_version", signature = (network_driver, version=None))]
pub fn py_validate_cni_version(
    network_driver: &str,
    version: Option<&str>,
) -> PyResult<Option<String>> {
    Ok(validate_cni_version(network_driver, version)?)
}

/// Compute the updated cluster labels for a cluster upgrade.
///
/// Always returns a new map so callers reassign `cluster.labels` rather than
/// mutating it in place (required for `oslo_versionedobjects` dirty tracking).
pub fn sync_cni_labels(
    network_driver: &str,
    old_template_labels: &BTreeMap<String, String>,
    new_template_labels: &BTreeMap<String, String>,
    cluster_labels: &BTreeMap<String, String>,
) -> BTreeMap<String, String> {
    let mut updated = cluster_labels.clone();
    let Some(tag_key) = tag_label_for_driver(network_driver) else {
        return updated;
    };

    if let Some(raw_new_tag) = new_template_labels.get(tag_key) {
        let new_tag = raw_new_tag.trim();
        if new_tag.is_empty() {
            updated.remove(tag_key);
        } else {
            updated.insert(tag_key.to_owned(), new_tag.to_owned());
        }
    } else if let Some(current_tag) = updated.get(tag_key) {
        if old_template_labels
            .get(tag_key)
            .map(String::as_str)
            .map(str::trim)
            == Some(current_tag.trim())
        {
            updated.remove(tag_key);
        }
    }

    updated
}

/// Python-callable wrapper around [`sync_cni_labels`].
#[pyfunction(name = "sync_cni_labels")]
pub fn py_sync_cni_labels(
    network_driver: &str,
    old_template_labels: BTreeMap<String, String>,
    new_template_labels: BTreeMap<String, String>,
    cluster_labels: BTreeMap<String, String>,
) -> BTreeMap<String, String> {
    sync_cni_labels(
        network_driver,
        &old_template_labels,
        &new_template_labels,
        &cluster_labels,
    )
}

/// Check that `version` matches the `ClusterCNI` CRD pattern
/// `^v?[0-9]+\.[0-9]+(\.[0-9]+)?$`.
fn is_valid_version(version: &str) -> bool {
    let trimmed = version.strip_prefix('v').unwrap_or(version);
    let parts: Vec<&str> = trimmed.split('.').collect();
    (parts.len() == 2 || parts.len() == 3)
        && parts
            .iter()
            .all(|part| !part.is_empty() && part.chars().all(|c| c.is_ascii_digit()))
}

fn normalize_version(raw: Option<&str>) -> Result<Option<String>, CniError> {
    let Some(value) = raw.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    if !is_valid_version(value) {
        return Err(CniError::InvalidVersion(value.to_owned()));
    }
    Ok(Some(value.to_owned()))
}

fn normalize_registry(raw: Option<&str>) -> Option<&str> {
    raw.map(|s| s.trim().trim_end_matches('/'))
        .filter(|s| !s.is_empty())
}

fn mirrored_cilium_image(prefix: &str, component: &str) -> Value {
    json!({
        "repository": format!("{prefix}/cilium-{component}"),
        "useDigest": false,
    })
}

fn cilium_provider_config(
    cluster: &magnum::Cluster,
    registry: Option<&str>,
    is_single_node: bool,
) -> BTreeMap<String, Value> {
    // Preserve Magnum's Cilium settings so both fresh installs and adoption of
    // legacy ClusterResourceSet installs stay consistent:
    // - portmap chaining for hostPort support
    // - k8s.serviceProxyName = "cilium" (cilium/cilium#9207)
    // - sessionAffinity = true when running alongside kube-proxy (cilium/cilium#16197)
    let mut config = json!({
        "cni": { "chainingMode": "portmap" },
        "k8s": { "serviceProxyName": "cilium" },
        "sessionAffinity": true,
    });

    // Upstream Cilium defaults operator.replicas to 2 with host anti-affinity,
    // which cannot schedule on a single-node cluster under Helm --wait.
    if is_single_node {
        json_patch::merge(&mut config, &json!({ "operator": { "replicas": 1 } }));
    }

    if cluster.labels.is_cilium_hubble_ui_enabled() {
        json_patch::merge(
            &mut config,
            &json!({
                "hubble": {
                    "relay": { "enabled": true },
                    "ui": { "enabled": true },
                },
            }),
        );
    }

    // Magnum mirrors quay.io/cilium/<comp> as <prefix>/cilium-<comp> rather
    // than <prefix>/<comp>, so mirror overrides go through providerConfig
    // without pinning `tag` (the chart supplies the tag on each upgrade step).
    if let Some(prefix) = registry {
        json_patch::merge(
            &mut config,
            &json!({
                "image": mirrored_cilium_image(prefix, "cilium"),
                "operator": { "image": mirrored_cilium_image(prefix, "operator") },
                "envoy": { "image": mirrored_cilium_image(prefix, "cilium-envoy") },
                "certgen": { "image": mirrored_cilium_image(prefix, "certgen") },
                "hubble": {
                    "relay": { "image": mirrored_cilium_image(prefix, "hubble-relay") },
                    "ui": {
                        "backend": { "image": mirrored_cilium_image(prefix, "hubble-ui-backend") },
                        "frontend": { "image": mirrored_cilium_image(prefix, "hubble-ui") },
                    },
                },
                "clustermesh": {
                    "apiserver": { "image": mirrored_cilium_image(prefix, "clustermesh-apiserver") },
                },
                "nodeinit": { "image": mirrored_cilium_image(prefix, "startup-script") },
                "preflight": { "image": mirrored_cilium_image(prefix, "cilium") },
            }),
        );
    }

    serde_json::from_value(config).expect("cilium_provider_config builds a JSON object")
}

/// Build the desired `ClusterCNI` resource for a Magnum cluster.
pub fn build_cluster_cni(
    cluster: &magnum::Cluster,
    is_single_node: bool,
) -> Result<ClusterCni, CniError> {
    let stack_id = cluster.stack_id()?;
    let registry = normalize_registry(cluster.labels.container_infra_prefix.as_deref());
    let driver = CniDriver::from_str(&cluster.cluster_template.network_driver).map_err(|_| {
        CniError::UnsupportedDriver(cluster.cluster_template.network_driver.clone())
    })?;

    let (version, image_repository, provider_config) = match driver {
        CniDriver::Cilium => (
            normalize_version(cluster.labels.cilium_tag.as_deref())?,
            None,
            Some(cilium_provider_config(cluster, registry, is_single_node)),
        ),
        CniDriver::Calico => (
            normalize_version(cluster.labels.calico_tag.as_deref())?,
            registry.map(str::to_owned),
            None,
        ),
    };

    Ok(ClusterCni {
        metadata: ObjectMeta {
            name: Some(stack_id),
            labels: Some(btreemap! {
                "cluster-uuid".to_owned() => cluster.uuid.clone(),
            }),
            ..Default::default()
        },
        spec: ClusterCniSpec {
            r#type: driver.as_ref().to_owned(),
            version,
            kube_proxy_replacement: None,
            // Omit podCIDRs so Cilium inherits Cluster.spec.clusterNetwork.pods.cidrBlocks
            // and Calico's tigera-operator auto-derives on new clusters while preserving
            // existing IPPools during adoption.
            pod_cid_rs: None,
            image_repository,
            chart_repository: None,
            chart_credentials: None,
            chart_tls_config: None,
            provider_config,
        },
        status: None,
    })
}

fn ssa_payload(
    name: &str,
    labels: Option<&BTreeMap<String, String>>,
    spec: &ClusterCniSpec,
) -> Value {
    let mut metadata = json!({ "name": name });
    if let Some(labels) = labels {
        metadata["labels"] = json!(labels);
    }
    json!({
        "apiVersion": ClusterCni::api_version(&()),
        "kind": ClusterCni::kind(&()),
        "metadata": metadata,
        "spec": spec,
    })
}

/// Create or update the cluster's `ClusterCNI` via Server-Side Apply so
/// controller- and operator-owned fields (`ownerReferences`, annotations such
/// as `cni.vexxhost.com/next-kubernetes-version`, immutable `chartRepository`,
/// `chartCredentials`, `chartTLSConfig`, extra labels, and custom
/// `providerConfig` keys) are preserved natively by Kubernetes.
pub async fn apply_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster: &magnum::Cluster,
    is_single_node: bool,
) -> Result<ClusterCni, CniError> {
    let desired = build_cluster_cni(cluster, is_single_node)?;
    let name = desired
        .metadata
        .name
        .as_deref()
        .expect("build_cluster_cni sets metadata.name");
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    let payload = ssa_payload(name, desired.metadata.labels.as_ref(), &desired.spec);

    let applied = match api
        .patch(
            name,
            &PatchParams::apply(FIELD_MANAGER).force(),
            &Patch::Apply(&payload),
        )
        .await
    {
        Ok(cni) => cni,
        Err(kube::Error::Api(ref err)) if err.code == 404 => return Err(CniError::CrdNotInstalled),
        Err(err) => return Err(CniError::Kubernetes(err)),
    };

    // If a prior scale-down wrote `operator.replicas: 1` via JSON Patch
    // (`reconcile_existing_cluster_cni`, outside SSA field management) and a
    // subsequent best-effort scale-up patch failed, SSA alone will not remove
    // it because `FIELD_MANAGER` never owned that key. Clear any stale
    // `replicas: 1` here while preserving operator-customized replica counts.
    if desired.spec.r#type == CniDriver::Cilium.as_ref() && !is_single_node {
        if let Some(patch) = cilium_operator_replicas_patch(&applied, false) {
            return Ok(api
                .patch(name, &PatchParams::default(), &Patch::Json::<()>(patch))
                .await?);
        }
    }

    Ok(applied)
}

/// Read-only preflight check for `create_cluster` and `upgrade_cluster`:
/// validates the desired `ClusterCNI` spec, confirms the `ClusterCNI` CRD is
/// reachable, and verifies any existing `ClusterCNI` has the same immutable
/// `spec.type` before mutating Kubernetes or live workload resources.
pub async fn preflight_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster: &magnum::Cluster,
    is_single_node: bool,
) -> Result<(), CniError> {
    let desired = build_cluster_cni(cluster, is_single_node)?;
    let name = desired
        .metadata
        .name
        .as_deref()
        .expect("build_cluster_cni sets metadata.name");
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);

    match api.get(name).await {
        Ok(remote) if remote.spec.r#type != desired.spec.r#type => {
            Err(CniError::ImmutableTypeChange {
                existing: remote.spec.r#type,
                requested: desired.spec.r#type,
            })
        }
        Ok(_) => Ok(()),
        Err(kube::Error::Api(ref err)) if is_missing_object(err) => Ok(()),
        Err(kube::Error::Api(ref err)) if err.code == 404 => Err(CniError::CrdNotInstalled),
        Err(err) => Err(CniError::Kubernetes(err)),
    }
}

/// Whether a 404 is about the object and not about its resource, which means
/// that the CRD is not installed.
///
/// Only the former names the object in `details`. The reason can't tell them
/// apart: since Kubernetes 1.38, `kube-apiserver` answers with a JSON `Status`
/// of reason `NotFound` for an unknown path, too, instead of plain text.
fn is_missing_object(err: &kube::core::Status) -> bool {
    err.code == 404
        && err
            .details
            .as_ref()
            .is_some_and(|details| !details.name.is_empty())
}

/// Recursively project `value` onto the keys owned by a Kubernetes
/// `managedFields` `fieldsV1` tree (`f:<key>` entries).
fn project_fields_v1(value: &Value, fields: &serde_json::Map<String, Value>) -> Value {
    let field_entries: Vec<(&str, &Value)> = fields
        .iter()
        .filter_map(|(k, v)| k.strip_prefix("f:").map(|name| (name, v)))
        .collect();
    if field_entries.is_empty() {
        if fields.contains_key(".") && value.is_object() {
            return json!({});
        }
        return value.clone();
    }
    let Some(obj) = value.as_object() else {
        return value.clone();
    };
    let mut projected = serde_json::Map::new();
    for (name, child_fields) in field_entries {
        if let Some(child_val) = obj.get(name) {
            let projected_child = match child_fields.as_object() {
                Some(child_map) if !child_map.is_empty() => project_fields_v1(child_val, child_map),
                _ => child_val.clone(),
            };
            projected.insert(name.to_owned(), projected_child);
        }
    }
    Value::Object(projected)
}

#[derive(serde::Serialize, serde::Deserialize)]
struct ClusterCniSnapshot {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    labels: Option<BTreeMap<String, String>>,
    spec: Value,
    /// Full pre-upgrade `spec` so rollback can restore any non-Magnum-owned
    /// fields displaced by `apply_cluster_cni(..., force=true)` (such as
    /// JSON-patched `operator.replicas: 1`, operator-set `imageRepository`, or
    /// custom Cilium `providerConfig` keys) via RFC 6902 JSON Patch without
    /// claiming `FIELD_MANAGER` SSA ownership.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    full_spec: Option<Value>,
}

/// Build an RFC 6902 JSON Patch restoring any keys present in `orig_spec` that
/// are missing or altered in `restored_spec`, skipping `Remove` ops so keys
/// concurrently added by an operator between snapshot and rollback are kept.
fn restore_displaced_spec_patch(restored_spec: &Value, orig_spec: &Value) -> Option<JsonPatch> {
    let diff = json_patch::diff(
        &json!({ "spec": restored_spec }),
        &json!({ "spec": orig_spec }),
    );
    let ops: Vec<PatchOperation> = diff
        .0
        .into_iter()
        .filter(|op| matches!(op, PatchOperation::Add(_) | PatchOperation::Replace(_)))
        .collect();
    if ops.is_empty() {
        None
    } else {
        Some(JsonPatch(ops))
    }
}

/// Snapshot the Magnum-managed `ClusterCNI` fields as JSON (or `None` if
/// absent) so `upgrade_cluster` can roll back a `ClusterCNI` write via
/// Server-Side Apply without losing `metadata.labels["cluster-uuid"]` or
/// stealing ownership of operator-managed `spec.providerConfig` /
/// `spec.imageRepository` keys.
pub async fn snapshot_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster_name: &str,
) -> Result<Option<String>, CniError> {
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    let Some(remote) = get_cluster_cni_opt(&api, cluster_name).await? else {
        return Ok(None);
    };
    let remote_val = serde_json::to_value(&remote)?;
    let full_spec = remote_val.get("spec").cloned();

    let managed_fields_v1 = remote
        .metadata
        .managed_fields
        .as_deref()
        .and_then(|entries| {
            entries.iter().find(|entry| {
                entry.manager.as_deref() == Some(FIELD_MANAGER)
                    && entry.operation.as_deref() == Some("Apply")
                    && entry.subresource.as_deref().unwrap_or("").is_empty()
            })
        })
        .and_then(|entry| entry.fields_v1.as_ref())
        .and_then(|fv1| fv1.0.as_object());

    let (labels, spec) = if let Some(fields_v1) = managed_fields_v1 {
        let projected = project_fields_v1(&remote_val, fields_v1);
        let labels = projected
            .pointer("/metadata/labels")
            .and_then(|v| serde_json::from_value::<BTreeMap<String, String>>(v.clone()).ok())
            .filter(|m| !m.is_empty());
        let mut spec = projected.get("spec").cloned().unwrap_or_else(|| json!({}));
        if let Some(spec_obj) = spec.as_object_mut() {
            spec_obj
                .entry("type".to_owned())
                .or_insert_with(|| json!(remote.spec.r#type));
        }
        (labels, spec)
    } else {
        // No `FIELD_MANAGER` Apply entry exists yet (for example an operator
        // pre-created the ClusterCNI). Only snapshot `type` and `version` for
        // the SSA payload so forced SSA rollback never claims ownership of
        // operator-managed `providerConfig` or `imageRepository` fields.
        let labels = remote
            .metadata
            .labels
            .as_ref()
            .and_then(|m| m.get("cluster-uuid"))
            .map(|uuid| btreemap! { "cluster-uuid".to_owned() => uuid.clone() });
        let managed = ClusterCniSpec {
            r#type: remote.spec.r#type,
            version: remote.spec.version,
            ..Default::default()
        };
        (labels, serde_json::to_value(&managed)?)
    };

    let snapshot = ClusterCniSnapshot {
        labels,
        spec,
        full_spec,
    };

    Ok(Some(serde_json::to_string(&snapshot)?))
}

/// Restore a `ClusterCNI` to a previously captured snapshot via Server-Side
/// Apply, or delete it if `snapshot_spec_json` is `None` (meaning it did not
/// exist before the failed upgrade).
pub async fn restore_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster_name: &str,
    snapshot_spec_json: Option<&str>,
) -> Result<(), CniError> {
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    let Some(spec_json) = snapshot_spec_json else {
        client.delete_resource(api, cluster_name).await?;
        return Ok(());
    };
    let snapshot: ClusterCniSnapshot = serde_json::from_str(spec_json)?;
    let mut metadata = json!({ "name": cluster_name });
    if let Some(labels) = snapshot.labels {
        metadata["labels"] = json!(labels);
    }
    let payload = json!({
        "apiVersion": ClusterCni::api_version(&()),
        "kind": ClusterCni::kind(&()),
        "metadata": metadata,
        "spec": snapshot.spec,
    });
    let restored = api
        .patch(
            cluster_name,
            &PatchParams::apply(FIELD_MANAGER).force(),
            &Patch::Apply(&payload),
        )
        .await?;
    // Restore any non-Magnum-owned fields that the failed forced SSA apply
    // displaced and SSA rollback then removed (for example JSON-patched
    // `operator.replicas: 1`, an operator-set `imageRepository`, or custom
    // Cilium `providerConfig` keys) via JSON Patch without claiming SSA
    // ownership under `FIELD_MANAGER`.
    if let Some(orig_spec) = snapshot.full_spec {
        let restored_spec = serde_json::to_value(&restored.spec)?;
        if let Some(patch) = restore_displaced_spec_patch(&restored_spec, &orig_spec) {
            api.patch(
                cluster_name,
                &PatchParams::default(),
                &Patch::Json::<()>(patch),
            )
            .await?;
        }
    }
    Ok(())
}

/// Build an RFC 6902 JSON Patch updating only `spec.providerConfig.operator.replicas`
/// for Cilium single-node sizing, returning `None` when no change is needed.
fn cilium_operator_replicas_patch(cni: &ClusterCni, is_single_node: bool) -> Option<JsonPatch> {
    let cfg = cni.spec.provider_config.as_ref();
    let op = cfg
        .and_then(|m| m.get("operator"))
        .and_then(Value::as_object);

    let ops = if is_single_node {
        if op.and_then(|m| m.get("replicas")) == Some(&json!(1)) {
            return None;
        }
        match (cfg, op) {
            (None, _) => vec![json!({
                "op": "add",
                "path": "/spec/providerConfig",
                "value": { "operator": { "replicas": 1 } },
            })],
            (Some(_), None) => vec![json!({
                "op": "add",
                "path": "/spec/providerConfig/operator",
                "value": { "replicas": 1 },
            })],
            (Some(_), Some(_)) => vec![json!({
                "op": "add",
                "path": "/spec/providerConfig/operator/replicas",
                "value": 1,
            })],
        }
    } else {
        // Only clear Magnum's own single-node override (`replicas: 1`),
        // leaving any operator-customized replica count untouched.
        let op = op?;
        if op.get("replicas") != Some(&json!(1)) {
            return None;
        }
        let (test_path, test_value, remove_path) = if op.len() == 1 {
            if cfg.map(BTreeMap::len) == Some(1) {
                (
                    "/spec/providerConfig",
                    json!({ "operator": { "replicas": 1 } }),
                    "/spec/providerConfig",
                )
            } else {
                (
                    "/spec/providerConfig/operator",
                    json!({ "replicas": 1 }),
                    "/spec/providerConfig/operator",
                )
            }
        } else {
            (
                "/spec/providerConfig/operator/replicas",
                json!(1),
                "/spec/providerConfig/operator/replicas",
            )
        };
        vec![
            json!({ "op": "test", "path": test_path, "value": test_value }),
            json!({ "op": "remove", "path": remove_path }),
        ]
    };

    Some(serde_json::from_value(Value::Array(ops)).expect("valid JSON patch operations"))
}

/// Patch only `spec.providerConfig.operator.replicas` on an existing Cilium
/// `ClusterCNI` via RFC 6902 JSON Patch without creating one if absent and
/// without overwriting any other `providerConfig` keys. No-op for non-Cilium
/// clusters and legacy clusters without a `ClusterCNI`.
pub async fn reconcile_existing_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster_name: &str,
    is_single_node: bool,
) -> Result<Option<ClusterCni>, CniError> {
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    let Some(remote) = get_cluster_cni_opt(&api, cluster_name).await? else {
        return Ok(None);
    };
    if remote.spec.r#type != CniDriver::Cilium.as_ref() {
        return Ok(None);
    }
    let Some(patch) = cilium_operator_replicas_patch(&remote, is_single_node) else {
        return Ok(Some(remote));
    };
    Ok(Some(
        api.patch(
            cluster_name,
            &PatchParams::default(),
            &Patch::Json::<()>(patch),
        )
        .await?,
    ))
}

/// Delete the cluster's `ClusterCNI` if present.
pub async fn delete_cluster_cni(
    client: &Client,
    namespace: &str,
    cluster: &magnum::Cluster,
) -> Result<(), CniError> {
    let stack_id = cluster.stack_id()?;
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    client.delete_resource(api, &stack_id).await?;
    Ok(())
}

/// Evaluate a `ClusterCNI` object into a status summary for Magnum.
pub fn evaluate_status(cni: &ClusterCni) -> ClusterCNIStatusSummary {
    let status = cni.status.as_ref();
    let observed_version = status.and_then(|s| s.observed_version.clone());
    let target_version = status.and_then(|s| s.target_version.clone());
    let observed_generation = status.and_then(|s| s.observed_generation);

    let generation_current = match cni.metadata.generation {
        Some(gen) => observed_generation == Some(gen),
        None => true,
    };

    // Match cluster-api-addon-provider-cni's hooks: setting
    // cni.vexxhost.com/next-kubernetes-version does not bump generation, so
    // wait until the controller records status.observedNextKubernetesVersion.
    let announced_next = cni
        .metadata
        .annotations
        .as_ref()
        .and_then(|a| a.get("cni.vexxhost.com/next-kubernetes-version"))
        .map(String::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty());
    let observed_next = status
        .and_then(|s| s.observed_next_kubernetes_version.as_deref())
        .map(str::trim);
    let next_version_current = match announced_next {
        Some(announced) => observed_next == Some(announced),
        None => true,
    };
    let status_current = generation_current && next_version_current;

    let conditions = status.and_then(|s| s.conditions.as_deref()).unwrap_or(&[]);
    let ready_cond = conditions.iter().find(|c| c.type_ == "Ready");
    let compat_cond = conditions.iter().find(|c| c.type_ == "UpgradeCompatible");

    // Gate UpgradeCompatible on status_current so a stale Incompatible
    // condition from a previous generation or unacknowledged annotation cannot
    // trip before the controller reconciles.
    let upgrade_compatible = if status_current {
        compat_cond.and_then(|c| match c.status.as_str() {
            "True" => Some(true),
            "False" => Some(false),
            _ => None,
        })
    } else {
        None
    };

    let versions_converged = observed_version.as_deref().is_some_and(|v| !v.is_empty())
        && observed_version == target_version;

    let ready =
        status_current && ready_cond.is_some_and(|c| c.status == "True") && versions_converged;

    let terminal_failure = generation_current
        && ready_cond.is_some_and(|c| {
            c.status == "False" && TerminalReadyReason::from_str(&c.reason).is_ok()
        });

    let cond_matches_current_gen = ready_cond.is_some_and(|c| {
        cni.metadata.generation.is_some() && c.observed_generation == cni.metadata.generation
    });

    let (reason, message) = if !status_current {
        // Surface Ready=False errors when the condition reflects the current
        // generation:
        // - generation_current == true (controller already evaluated this spec
        //   and returned early on a terminal or transient error before
        //   recording status.observedNextKubernetesVersion), OR
        // - cond.observedGeneration == gen or observedGeneration == 0 (transient
        //   CRD/chart/Helm apply error before status.observedGeneration advances).
        let show_ready_error =
            generation_current || cond_matches_current_gen || observed_generation.unwrap_or(0) == 0;
        if show_ready_error {
            if let Some(cond) = ready_cond.filter(|c| c.status != "True") {
                (
                    Some(cond.reason.clone()),
                    Some(format_condition("ClusterCNI", &cond.reason, &cond.message)),
                )
            } else {
                (
                    Some("Pending".to_owned()),
                    Some("ClusterCNI Pending: waiting for CNI controller to reconcile".to_owned()),
                )
            }
        } else {
            (
                Some("Pending".to_owned()),
                Some("ClusterCNI Pending: waiting for CNI controller to reconcile".to_owned()),
            )
        }
    } else if let Some(cond) = ready_cond {
        let msg = if cond.status != "True" {
            Some(format_condition("ClusterCNI", &cond.reason, &cond.message))
        } else if !versions_converged {
            Some(format!(
                "ClusterCNI Upgrading: running {}, target {}",
                observed_version.as_deref().unwrap_or("none"),
                target_version.as_deref().unwrap_or("unknown"),
            ))
        } else {
            compat_cond
                .filter(|c| c.status == "False")
                .map(|compat| format_condition("ClusterCNI", &compat.reason, &compat.message))
        };
        (Some(cond.reason.clone()), msg)
    } else {
        (
            Some("Pending".to_owned()),
            Some("ClusterCNI Pending: waiting for CNI status".to_owned()),
        )
    };

    ClusterCNIStatusSummary {
        ready,
        generation_current,
        terminal_failure,
        upgrade_compatible,
        reason,
        message,
        observed_version,
        target_version,
    }
}

fn format_condition(prefix: &str, reason: &str, message: &str) -> String {
    if message.is_empty() {
        format!("{prefix} {reason}")
    } else {
        format!("{prefix} {reason}: {message}")
    }
}

/// Fetch a `ClusterCNI` by name, returning `Ok(None)` for any HTTP 404 —
/// including both a missing object (`reason: "NotFound"`) and a missing CRD
/// (where `kube-apiserver` before Kubernetes 1.38 returns a plain-text
/// `404 page not found` body that `kube::Api::get_opt` does not classify as
/// `NotFound`).
pub async fn get_cluster_cni_opt(
    api: &Api<ClusterCni>,
    cluster_name: &str,
) -> Result<Option<ClusterCni>, kube::Error> {
    match api.get(cluster_name).await {
        Ok(cni) => Ok(Some(cni)),
        Err(kube::Error::Api(ref err)) if err.code == 404 => Ok(None),
        Err(err) => Err(err),
    }
}

/// Fetch and evaluate the `ClusterCNI` status for `cluster_name`, returning
/// `Ok(None)` when no `ClusterCNI` exists (or the CRD is not installed).
pub async fn get_cluster_cni_status(
    client: &Client,
    namespace: &str,
    cluster_name: &str,
) -> Result<Option<ClusterCNIStatusSummary>, CniError> {
    let api: Api<ClusterCni> = Api::namespaced(client.clone(), namespace);
    let Some(cni) = get_cluster_cni_opt(&api, cluster_name).await? else {
        return Ok(None);
    };
    Ok(Some(evaluate_status(&cni)))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::cluster_api::clustercnis::ClusterCniStatus;
    use k8s_openapi::apimachinery::pkg::apis::meta::v1::{Condition, Time};
    use pretty_assertions::assert_eq;
    use rstest::rstest;

    fn sample_cluster(driver: &str, labels: magnum::ClusterLabels) -> magnum::Cluster {
        magnum::Cluster {
            uuid: "cluster-uuid-123".to_owned(),
            stack_id: Some("kube-abcde".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: driver.to_owned(),
            },
            labels,
            ..Default::default()
        }
    }

    fn condition(type_: &str, status: &str, reason: &str, message: &str) -> Condition {
        Condition {
            type_: type_.to_owned(),
            status: status.to_owned(),
            reason: reason.to_owned(),
            message: message.to_owned(),
            last_transition_time: Time(k8s_openapi::jiff::Timestamp::now()),
            observed_generation: None,
        }
    }

    #[test]
    fn sync_cni_labels_new_template_pin() {
        let updated = sync_cni_labels(
            "cilium",
            &btreemap! {},
            &btreemap! { "cilium_tag".to_owned() => "1.19".to_owned() },
            &btreemap! { "kube_tag".to_owned() => "v1.33.12".to_owned() },
        );
        assert_eq!(
            updated,
            btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "cilium_tag".to_owned() => "1.19".to_owned(),
            }
        );
    }

    #[test]
    fn sync_cni_labels_drops_template_inherited_pin() {
        let updated = sync_cni_labels(
            "cilium",
            &btreemap! { "cilium_tag".to_owned() => "v1.15.3".to_owned() },
            &btreemap! {},
            &btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "cilium_tag".to_owned() => "v1.15.3".to_owned(),
            },
        );
        assert_eq!(
            updated,
            btreemap! { "kube_tag".to_owned() => "v1.33.12".to_owned() }
        );
    }

    #[test]
    fn sync_cni_labels_preserves_explicit_cluster_pin() {
        let updated = sync_cni_labels(
            "cilium",
            &btreemap! {},
            &btreemap! {},
            &btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "cilium_tag".to_owned() => "1.18.17".to_owned(),
            },
        );
        assert_eq!(
            updated,
            btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "cilium_tag".to_owned() => "1.18.17".to_owned(),
            }
        );
    }

    #[test]
    fn sync_cni_labels_drops_template_inherited_pin_ignoring_whitespace() {
        let updated = sync_cni_labels(
            "cilium",
            &btreemap! { "cilium_tag".to_owned() => " 1.18 ".to_owned() },
            &btreemap! {},
            &btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "cilium_tag".to_owned() => "1.18".to_owned(),
            },
        );
        assert_eq!(
            updated,
            btreemap! { "kube_tag".to_owned() => "v1.33.12".to_owned() }
        );
    }

    #[test]
    fn sync_cni_labels_blank_template_value_unpins() {
        let updated = sync_cni_labels(
            "calico",
            &btreemap! {},
            &btreemap! { "calico_tag".to_owned() => "  ".to_owned() },
            &btreemap! {
                "kube_tag".to_owned() => "v1.33.12".to_owned(),
                "calico_tag".to_owned() => "v3.31.7".to_owned(),
            },
        );
        assert_eq!(
            updated,
            btreemap! { "kube_tag".to_owned() => "v1.33.12".to_owned() }
        );
    }

    #[test]
    fn build_cilium_defaults() {
        let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());
        let cni = build_cluster_cni(&cluster, false).expect("valid cilium ClusterCNI");

        assert_eq!(cni.metadata.name.as_deref(), Some("kube-abcde"));
        assert_eq!(
            cni.metadata.labels,
            Some(btreemap! { "cluster-uuid".to_owned() => "cluster-uuid-123".to_owned() })
        );
        assert_eq!(cni.spec.r#type, "cilium");
        assert_eq!(cni.spec.version, None);
        assert_eq!(cni.spec.image_repository, None);
        assert_eq!(cni.spec.pod_cid_rs, None);
        assert_eq!(cni.spec.kube_proxy_replacement, None);
        assert_eq!(
            serde_json::to_value(&cni.spec.provider_config).unwrap(),
            json!({
                "cni": { "chainingMode": "portmap" },
                "k8s": { "serviceProxyName": "cilium" },
                "sessionAffinity": true,
            })
        );
    }

    #[test]
    fn build_cilium_with_version_hubble_and_single_node() {
        let cluster = sample_cluster(
            "cilium",
            magnum::ClusterLabels::builder()
                .cilium_tag(Some("1.18".to_owned()))
                .cilium_hubble_ui_enabled("true".to_owned())
                .build(),
        );

        let cni = build_cluster_cni(&cluster, true).expect("valid cilium ClusterCNI");

        assert_eq!(cni.spec.version.as_deref(), Some("1.18"));
        assert_eq!(
            serde_json::to_value(&cni.spec.provider_config).unwrap(),
            json!({
                "cni": { "chainingMode": "portmap" },
                "k8s": { "serviceProxyName": "cilium" },
                "sessionAffinity": true,
                "operator": { "replicas": 1 },
                "hubble": {
                    "relay": { "enabled": true },
                    "ui": { "enabled": true },
                },
            })
        );
    }

    #[test]
    fn build_cilium_multi_node_omits_operator_replicas() {
        let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());

        let cni = build_cluster_cni(&cluster, false).expect("valid cilium ClusterCNI");
        let cfg = cni.spec.provider_config.unwrap();
        assert!(!cfg.contains_key("operator"));
    }

    #[test]
    fn build_cilium_with_mirrored_registry_and_hubble_and_single_node() {
        let cluster = sample_cluster(
            "cilium",
            magnum::ClusterLabels::builder()
                .container_infra_prefix(Some("registry.example.com/mirror/".to_owned()))
                .cilium_hubble_ui_enabled("true".to_owned())
                .build(),
        );

        let cni = build_cluster_cni(&cluster, true).expect("valid mirrored cilium ClusterCNI");

        assert_eq!(cni.spec.image_repository, None);
        assert_eq!(
            serde_json::to_value(&cni.spec.provider_config).unwrap(),
            json!({
                "cni": { "chainingMode": "portmap" },
                "k8s": { "serviceProxyName": "cilium" },
                "sessionAffinity": true,
                "image": {
                    "repository": "registry.example.com/mirror/cilium-cilium",
                    "useDigest": false,
                },
                "operator": {
                    "replicas": 1,
                    "image": {
                        "repository": "registry.example.com/mirror/cilium-operator",
                        "useDigest": false,
                    },
                },
                "envoy": {
                    "image": {
                        "repository": "registry.example.com/mirror/cilium-cilium-envoy",
                        "useDigest": false,
                    },
                },
                "certgen": {
                    "image": {
                        "repository": "registry.example.com/mirror/cilium-certgen",
                        "useDigest": false,
                    },
                },
                "hubble": {
                    "relay": {
                        "enabled": true,
                        "image": {
                            "repository": "registry.example.com/mirror/cilium-hubble-relay",
                            "useDigest": false,
                        },
                    },
                    "ui": {
                        "enabled": true,
                        "backend": {
                            "image": {
                                "repository": "registry.example.com/mirror/cilium-hubble-ui-backend",
                                "useDigest": false,
                            },
                        },
                        "frontend": {
                            "image": {
                                "repository": "registry.example.com/mirror/cilium-hubble-ui",
                                "useDigest": false,
                            },
                        },
                    },
                },
                "clustermesh": {
                    "apiserver": {
                        "image": {
                            "repository": "registry.example.com/mirror/cilium-clustermesh-apiserver",
                            "useDigest": false,
                        },
                    },
                },
                "nodeinit": {
                    "image": {
                        "repository": "registry.example.com/mirror/cilium-startup-script",
                        "useDigest": false,
                    },
                },
                "preflight": {
                    "image": {
                        "repository": "registry.example.com/mirror/cilium-cilium",
                        "useDigest": false,
                    },
                },
            })
        );
    }

    #[test]
    fn build_calico_defaults() {
        let cluster = sample_cluster("calico", magnum::ClusterLabels::builder().build());
        let cni = build_cluster_cni(&cluster, false).expect("valid calico ClusterCNI");

        assert_eq!(cni.spec.r#type, "calico");
        assert_eq!(cni.spec.version, None);
        assert_eq!(cni.spec.image_repository, None);
        assert_eq!(cni.spec.pod_cid_rs, None);
        assert_eq!(cni.spec.provider_config, None);
    }

    #[test]
    fn build_calico_with_version_and_mirror() {
        let cluster = sample_cluster(
            "calico",
            magnum::ClusterLabels::builder()
                .calico_tag(Some("v3.31.7".to_owned()))
                .container_infra_prefix(Some("registry.example.com/mirror/".to_owned()))
                .build(),
        );
        let cni = build_cluster_cni(&cluster, false).expect("valid calico ClusterCNI");

        assert_eq!(cni.spec.r#type, "calico");
        assert_eq!(cni.spec.version.as_deref(), Some("v3.31.7"));
        assert_eq!(
            cni.spec.image_repository.as_deref(),
            Some("registry.example.com/mirror")
        );
        assert_eq!(cni.spec.provider_config, None);
    }

    #[test]
    fn build_treats_blank_version_and_registry_as_unset() {
        let cluster = sample_cluster(
            "calico",
            magnum::ClusterLabels::builder()
                .calico_tag(Some("   ".to_owned()))
                .container_infra_prefix(Some("  ".to_owned()))
                .build(),
        );
        let cni = build_cluster_cni(&cluster, false).expect("blank values normalize to None");
        assert_eq!(cni.spec.version, None);
        assert_eq!(cni.spec.image_repository, None);
    }

    #[test]
    fn build_rejects_unsupported_driver() {
        let cluster = sample_cluster("flannel", magnum::ClusterLabels::builder().build());
        let err = build_cluster_cni(&cluster, false).unwrap_err();
        assert!(matches!(err, CniError::UnsupportedDriver(d) if d == "flannel"));
    }

    #[rstest]
    #[case("latest")]
    #[case("1")]
    #[case("1.2.3.4")]
    #[case("v1.18.0-rc1")]
    #[case("vv1.18")]
    #[case("1..18")]
    fn build_rejects_invalid_version(#[case] bad_version: &str) {
        let cluster = sample_cluster(
            "cilium",
            magnum::ClusterLabels::builder()
                .cilium_tag(Some(bad_version.to_owned()))
                .build(),
        );
        let err = build_cluster_cni(&cluster, false).unwrap_err();
        assert!(matches!(err, CniError::InvalidVersion(v) if v == bad_version));
    }

    #[rstest]
    #[case("cilium", None, None)]
    #[case("cilium", Some(""), None)]
    #[case("cilium", Some("   "), None)]
    #[case("cilium", Some("1.19"), Some("1.19"))]
    #[case("cilium", Some("v1.19.11"), Some("v1.19.11"))]
    #[case("calico", Some(" 3.31 "), Some("3.31"))]
    #[case("calico", Some("v3.31.7"), Some("v3.31.7"))]
    fn validate_cni_version_accepts_valid_inputs(
        #[case] driver: &str,
        #[case] raw: Option<&str>,
        #[case] expected: Option<&str>,
    ) {
        let got = validate_cni_version(driver, raw).expect("valid CNI version");
        assert_eq!(got.as_deref(), expected);
    }

    #[test]
    fn validate_cni_version_rejects_unsupported_driver_and_bad_version() {
        let err = validate_cni_version("flannel", Some("1.0")).unwrap_err();
        assert!(matches!(err, CniError::UnsupportedDriver(d) if d == "flannel"));

        let err = validate_cni_version("cilium", Some("v1.19.0-rc1")).unwrap_err();
        assert!(matches!(err, CniError::InvalidVersion(v) if v == "v1.19.0-rc1"));
    }

    #[test]
    fn evaluate_status_pending_when_no_status() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.upgrade_compatible, None);
        assert_eq!(
            summary.message.as_deref(),
            Some("ClusterCNI Pending: waiting for CNI controller to reconcile")
        );
    }

    #[test]
    fn evaluate_status_surfaces_initial_reconcile_error_when_observed_generation_zero() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: None,
                conditions: Some(vec![condition(
                    "Ready",
                    "False",
                    "Installing",
                    "installing the CRDs for calico v3.32.4: chart repo unreachable",
                )]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(
            summary.message.as_deref(),
            Some(
                "ClusterCNI Installing: installing the CRDs for calico v3.32.4: chart repo unreachable"
            )
        );
    }

    #[test]
    fn evaluate_status_ignores_stale_generation_and_stale_incompatibility() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(2),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.17.18".to_owned()),
                target_version: Some("1.17.18".to_owned()),
                conditions: Some(vec![
                    condition("Ready", "True", "Ready", "cilium 1.17.18 is running"),
                    condition(
                        "UpgradeCompatible",
                        "False",
                        "Incompatible",
                        "cilium 1.17.18 does not support Kubernetes 1.34.0",
                    ),
                ]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.upgrade_compatible, None);
        assert_eq!(summary.reason.as_deref(), Some("Pending"));
    }

    #[test]
    fn evaluate_status_surfaces_upgrade_reconcile_error_when_condition_matches_generation() {
        let mut cond = condition(
            "Ready",
            "False",
            "Upgrading",
            "applying the CRDs for cilium 1.19.11: chart fetch timeout",
        );
        cond.observed_generation = Some(2);
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(2),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.18.17".to_owned()),
                target_version: Some("1.19.11".to_owned()),
                conditions: Some(vec![cond]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.reason.as_deref(), Some("Upgrading"));
        assert_eq!(
            summary.message.as_deref(),
            Some("ClusterCNI Upgrading: applying the CRDs for cilium 1.19.11: chart fetch timeout")
        );
    }

    #[test]
    fn evaluate_status_ignores_stale_terminal_failure() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(2),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                conditions: Some(vec![condition(
                    "Ready",
                    "False",
                    "DowngradeRejected",
                    "1.15.3 is older than 1.17.18",
                )]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
    }

    #[test]
    fn evaluate_status_requires_non_empty_observed_version() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: None,
                target_version: None,
                conditions: Some(vec![condition("Ready", "True", "Ready", "")]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
    }

    #[test]
    fn evaluate_status_surfaces_terminal_error_with_unacked_next_kubernetes_version() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                annotations: Some(btreemap! {
                    "cni.vexxhost.com/next-kubernetes-version".to_owned() => "v1.34.8".to_owned(),
                }),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_next_kubernetes_version: None,
                conditions: Some(vec![condition(
                    "Ready",
                    "False",
                    "NoUpgradePath",
                    "no path from 1.15.3 to 1.19.11",
                )]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(summary.terminal_failure);
        assert_eq!(summary.reason.as_deref(), Some("NoUpgradePath"));
        assert_eq!(
            summary.message.as_deref(),
            Some("ClusterCNI NoUpgradePath: no path from 1.15.3 to 1.19.11")
        );
    }

    #[rstest]
    #[case("Installing")]
    #[case("Adopting")]
    #[case("Upgrading")]
    #[case("WaitingForControlPlane")]
    fn evaluate_status_in_progress_reasons_are_non_terminal(#[case] reason: &str) {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.16.19".to_owned()),
                target_version: Some("1.18.17".to_owned()),
                conditions: Some(vec![condition("Ready", "False", reason, "working")]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(
            summary.message.as_deref(),
            Some(format!("ClusterCNI {reason}: working").as_str())
        );
    }

    #[rstest]
    #[case("NoUpgradePath")]
    #[case("NoCompatibleVersion")]
    #[case("DowngradeRejected")]
    #[case("UnknownVersion")]
    #[case("ConflictingClusterResourceSet")]
    fn evaluate_status_terminal_reasons(#[case] reason: &str) {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                conditions: Some(vec![condition("Ready", "False", reason, "blocked")]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(summary.terminal_failure);
        assert_eq!(
            summary.message.as_deref(),
            Some(format!("ClusterCNI {reason}: blocked").as_str())
        );
    }

    #[test]
    fn evaluate_status_ready_and_compatible() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(3),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(3),
                observed_version: Some("1.19.11".to_owned()),
                target_version: Some("1.19.11".to_owned()),
                conditions: Some(vec![
                    condition("Ready", "True", "Ready", "cilium 1.19.11 is running"),
                    condition(
                        "UpgradeCompatible",
                        "True",
                        "Compatible",
                        "cilium 1.19.11 supports the cluster's Kubernetes versions",
                    ),
                ]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.upgrade_compatible, Some(true));
        assert_eq!(summary.message, None);
    }

    #[test]
    fn evaluate_status_ready_but_incompatible_surfaces_message() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.15.3".to_owned()),
                target_version: Some("1.15.3".to_owned()),
                conditions: Some(vec![
                    condition("Ready", "True", "Ready", "cilium 1.15.3 is running"),
                    condition(
                        "UpgradeCompatible",
                        "False",
                        "Incompatible",
                        "cilium 1.15.3 does not support Kubernetes 1.33.0",
                    ),
                ]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.upgrade_compatible, Some(false));
        assert_eq!(
            summary.message.as_deref(),
            Some("ClusterCNI Incompatible: cilium 1.15.3 does not support Kubernetes 1.33.0")
        );
    }

    #[test]
    fn evaluate_status_waits_for_announced_next_kubernetes_version() {
        let cni = ClusterCni {
            metadata: ObjectMeta {
                generation: Some(1),
                annotations: Some(btreemap! {
                    "cni.vexxhost.com/next-kubernetes-version".to_owned() => "v1.34.8".to_owned(),
                }),
                ..Default::default()
            },
            status: Some(ClusterCniStatus {
                observed_generation: Some(1),
                observed_version: Some("1.18.17".to_owned()),
                target_version: Some("1.18.17".to_owned()),
                observed_next_kubernetes_version: None,
                conditions: Some(vec![
                    condition("Ready", "True", "Ready", "cilium 1.18.17 is running"),
                    condition("UpgradeCompatible", "True", "Compatible", ""),
                ]),
                ..Default::default()
            }),
            ..Default::default()
        };
        let summary = evaluate_status(&cni);
        assert!(!summary.ready);
        assert!(!summary.terminal_failure);
        assert_eq!(summary.upgrade_compatible, None);
        assert_eq!(summary.reason.as_deref(), Some("Pending"));
    }

    mod api {
        use super::*;
        use http::{Method, Request, Response, StatusCode};
        use kube::client::Body;
        use pretty_assertions::assert_eq;
        use tower_test::mock::SendResponse;

        const PATH: &str = "/apis/cni.vexxhost.com/v1alpha1/namespaces/magnum-system/clustercnis";

        fn respond_json(send: SendResponse<Response<Body>>, status: StatusCode, body: &Value) {
            send.send_response(
                Response::builder()
                    .status(status)
                    .body(Body::from(serde_json::to_vec(body).unwrap()))
                    .unwrap(),
            );
        }

        fn status_err(code: u16, reason: &str) -> Value {
            json!({
                "kind": "Status",
                "apiVersion": "v1",
                "status": "Failure",
                "reason": reason,
                "code": code,
            })
        }

        #[tokio::test]
        async fn apply_uses_server_side_apply_with_field_manager() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster(
                "calico",
                magnum::ClusterLabels::builder()
                    .calico_tag(Some("3.31".to_owned()))
                    .build(),
            );

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::PATCH);
                assert_eq!(req.uri().path(), format!("{PATH}/kube-abcde"));
                let query = req.uri().query().unwrap_or("");
                assert!(query.contains("fieldManager=magnum-cluster-api"), "{query}");
                assert!(query.contains("force=true"), "{query}");
                let body = req.into_body().collect_bytes().await.unwrap();
                let applied: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(applied["apiVersion"], "cni.vexxhost.com/v1alpha1");
                assert_eq!(applied["kind"], "ClusterCNI");
                assert_eq!(applied["metadata"]["name"], "kube-abcde");
                assert_eq!(applied["spec"]["type"], "calico");
                assert_eq!(applied["spec"]["version"], "3.31");
                assert!(applied["spec"].get("chartRepository").is_none());
                respond_json(send, StatusCode::OK, &applied);
            });

            let applied = apply_cluster_cni(&client, "magnum-system", &cluster, false)
                .await
                .expect("SSA apply failed");
            assert_eq!(applied.spec.r#type, "calico");
            assert_eq!(applied.spec.version.as_deref(), Some("3.31"));
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn get_status_returns_none_on_404() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                assert_eq!(req.uri().path(), format!("{PATH}/kube-legacy"));
                respond_json(send, StatusCode::NOT_FOUND, &status_err(404, "NotFound"));
            });

            let status = get_cluster_cni_status(&client, "magnum-system", "kube-legacy")
                .await
                .expect("get_status failed");
            assert_eq!(status, None);
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn preflight_rejects_immutable_type_change_without_writing() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());
            let existing = ClusterCni {
                metadata: ObjectMeta {
                    name: Some("kube-abcde".to_owned()),
                    namespace: Some("magnum-system".to_owned()),
                    ..Default::default()
                },
                spec: ClusterCniSpec {
                    r#type: "calico".to_owned(),
                    ..Default::default()
                },
                status: None,
            };
            let existing_json = serde_json::to_value(&existing).unwrap();

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &existing_json);
            });

            let err = preflight_cluster_cni(&client, "magnum-system", &cluster, false)
                .await
                .unwrap_err();
            assert!(matches!(
                err,
                CniError::ImmutableTypeChange { existing, requested }
                    if existing == "calico" && requested == "cilium"
            ));
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn preflight_fails_on_plain_text_404_missing_crd() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                send.send_response(
                    Response::builder()
                        .status(StatusCode::NOT_FOUND)
                        .header("content-type", "text/plain; charset=utf-8")
                        .body(Body::from("404 page not found\n".as_bytes().to_vec()))
                        .unwrap(),
                );
            });

            let err = preflight_cluster_cni(&client, "magnum-system", &cluster, false)
                .await
                .unwrap_err();
            assert!(matches!(err, CniError::CrdNotInstalled));
            handle.await.unwrap();
        }

        #[rstest]
        #[case::missing_object(
            json!({
                "message": "clustercnis.cni.vexxhost.com \"kube-abcde\" not found",
                "details": {
                    "name": "kube-abcde",
                    "group": "cni.vexxhost.com",
                    "kind": "clustercnis",
                },
            }),
            true
        )]
        // The answer of Kubernetes 1.38 and newer for an unknown path.
        #[case::missing_crd(json!({"message": "404 page not found"}), false)]
        #[tokio::test]
        async fn preflight_on_json_404(#[case] fields: Value, #[case] passes: bool) {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());
            let mut status = status_err(404, "NotFound");
            status
                .as_object_mut()
                .unwrap()
                .extend(fields.as_object().unwrap().clone());

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::NOT_FOUND, &status);
            });

            let result = preflight_cluster_cni(&client, "magnum-system", &cluster, false).await;
            if passes {
                result.expect("a missing object should pass");
            } else {
                assert!(matches!(result, Err(CniError::CrdNotInstalled)));
            }
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn reconcile_existing_skips_calico_without_patching() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let calico = build_cluster_cni(
                &sample_cluster("calico", magnum::ClusterLabels::builder().build()),
                false,
            )
            .unwrap();
            let calico_json = serde_json::to_value(&calico).unwrap();

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &calico_json);
            });

            let updated =
                reconcile_existing_cluster_cni(&client, "magnum-system", "kube-abcde", true)
                    .await
                    .expect("calico should short-circuit without patching");
            assert_eq!(updated, None);
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn reconcile_existing_skips_missing_legacy_clustercni() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::NOT_FOUND, &status_err(404, "NotFound"));
            });

            let updated =
                reconcile_existing_cluster_cni(&client, "magnum-system", "kube-abcde", true)
                    .await
                    .expect("legacy cluster without ClusterCNI should return Ok(None)");
            assert_eq!(updated, None);
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn reconcile_existing_updates_cilium_single_node_replicas_preserving_operator_keys() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());
            let mut existing = build_cluster_cni(&cluster, false).unwrap();
            existing.metadata.namespace = Some("magnum-system".to_owned());
            existing.metadata.resource_version = Some("9".to_owned());
            existing.spec.provider_config.as_mut().unwrap().insert(
                "customOperatorOverride".to_owned(),
                json!({ "enabled": true }),
            );
            let existing_json = serde_json::to_value(&existing).unwrap();
            let mut patched_resp = existing.clone();
            patched_resp
                .spec
                .provider_config
                .as_mut()
                .unwrap()
                .insert("operator".to_owned(), json!({ "replicas": 1 }));
            let patched_resp_json = serde_json::to_value(&patched_resp).unwrap();

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &existing_json);

                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::PATCH);
                let body = req.into_body().collect_bytes().await.unwrap();
                let ops: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(
                    ops,
                    json!([{
                        "op": "add",
                        "path": "/spec/providerConfig/operator",
                        "value": { "replicas": 1 },
                    }])
                );
                respond_json(send, StatusCode::OK, &patched_resp_json);
            });

            let updated =
                reconcile_existing_cluster_cni(&client, "magnum-system", "kube-abcde", true)
                    .await
                    .expect("reconcile_existing failed")
                    .expect("expected updated ClusterCni");
            let cfg = updated.spec.provider_config.as_ref().unwrap();
            assert_eq!(cfg.get("operator"), Some(&json!({ "replicas": 1 })));
            assert_eq!(
                cfg.get("customOperatorOverride"),
                Some(&json!({ "enabled": true }))
            );
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn reconcile_existing_scale_up_clears_single_node_replicas_and_preserves_image() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster(
                "cilium",
                magnum::ClusterLabels::builder()
                    .container_infra_prefix(Some("registry.example.com/mirror".to_owned()))
                    .build(),
            );
            let mut existing = build_cluster_cni(&cluster, true).unwrap();
            existing.metadata.namespace = Some("magnum-system".to_owned());
            existing.metadata.resource_version = Some("10".to_owned());
            let existing_json = serde_json::to_value(&existing).unwrap();
            let patched_resp_json =
                serde_json::to_value(build_cluster_cni(&cluster, false).unwrap()).unwrap();

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &existing_json);

                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::PATCH);
                let body = req.into_body().collect_bytes().await.unwrap();
                let ops: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(
                    ops,
                    json!([
                        { "op": "test", "path": "/spec/providerConfig/operator/replicas", "value": 1 },
                        { "op": "remove", "path": "/spec/providerConfig/operator/replicas" },
                    ])
                );
                respond_json(send, StatusCode::OK, &patched_resp_json);
            });

            let updated =
                reconcile_existing_cluster_cni(&client, "magnum-system", "kube-abcde", false)
                    .await
                    .expect("scale-up reconcile failed")
                    .expect("expected updated ClusterCni");
            let op = updated
                .spec
                .provider_config
                .as_ref()
                .unwrap()
                .get("operator")
                .unwrap();
            assert!(op.get("replicas").is_none());
            assert!(op.get("image").is_some());
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn reconcile_existing_scale_up_preserves_custom_operator_replicas() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());
            let mut existing = build_cluster_cni(&cluster, false).unwrap();
            existing.metadata.namespace = Some("magnum-system".to_owned());
            existing.metadata.resource_version = Some("11".to_owned());
            existing
                .spec
                .provider_config
                .as_mut()
                .unwrap()
                .insert("operator".to_owned(), json!({ "replicas": 3 }));
            let existing_json = serde_json::to_value(&existing).unwrap();

            let handle = tokio::spawn(async move {
                // Single GET, no PATCH because replicas: 3 must not be removed.
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &existing_json);
            });

            let result =
                reconcile_existing_cluster_cni(&client, "magnum-system", "kube-abcde", false)
                    .await
                    .expect("scale-up reconcile failed")
                    .expect("expected ClusterCni");
            assert_eq!(
                result
                    .spec
                    .provider_config
                    .as_ref()
                    .unwrap()
                    .get("operator"),
                Some(&json!({ "replicas": 3 }))
            );
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn apply_fails_with_crd_not_installed_on_plain_text_404() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster("cilium", magnum::ClusterLabels::builder().build());

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::PATCH);
                send.send_response(
                    Response::builder()
                        .status(StatusCode::NOT_FOUND)
                        .header("content-type", "text/plain; charset=utf-8")
                        .body(Body::from("404 page not found\n".as_bytes().to_vec()))
                        .unwrap(),
                );
            });

            let err = apply_cluster_cni(&client, "magnum-system", &cluster, false)
                .await
                .unwrap_err();
            assert!(matches!(err, CniError::CrdNotInstalled));
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn snapshot_and_restore_existing_spec_via_ssa() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");
            let cluster = sample_cluster(
                "calico",
                magnum::ClusterLabels::builder()
                    .calico_tag(Some("3.30".to_owned()))
                    .build(),
            );
            let mut orig = build_cluster_cni(&cluster, false).unwrap();
            orig.metadata.namespace = Some("magnum-system".to_owned());
            orig.spec.chart_repository = Some("oci://mirror.example.com/charts".to_owned());
            let orig_json = serde_json::to_value(&orig).unwrap();

            let handle = tokio::spawn(async move {
                // snapshot GET
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                respond_json(send, StatusCode::OK, &orig_json);

                // restore SSA PATCH (omits operator-owned chartRepository)
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::PATCH);
                let body = req.into_body().collect_bytes().await.unwrap();
                let applied: Value = serde_json::from_slice(&body).unwrap();
                assert_eq!(applied["metadata"]["labels"]["cluster-uuid"], "cluster-uuid-123");
                assert_eq!(applied["spec"]["type"], "calico");
                assert_eq!(applied["spec"]["version"], "3.30");
                assert!(applied["spec"].get("chartRepository").is_none());
                respond_json(send, StatusCode::OK, &orig_json);
            });

            let snap = snapshot_cluster_cni(&client, "magnum-system", "kube-abcde")
                .await
                .expect("snapshot failed")
                .expect("expected snapshot");
            restore_cluster_cni(&client, "magnum-system", "kube-abcde", Some(&snap))
                .await
                .expect("restore failed");
            handle.await.unwrap();
        }

        #[test]
        fn cilium_operator_replicas_patch_tests_exact_removed_subtree() {
            // Case 1: operator is the only key in providerConfig -> test whole providerConfig
            let only_op = ClusterCni {
                spec: ClusterCniSpec {
                    r#type: "cilium".to_owned(),
                    provider_config: Some(btreemap! {
                        "operator".to_owned() => json!({ "replicas": 1 }),
                    }),
                    ..Default::default()
                },
                ..Default::default()
            };
            let patch = cilium_operator_replicas_patch(&only_op, false).unwrap();
            assert_eq!(
                serde_json::to_value(&patch).unwrap(),
                json!([
                    {
                        "op": "test",
                        "path": "/spec/providerConfig",
                        "value": { "operator": { "replicas": 1 } },
                    },
                    { "op": "remove", "path": "/spec/providerConfig" },
                ])
            );

            // Case 2: operator has only replicas: 1 alongside other providerConfig keys
            let op_with_siblings = ClusterCni {
                spec: ClusterCniSpec {
                    r#type: "cilium".to_owned(),
                    provider_config: Some(btreemap! {
                        "sessionAffinity".to_owned() => json!(true),
                        "operator".to_owned() => json!({ "replicas": 1 }),
                    }),
                    ..Default::default()
                },
                ..Default::default()
            };
            let patch = cilium_operator_replicas_patch(&op_with_siblings, false).unwrap();
            assert_eq!(
                serde_json::to_value(&patch).unwrap(),
                json!([
                    {
                        "op": "test",
                        "path": "/spec/providerConfig/operator",
                        "value": { "replicas": 1 },
                    },
                    { "op": "remove", "path": "/spec/providerConfig/operator" },
                ])
            );
        }

        #[tokio::test]
        async fn restore_deletes_newly_created_cni_when_snapshot_none() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::DELETE);
                assert_eq!(req.uri().path(), format!("{PATH}/kube-abcde"));
                respond_json(
                    send,
                    StatusCode::OK,
                    &json!({ "kind": "Status", "apiVersion": "v1", "status": "Success" }),
                );
            });

            restore_cluster_cni(&client, "magnum-system", "kube-abcde", None)
                .await
                .expect("restore with None snapshot should delete");
            handle.await.unwrap();
        }

        #[tokio::test]
        async fn get_status_returns_none_on_plain_text_404_missing_crd() {
            let (service, mut server) = tower_test::mock::pair::<Request<Body>, Response<Body>>();
            let client = Client::new(service, "magnum-system");

            let handle = tokio::spawn(async move {
                let (req, send) = server.next_request().await.unwrap();
                assert_eq!(req.method(), Method::GET);
                assert_eq!(req.uri().path(), format!("{PATH}/kube-legacy"));
                send.send_response(
                    Response::builder()
                        .status(StatusCode::NOT_FOUND)
                        .header("content-type", "text/plain; charset=utf-8")
                        .body(Body::from("404 page not found\n".as_bytes().to_vec()))
                        .unwrap(),
                );
            });

            let status = get_cluster_cni_status(&client, "magnum-system", "kube-legacy")
                .await
                .expect("plain-text 404 when CRD is absent should return Ok(None)");
            assert_eq!(status, None);
            handle.await.unwrap();
        }
    }
}

/// Tests against a real kube-apiserver and etcd (envtest) loaded with the
/// upstream `ClusterCNI` CRD from `cluster-api-addon-provider-cni`.
///
/// Run with `cargo test --features envtest envtest`.
#[cfg(all(test, feature = "envtest"))]
mod envtest_tests {
    use super::*;
    use crate::cluster_api::clustercnis::{ClusterCniChartCredentials, ClusterCniChartTlsConfig};
    use k8s_openapi::{
        api::core::v1::Namespace,
        apimachinery::pkg::apis::meta::v1::{Condition, OwnerReference, Time},
    };
    use kube::{
        api::{Patch, PatchParams, PostParams},
        config::{KubeConfigOptions, Kubeconfig},
        Config,
    };
    use pretty_assertions::assert_eq;
    use rstest::rstest;
    use serde::Deserialize;

    const NAMESPACE: &str = "magnum-system";
    const CNI_CRD: &str =
        include_str!("../tests/fixtures/cluster-api-addon-provider-cni-v0.1.1-crd.yaml");

    fn cni_crds() -> Vec<Value> {
        serde_yaml::Deserializer::from_str(CNI_CRD)
            .map(|doc| Value::deserialize(doc).expect("valid ClusterCNI CRD fixture"))
            .collect()
    }

    async fn start_envtest() -> (envtest::Server, Client) {
        let environment = envtest::Environment::default()
            .with_crds(cni_crds())
            .unwrap();
        let server = environment.create().await.expect("envtest failed to start");
        let kubeconfig = Kubeconfig::from_yaml(server.as_ref()).unwrap();
        let config = Config::from_custom_kubeconfig(kubeconfig, &KubeConfigOptions::default())
            .await
            .unwrap();
        let client = Client::try_from(config).unwrap();

        let ns: Namespace =
            serde_json::from_value(json!({ "metadata": { "name": NAMESPACE } })).unwrap();
        Api::<Namespace>::all(client.clone())
            .create(&PostParams::default(), &ns)
            .await
            .unwrap();

        (server, client)
    }

    #[tokio::test]
    async fn envtest_clustercni_lifecycle_and_crd_validation() {
        let (server, client) = start_envtest().await;
        let api: Api<ClusterCni> = Api::namespaced(client.clone(), NAMESPACE);

        // 1. Fresh Cilium cluster with mirror, Hubble UI, and single-node operator sizing.
        let mut cilium_cluster = magnum::Cluster {
            uuid: "cilium-uuid".to_owned(),
            stack_id: Some("kube-cil01".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .cilium_tag(Some("1.18".to_owned()))
                .cilium_hubble_ui_enabled("true".to_owned())
                .container_infra_prefix(Some("registry.example.com/mirror".to_owned()))
                .build(),
            ..Default::default()
        };

        preflight_cluster_cni(&client, NAMESPACE, &cilium_cluster, true)
            .await
            .expect("preflight should pass before the ClusterCNI exists");
        let created = apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, true)
            .await
            .expect("ClusterCNI CRD should accept Cilium manifest");
        assert_eq!(created.spec.r#type, "cilium");
        assert_eq!(created.spec.version.as_deref(), Some("1.18"));
        let gen1 = created.metadata.generation.unwrap();

        // 2. Simulate controller fields added after creation:
        //    ownerReference, next-kubernetes-version annotation, watch-filter label.
        let patched = api
            .patch(
                "kube-cil01",
                &PatchParams::default(),
                &Patch::Merge(json!({
                    "metadata": {
                        "labels": { "cluster.x-k8s.io/watch-filter": "magnum" },
                        "annotations": {
                            "cni.vexxhost.com/next-kubernetes-version": "v1.34.0",
                        },
                        "ownerReferences": [OwnerReference {
                            api_version: "cluster.x-k8s.io/v1beta2".to_owned(),
                            kind: "Cluster".to_owned(),
                            name: "kube-cil01".to_owned(),
                            uid: "cluster-uid-1".to_owned(),
                            ..Default::default()
                        }],
                    },
                })),
            )
            .await
            .unwrap();
        let gen_after_controller = patched.metadata.generation.unwrap();

        // 3. Re-applying identical desired state must be a no-op (no generation bump).
        let unchanged = apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, true)
            .await
            .expect("no-op apply should succeed");
        assert_eq!(unchanged.metadata.generation, Some(gen_after_controller));

        // 4. Upgrading: unpin version (auto-manage) and grow cluster past 1 node.
        cilium_cluster.labels.cilium_tag = None;
        let upgraded = apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, false)
            .await
            .expect("upgrade apply should succeed");
        assert_eq!(upgraded.spec.version, None);
        assert_eq!(
            upgraded
                .metadata
                .annotations
                .as_ref()
                .and_then(|a| a.get("cni.vexxhost.com/next-kubernetes-version"))
                .map(String::as_str),
            Some("v1.34.0")
        );
        assert_eq!(
            upgraded.metadata.owner_references.as_ref().map(Vec::len),
            Some(1)
        );
        let gen_upgraded = upgraded.metadata.generation.unwrap();
        assert!(gen_upgraded > gen1);

        // 4b. Pre-existing ClusterCNI with operator-configured immutable chartRepository,
        //     chartCredentials, and chartTLSConfig survives an upgrade without failing
        //     the CRD's CEL immutability check.
        let mut mirrored_cni = ClusterCni {
            metadata: ObjectMeta {
                name: Some("kube-mir01".to_owned()),
                ..Default::default()
            },
            spec: ClusterCniSpec {
                r#type: "calico".to_owned(),
                version: Some("3.30".to_owned()),
                chart_repository: Some("oci://mirror.example.com/charts".to_owned()),
                chart_credentials: Some(ClusterCniChartCredentials {
                    secret_name: "mirror-auth".to_owned(),
                    key: ".dockerconfigjson".to_owned(),
                }),
                chart_tls_config: Some(ClusterCniChartTlsConfig {
                    ca_secret_name: Some("mirror-ca".to_owned()),
                    insecure_skip_tls_verify: None,
                }),
                ..Default::default()
            },
            status: None,
        };
        mirrored_cni = api
            .create(&PostParams::default(), &mirrored_cni)
            .await
            .unwrap();
        assert_eq!(
            mirrored_cni.spec.chart_repository.as_deref(),
            Some("oci://mirror.example.com/charts")
        );
        let mirrored_cluster = magnum::Cluster {
            uuid: "mirrored-uuid".to_owned(),
            stack_id: Some("kube-mir01".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "calico".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .calico_tag(Some("3.31".to_owned()))
                .build(),
            ..Default::default()
        };
        let upgraded_mirrored = apply_cluster_cni(&client, NAMESPACE, &mirrored_cluster, false)
            .await
            .expect("upgrade apply must preserve immutable chartRepository");
        assert_eq!(upgraded_mirrored.spec.version.as_deref(), Some("3.31"));
        assert_eq!(
            upgraded_mirrored.spec.chart_repository.as_deref(),
            Some("oci://mirror.example.com/charts")
        );
        assert_eq!(
            upgraded_mirrored.spec.chart_credentials,
            mirrored_cni.spec.chart_credentials
        );
        assert_eq!(
            upgraded_mirrored.spec.chart_tls_config,
            mirrored_cni.spec.chart_tls_config
        );

        // 4c. Snapshot + SSA upgrade + SSA rollback restores version while
        //     preserving operator-owned chartRepository, AND RFC 6902 scale-down /
        //     scale-up patches only operator.replicas on Cilium.
        let snap = snapshot_cluster_cni(&client, NAMESPACE, "kube-mir01")
            .await
            .unwrap()
            .unwrap();
        let mut bumped_mirrored = mirrored_cluster.clone();
        bumped_mirrored.labels.calico_tag = Some("3.32".to_owned());
        let bumped = apply_cluster_cni(&client, NAMESPACE, &bumped_mirrored, false)
            .await
            .unwrap();
        assert_eq!(bumped.spec.version.as_deref(), Some("3.32"));
        restore_cluster_cni(&client, NAMESPACE, "kube-mir01", Some(&snap))
            .await
            .unwrap();
        let rolled_back = api.get("kube-mir01").await.unwrap();
        assert_eq!(rolled_back.spec.version.as_deref(), Some("3.31"));
        assert_eq!(
            rolled_back.spec.chart_repository.as_deref(),
            Some("oci://mirror.example.com/charts")
        );

        let scaled_down =
            reconcile_existing_cluster_cni(&client, NAMESPACE, "kube-cil01", true)
                .await
                .unwrap()
                .unwrap();
        assert_eq!(
            scaled_down
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("operator"))
                .and_then(|v| v.get("replicas")),
            Some(&json!(1))
        );
        // 4d-pre: Rollback on a 1-node Cilium cluster scaled down via JSON Patch
        //         must preserve operator.replicas: 1 after a failed single-node SSA
        //         upgrade (which temporarily took ownership under FIELD_MANAGER).
        let single_node_snap = snapshot_cluster_cni(&client, NAMESPACE, "kube-cil01")
            .await
            .unwrap()
            .unwrap();
        apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, true)
            .await
            .unwrap();
        restore_cluster_cni(&client, NAMESPACE, "kube-cil01", Some(&single_node_snap))
            .await
            .unwrap();
        let rolled_back_single = api.get("kube-cil01").await.unwrap();
        assert_eq!(
            rolled_back_single
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("operator"))
                .and_then(|v| v.get("replicas")),
            Some(&json!(1))
        );

        // 4d. Multi-node apply_cluster_cni clears stale JSON-patched operator.replicas: 1
        //     even when a prior best-effort scale-up patch was skipped/failed.
        let recovered = apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, false)
            .await
            .unwrap();
        assert!(recovered
            .spec
            .provider_config
            .as_ref()
            .and_then(|m| m.get("operator"))
            .and_then(|v| v.get("replicas"))
            .is_none());

        // 4e-op: Operator-created Calico ClusterCNI (no FIELD_MANAGER Apply entry
        //        yet) with custom providerConfig and imageRepository survives
        //        snapshot -> forced conflicting apply -> restore -> subsequent
        //        apply without losing operator providerConfig or imageRepository.
        let op_calico = ClusterCni {
            metadata: ObjectMeta {
                name: Some("kube-op01".to_owned()),
                ..Default::default()
            },
            spec: ClusterCniSpec {
                r#type: "calico".to_owned(),
                version: Some("3.30".to_owned()),
                image_repository: Some("mirror-a.example.com".to_owned()),
                provider_config: Some(btreemap! {
                    "installation".to_owned() => json!({ "calicoNetwork": { "mtu": 1450 } }),
                }),
                ..Default::default()
            },
            status: None,
        };
        api.create(&PostParams::default(), &op_calico)
            .await
            .unwrap();
        let op_snap = snapshot_cluster_cni(&client, NAMESPACE, "kube-op01")
            .await
            .unwrap()
            .unwrap();
        let op_cluster_mirror_b = magnum::Cluster {
            uuid: "op-calico-uuid".to_owned(),
            stack_id: Some("kube-op01".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "calico".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .calico_tag(Some("3.31".to_owned()))
                .container_infra_prefix(Some("mirror-b.example.com".to_owned()))
                .build(),
            ..Default::default()
        };
        apply_cluster_cni(&client, NAMESPACE, &op_cluster_mirror_b, false)
            .await
            .unwrap();
        restore_cluster_cni(&client, NAMESPACE, "kube-op01", Some(&op_snap))
            .await
            .unwrap();
        let op_rolled_back = api.get("kube-op01").await.unwrap();
        assert_eq!(op_rolled_back.spec.version.as_deref(), Some("3.30"));
        assert_eq!(
            op_rolled_back.spec.image_repository.as_deref(),
            Some("mirror-a.example.com")
        );
        assert_eq!(
            op_rolled_back
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("installation")),
            Some(&json!({ "calicoNetwork": { "mtu": 1450 } }))
        );
        let op_cluster_no_mirror = magnum::Cluster {
            uuid: "op-calico-uuid".to_owned(),
            stack_id: Some("kube-op01".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "calico".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .calico_tag(Some("3.31".to_owned()))
                .build(),
            ..Default::default()
        };
        let op_next_upgrade = apply_cluster_cni(&client, NAMESPACE, &op_cluster_no_mirror, false)
            .await
            .unwrap();
        assert_eq!(op_next_upgrade.spec.version.as_deref(), Some("3.31"));
        assert_eq!(
            op_next_upgrade.spec.image_repository.as_deref(),
            Some("mirror-a.example.com")
        );
        assert_eq!(
            op_next_upgrade
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("installation")),
            Some(&json!({ "calicoNetwork": { "mtu": 1450 } }))
        );

        // 4e-op-cilium: Operator-created Cilium ClusterCNI with custom values
        //               for keys Magnum also writes (`cni.chainingMode`,
        //               `sessionAffinity`) restores those values on rollback.
        let op_cilium = ClusterCni {
            metadata: ObjectMeta {
                name: Some("kube-op02".to_owned()),
                ..Default::default()
            },
            spec: ClusterCniSpec {
                r#type: "cilium".to_owned(),
                version: Some("1.18".to_owned()),
                provider_config: Some(btreemap! {
                    "cni".to_owned() => json!({ "chainingMode": "generic-veth" }),
                    "sessionAffinity".to_owned() => json!(false),
                }),
                ..Default::default()
            },
            status: None,
        };
        api.create(&PostParams::default(), &op_cilium)
            .await
            .unwrap();
        let op_cilium_snap = snapshot_cluster_cni(&client, NAMESPACE, "kube-op02")
            .await
            .unwrap()
            .unwrap();
        let op_cilium_cluster = magnum::Cluster {
            uuid: "op-cilium-uuid".to_owned(),
            stack_id: Some("kube-op02".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "cilium".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .cilium_tag(Some("1.19".to_owned()))
                .build(),
            ..Default::default()
        };
        apply_cluster_cni(&client, NAMESPACE, &op_cilium_cluster, false)
            .await
            .unwrap();
        restore_cluster_cni(&client, NAMESPACE, "kube-op02", Some(&op_cilium_snap))
            .await
            .unwrap();
        let op_cilium_rolled_back = api.get("kube-op02").await.unwrap();
        assert_eq!(op_cilium_rolled_back.spec.version.as_deref(), Some("1.18"));
        assert_eq!(
            op_cilium_rolled_back
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("cni"))
                .and_then(|v| v.get("chainingMode")),
            Some(&json!("generic-veth"))
        );
        assert_eq!(
            op_cilium_rolled_back
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("sessionAffinity")),
            Some(&json!(false))
        );

        // 4e. Snapshot -> upgrade -> SSA rollback -> subsequent upgrade on a
        //     Magnum-managed Cilium ClusterCNI with an operator-owned
        //     providerConfig key must preserve both metadata.labels["cluster-uuid"]
        //     and the operator's providerConfig key without stealing ownership.
        api.patch(
            "kube-cil01",
            &PatchParams::apply("platform-operator").force(),
            &Patch::Apply(&json!({
                "apiVersion": ClusterCni::api_version(&()),
                "kind": ClusterCni::kind(&()),
                "metadata": { "name": "kube-cil01" },
                "spec": {
                    "providerConfig": {
                        "ipv4NativeRoutingCIDR": "10.100.0.0/16",
                    },
                },
            })),
        )
        .await
        .expect("operator SSA patch must succeed");
        let cilium_snap = snapshot_cluster_cni(&client, NAMESPACE, "kube-cil01")
            .await
            .unwrap()
            .unwrap();
        let mut changed_cluster = cilium_cluster.clone();
        changed_cluster.labels.cilium_tag = Some("1.19".to_owned());
        changed_cluster.labels.cilium_hubble_ui_enabled = "false".to_owned();
        let upgraded_cilium = apply_cluster_cni(&client, NAMESPACE, &changed_cluster, false)
            .await
            .unwrap();
        assert_eq!(upgraded_cilium.spec.version.as_deref(), Some("1.19"));
        assert!(upgraded_cilium
            .spec
            .provider_config
            .as_ref()
            .and_then(|m| m.get("hubble"))
            .and_then(|v| v.get("ui"))
            .and_then(|v| v.get("enabled"))
            .is_none());
        restore_cluster_cni(&client, NAMESPACE, "kube-cil01", Some(&cilium_snap))
            .await
            .unwrap();
        let rolled_back_cilium = api.get("kube-cil01").await.unwrap();
        assert_eq!(rolled_back_cilium.spec.version, None);
        assert_eq!(
            rolled_back_cilium
                .metadata
                .labels
                .as_ref()
                .and_then(|l| l.get("cluster-uuid"))
                .map(String::as_str),
            Some("cilium-uuid")
        );
        assert_eq!(
            rolled_back_cilium
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("hubble"))
                .and_then(|v| v.get("ui"))
                .and_then(|v| v.get("enabled")),
            Some(&json!(true))
        );
        assert_eq!(
            rolled_back_cilium
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("ipv4NativeRoutingCIDR")),
            Some(&json!("10.100.0.0/16"))
        );
        // Subsequent upgrade must still preserve the operator-owned key (proving
        // rollback did not steal ownership under FIELD_MANAGER).
        let after_next_upgrade = apply_cluster_cni(&client, NAMESPACE, &cilium_cluster, false)
            .await
            .unwrap();
        assert_eq!(
            after_next_upgrade
                .metadata
                .labels
                .as_ref()
                .and_then(|l| l.get("cluster-uuid"))
                .map(String::as_str),
            Some("cilium-uuid")
        );
        assert_eq!(
            after_next_upgrade
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("ipv4NativeRoutingCIDR")),
            Some(&json!("10.100.0.0/16"))
        );

        let scaled_down_again =
            reconcile_existing_cluster_cni(&client, NAMESPACE, "kube-cil01", true)
                .await
                .unwrap()
                .unwrap();
        assert_eq!(
            scaled_down_again
                .spec
                .provider_config
                .as_ref()
                .and_then(|m| m.get("operator"))
                .and_then(|v| v.get("replicas")),
            Some(&json!(1))
        );
        let scaled_up = reconcile_existing_cluster_cni(&client, NAMESPACE, "kube-cil01", false)
            .await
            .unwrap()
            .unwrap();
        assert!(scaled_up
            .spec
            .provider_config
            .as_ref()
            .and_then(|m| m.get("operator"))
            .and_then(|v| v.get("replicas"))
            .is_none());
        let gen_upgraded = scaled_up.metadata.generation.unwrap();

        // 5. Status evaluation via real status subresource.
        let before_status = get_cluster_cni_status(&client, NAMESPACE, "kube-cil01")
            .await
            .unwrap()
            .unwrap();
        assert!(!before_status.ready);
        assert!(!before_status.terminal_failure);

        api.patch_status(
            "kube-cil01",
            &PatchParams::default(),
            &Patch::Merge(json!({
                "status": {
                    "observedGeneration": gen_upgraded,
                    "observedVersion": "1.19.11",
                    "targetVersion": "1.19.11",
                    "conditions": [Condition {
                        type_: "Ready".to_owned(),
                        status: "True".to_owned(),
                        reason: "Ready".to_owned(),
                        message: "cilium 1.19.11 is running".to_owned(),
                        last_transition_time: Time(k8s_openapi::jiff::Timestamp::now()),
                        observed_generation: Some(gen_upgraded),
                    }],
                },
            })),
        )
        .await
        .unwrap();

        // While cni.vexxhost.com/next-kubernetes-version="v1.34.0" is set and
        // status.observedNextKubernetesVersion has not caught up, ready stays false.
        let unacked_status = get_cluster_cni_status(&client, NAMESPACE, "kube-cil01")
            .await
            .unwrap()
            .unwrap();
        assert!(!unacked_status.ready);

        api.patch_status(
            "kube-cil01",
            &PatchParams::default(),
            &Patch::Merge(json!({
                "status": {
                    "observedNextKubernetesVersion": "v1.34.0",
                },
            })),
        )
        .await
        .unwrap();

        let ready_status = get_cluster_cni_status(&client, NAMESPACE, "kube-cil01")
            .await
            .unwrap()
            .unwrap();
        assert!(ready_status.ready);
        assert!(!ready_status.terminal_failure);
        assert_eq!(ready_status.observed_version.as_deref(), Some("1.19.11"));

        // 6. Calico cluster with imageRepository mirror.
        let calico_cluster = magnum::Cluster {
            uuid: "calico-uuid".to_owned(),
            stack_id: Some("kube-cal01".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "calico".to_owned(),
            },
            labels: magnum::ClusterLabels::builder()
                .container_infra_prefix(Some("registry.example.com/mirror".to_owned()))
                .build(),
            ..Default::default()
        };
        let calico_cni = apply_cluster_cni(&client, NAMESPACE, &calico_cluster, false)
            .await
            .expect("ClusterCNI CRD should accept Calico manifest");
        assert_eq!(calico_cni.spec.r#type, "calico");
        assert_eq!(calico_cni.spec.version, None);
        assert_eq!(
            calico_cni.spec.image_repository.as_deref(),
            Some("registry.example.com/mirror")
        );
        assert_eq!(calico_cni.spec.provider_config, None);

        // 7. Delete is idempotent.
        delete_cluster_cni(&client, NAMESPACE, &cilium_cluster)
            .await
            .unwrap();
        delete_cluster_cni(&client, NAMESPACE, &cilium_cluster)
            .await
            .unwrap();
        assert_eq!(
            get_cluster_cni_status(&client, NAMESPACE, "kube-cil01")
                .await
                .unwrap(),
            None
        );

        server.destroy().await.unwrap();
    }

    #[rstest]
    #[case::plain_text_404("v1.37.0")]
    #[case::json_404("v1.38.0")]
    #[tokio::test]
    async fn envtest_missing_clustercni_crd_returns_none(#[case] kubernetes_version: &str) {
        let mut environment = envtest::Environment::default();
        environment
            .binary_assets_settings
            .download_binary_assets_version = Some(kubernetes_version.to_owned());
        let server = environment.create().await.expect("envtest failed to start");
        let kubeconfig = Kubeconfig::from_yaml(server.as_ref()).unwrap();
        let config = Config::from_custom_kubeconfig(kubeconfig, &KubeConfigOptions::default())
            .await
            .unwrap();
        let client = Client::try_from(config).unwrap();

        let ns: Namespace =
            serde_json::from_value(json!({ "metadata": { "name": NAMESPACE } })).unwrap();
        Api::<Namespace>::all(client.clone())
            .create(&PostParams::default(), &ns)
            .await
            .unwrap();

        let status = get_cluster_cni_status(&client, NAMESPACE, "kube-legacy")
            .await
            .expect("missing ClusterCNI CRD should yield Ok(None)");
        assert_eq!(status, None);

        let legacy_cluster = magnum::Cluster {
            uuid: "legacy-uuid".to_owned(),
            stack_id: Some("kube-legacy".to_owned()),
            cluster_template: magnum::ClusterTemplate {
                network_driver: "calico".to_owned(),
            },
            ..Default::default()
        };
        delete_cluster_cni(&client, NAMESPACE, &legacy_cluster)
            .await
            .expect("delete_cluster_cni should ignore missing ClusterCNI CRD");

        assert!(matches!(
            preflight_cluster_cni(&client, NAMESPACE, &legacy_cluster, false).await,
            Err(CniError::CrdNotInstalled)
        ));
        assert!(matches!(
            apply_cluster_cni(&client, NAMESPACE, &legacy_cluster, false).await,
            Err(CniError::CrdNotInstalled)
        ));

        server.destroy().await.unwrap();
    }
}
