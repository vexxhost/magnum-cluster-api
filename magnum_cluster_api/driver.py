# Copyright (c) 2023 VEXXHOST, Inc.
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.


from __future__ import annotations

from datetime import datetime, timezone

from heatclient import exc  # type: ignore
from magnum import objects as magnum_objects  # type: ignore
from magnum.common import exception as magnum_exception  # type: ignore
from magnum.conductor import scale_manager  # type: ignore
from magnum.drivers.common import driver  # type: ignore
from magnum.objects import fields  # type: ignore
from oslo_log import log as logging  # type: ignore

from magnum_cluster_api import (
    clients,
    exceptions,
    magnum_cluster_api,
    monitor,
    objects,
    resources,
    sync,
    utils,
)

LOG = logging.getLogger(__name__)
CNI_HOOK_FAILURE_GRACE_SECONDS = 30


def _upgraded_flavor_id(current_flavor_id, old_default, new_default):
    """
    Return the flavor to use after upgrading to a new cluster template.

    Only values that inherited the previous template default follow the new
    template default.  Explicit overrides (set at cluster or node group creation)
    are preserved, and a template that omits the flavor keeps the current value.
    """
    if new_default and current_flavor_id == old_default:
        return new_default
    return current_flavor_id


def cluster_lock_wrapper(func):
    def wrapper(*args, **kwargs):
        cluster = args[2]  # Assuming cluster is the second argument
        with sync.ClusterLock(cluster.uuid):
            return func(*args, **kwargs)

    return wrapper


class BaseDriver(driver.Driver):
    needs_trust = False

    def __init__(self):
        self._k8s_api = None
        self._rust_driver = None

    @property
    def k8s_api(self):
        if getattr(self, "_k8s_api", None) is None:
            self._k8s_api = clients.get_pykube_api()
        return self._k8s_api

    @k8s_api.setter
    def k8s_api(self, value):
        self._k8s_api = value

    @property
    def rust_driver(self):
        if getattr(self, "_rust_driver", None) is None:
            self._rust_driver = utils.tpool_wrap(
                magnum_cluster_api.Driver("magnum-system")
            )
        return self._rust_driver

    @rust_driver.setter
    def rust_driver(self, value):
        self._rust_driver = value

    @property
    def kube_client(self):
        if not hasattr(self, "_kube_client"):
            self._kube_client = utils.tpool_wrap(magnum_cluster_api.KubeClient())
        return self._kube_client

    def _clear_empty_failure_domains(self, cluster: magnum_objects.Cluster):
        """
        Remove `failureDomain: ""` from the Cluster API objects of a cluster.

        Clusters created by older releases carry it, and Cluster API v1.10+
        rejects it. On management clusters without CRD validation ratcheting
        (Kubernetes < 1.30) every update to those objects fails until it is
        removed, so call this before reading or updating them.
        """
        self.rust_driver.clear_empty_failure_domains(cluster.stack_id)

    def create_cluster(
        self, context, cluster: magnum_objects.Cluster, cluster_create_timeout: int
    ):
        """
        Create cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_cluster(context, cluster)

        # NOTE(mnaser): We want to set the `stack_id` as early as possible to
        #               make sure we can use it in the cluster creation.
        cluster.stack_id = utils.generate_cluster_api_name(self.k8s_api)
        cluster.save()

        is_single_node = self._is_single_node(cluster.nodegroups)
        self.rust_driver.create_cluster(cluster, is_single_node=is_single_node)

        return self._create_cluster(context, cluster)

    @cluster_lock_wrapper
    def _create_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
    ):
        osc = clients.get_openstack_api(context)

        credential = osc.create_application_credential(
            user_id=cluster.user_id,
            name=cluster.uuid,
            description=f"Magnum cluster ({cluster.uuid})",
        )

        resources.CloudConfigSecret(
            context,
            self.kube_client,
            cluster,
            osc.cinder_region_name(),
            credential,
        ).apply()

        resources.ApiCertificateAuthoritySecret(
            context, self.kube_client, self.k8s_api, cluster
        ).apply()
        resources.EtcdCertificateAuthoritySecret(
            context, self.kube_client, self.k8s_api, cluster
        ).apply()
        resources.FrontProxyCertificateAuthoritySecret(
            context, self.kube_client, self.k8s_api, cluster
        ).apply()
        resources.ServiceAccountCertificateAuthoritySecret(
            context, self.kube_client, self.k8s_api, cluster
        ).apply()

        resources.apply_cluster_from_magnum_cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            skip_auto_scaling_release=True,
        )
        resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).apply(),

    def _get_cluster_status_reason(self, capi_cluster, cni_status=None):
        capi_cluster_status_reason = ""
        capi_ops_cluster_status_reason = ""

        # Get the latest event message of the CAPI Cluster
        capi_cluster_events = capi_cluster.events
        if capi_cluster_events:
            capi_cluster_status_reason += utils.format_event_message(
                list(capi_cluster_events)[-1]
            )

        # Get the latest event message of the CAPI OpenstackCluster
        capi_ops_cluster_events = []
        capi_ops_cluster = capi_cluster.openstack_cluster
        if capi_ops_cluster:
            capi_ops_cluster_events = capi_ops_cluster.events
        if capi_ops_cluster_events:
            capi_ops_cluster_status_reason += utils.format_event_message(
                list(capi_ops_cluster_events)[-1]
            )

        reason = "CAPI Cluster status: %s. CAPI OpenstackCluster status reason: %s" % (
            capi_cluster_status_reason,
            capi_ops_cluster_status_reason,
        )
        if cni_status and cni_status.get("message"):
            reason = f"{reason}. {cni_status['message']}"
        return reason

    @staticmethod
    def _condition_age_seconds(condition: dict) -> float | None:
        raw_ts = condition.get("lastTransitionTime")
        if not raw_ts or not isinstance(raw_ts, str):
            return None
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            return None
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - ts).total_seconds()

    @staticmethod
    def _is_single_node(nodegroups) -> bool:
        return (
            sum(
                (ng.node_count or 0)
                for ng in nodegroups
                if not (getattr(ng, "status", None) or "").startswith("DELETE")
            )
            < 2
        )

    def _target_is_single_node(
        self,
        cluster: magnum_objects.Cluster,
        updated_nodegroup: magnum_objects.NodeGroup | None = None,
    ) -> bool:
        nodegroups = list(cluster.nodegroups)
        if updated_nodegroup is not None:
            by_name = {ng.name: ng for ng in nodegroups}
            by_name[updated_nodegroup.name] = updated_nodegroup
            nodegroups = list(by_name.values())
        return self._is_single_node(nodegroups)

    def _reconcile_cni_node_sizing(
        self,
        cluster: magnum_objects.Cluster,
        updated_nodegroup: magnum_objects.NodeGroup | None = None,
        best_effort: bool = False,
    ):
        if cluster.cluster_template.network_driver != "cilium" or not cluster.stack_id:
            return
        is_single_node = self._target_is_single_node(
            cluster, updated_nodegroup=updated_nodegroup
        )
        try:
            self.rust_driver.reconcile_existing_cluster_cni(
                cluster.stack_id, is_single_node=is_single_node
            )
        except Exception:
            if not best_effort:
                raise
            LOG.warning(
                "Failed to reconcile Cilium ClusterCNI node sizing for cluster %s; "
                "will retry on next cluster operation.",
                cluster.uuid,
                exc_info=True,
            )

    @staticmethod
    def _fail_cluster_and_nodegroups(
        cluster: magnum_objects.Cluster,
        node_groups: list[magnum_objects.NodeGroup],
        reason: str,
    ):
        for ng in node_groups:
            if ng.status == fields.ClusterStatus.CREATE_IN_PROGRESS:
                ng.status = fields.ClusterStatus.CREATE_FAILED
                ng.status_reason = reason
                ng.save()
            elif ng.status == fields.ClusterStatus.UPDATE_IN_PROGRESS:
                ng.status = fields.ClusterStatus.UPDATE_FAILED
                ng.status_reason = reason
                ng.save()
            elif ng.status == fields.ClusterStatus.DELETE_IN_PROGRESS:
                ng.status = fields.ClusterStatus.DELETE_FAILED
                ng.status_reason = reason
                ng.save()

        cluster.status_reason = reason
        if cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS:
            cluster.status = fields.ClusterStatus.CREATE_FAILED
        else:
            cluster.status = fields.ClusterStatus.UPDATE_FAILED
        cluster.save()

    def update_cluster_control_plane_status(
        self,
        context,
        cluster: magnum_objects.Cluster,
    ):
        nodegroup = cluster.default_ng_master
        if nodegroup.status.endswith("_FAILED") or nodegroup.status.startswith(
            "DELETE"
        ):
            return nodegroup
        action = nodegroup.status.split("_")[0]

        kcp = resources.get_kubeadm_control_plane(self.k8s_api, cluster)
        if kcp is None:
            return nodegroup

        kcp_meta = kcp.obj.get("metadata", {})
        kcp_spec = kcp.obj.get("spec", {})
        kcp_status = kcp.obj.get("status", {})

        generation = kcp_status.get("observedGeneration", 1)
        if generation > 1:
            action = "UPDATE"

        kcp_gen = kcp_meta.get("generation")
        kcp_gen_current = (
            kcp_gen is None or kcp_status.get("observedGeneration") == kcp_gen
        )

        raw_kube_tag = (cluster.labels or {}).get("kube_tag")
        target_version = (
            raw_kube_tag.lstrip("v") if isinstance(raw_kube_tag, str) else ""
        )
        kcp_spec_version = kcp_spec.get("version")
        kcp_status_version = kcp_status.get("version")
        version_matches = not target_version or (
            (kcp_spec_version is None or kcp_spec_version.lstrip("v") == target_version)
            and (
                kcp_status_version is None
                or kcp_status_version.lstrip("v") == target_version
            )
        )

        ready = kcp_status.get("ready", False)
        failure_message = kcp_status.get("failureMessage")

        updated_replicas = kcp_status.get("updatedReplicas")
        replicas = kcp_status.get("replicas")

        if not kcp_gen_current or not version_matches or updated_replicas != replicas:
            nodegroup.status = f"{action}_IN_PROGRESS"
        elif (
            updated_replicas == replicas and nodegroup.node_count == replicas and ready
        ):
            nodegroup.status = f"{action}_COMPLETE"
        nodegroup.status_reason = failure_message

        nodegroup.save()

        return nodegroup

    @cluster_lock_wrapper
    def update_cluster_status(
        self, context, cluster: magnum_objects.Cluster, use_admin_ctx: bool = False
    ):
        # NOTE(mnaser): We may be called with a stale cluster object, so we
        #               need to refresh it to make sure we have the latest data.
        cluster.refresh()

        osc = clients.get_openstack_api(context)

        capi_cluster = resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).get_or_none()

        if cluster.status in (
            fields.ClusterStatus.CREATE_IN_PROGRESS,
            fields.ClusterStatus.UPDATE_IN_PROGRESS,
        ):
            # NOTE(mnaser): It's possible we run a cluster status update before
            #               the cluster is created. In that case, we don't want
            #               to update the cluster status.
            if capi_cluster is None:
                return

            cni_status = (
                self.rust_driver.get_cluster_cni_status(cluster.stack_id)
                if cluster.stack_id
                else None
            )
            if cni_status and cni_status.get("terminal_failure"):
                reason = cni_status.get("message") or (
                    f"ClusterCNI {cni_status.get('reason') or 'Failed'}"
                )
                self._fail_cluster_and_nodegroups(
                    cluster, list(cluster.nodegroups), reason
                )
                return

            capi_cluster.reload()
            capi_gen = (capi_cluster.obj.get("metadata") or {}).get("generation")
            capi_status = capi_cluster.obj.get("status") or {}
            capi_observed_gen = capi_status.get("observedGeneration")
            if capi_gen is not None and capi_observed_gen != capi_gen:
                return

            # ClusterReconciler updates Cluster.status.observedGeneration
            # independently of ClusterTopologyReconciler; wait until v1beta2
            # TopologyReconciled has also observed the current generation.
            v1beta2_conditions = (capi_status.get("v1beta2") or {}).get(
                "conditions"
            ) or []
            v1beta2_topo = next(
                (
                    c
                    for c in v1beta2_conditions
                    if c.get("type") == "TopologyReconciled"
                ),
                None,
            )
            if (
                capi_gen is not None
                and v1beta2_topo is not None
                and v1beta2_topo.get("observedGeneration") != capi_gen
            ):
                return

            conditions_map = {
                c["type"]: c for c in (capi_status.get("conditions") or [])
            }
            status_map = {k: v["status"] for k, v in conditions_map.items()}

            topology_cond = conditions_map.get("TopologyReconciled") or v1beta2_topo
            if topology_cond and topology_cond.get("status") == "False":
                topo_reason = topology_cond.get("reason")
                topo_message = topology_cond.get("message") or ""
                is_cni_hook_failure = (
                    cluster.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
                    and topo_reason in ("TopologyReconcileFailed", "ReconcileFailed")
                    and "got failure response" in topo_message
                    and '.capi-cni"' in topo_message
                    and cni_status is not None
                    and cni_status.get("generation_current") is True
                    and (
                        '"before-cluster-upgrade.capi-cni"' in topo_message
                        or (
                            cni_status.get("ready")
                            and cni_status.get("upgrade_compatible") is False
                        )
                    )
                )
                if is_cni_hook_failure:
                    # Only prefer cni_status["message"] when CNI is ready and
                    # incompatible; when CNI is still rolling out, its message
                    # is a progress string ("Upgrading: ..."), so use topo_message.
                    reason = (
                        cni_status.get("message")
                        if cni_status.get("ready")
                        and cni_status.get("upgrade_compatible") is False
                        else None
                    ) or (
                        topo_message
                        or cni_status.get("message")
                        or "ClusterCNI Incompatible: CNI does not support target Kubernetes version"
                    )
                    # Require the hook failure to persist across a second poll
                    # and past the grace window so stale informer-cache races or
                    # transient 409 conflicts in CNI hooks do not falsely abort
                    # healthy upgrades.
                    cond_age = self._condition_age_seconds(topology_cond)
                    grace_elapsed = (
                        cond_age is None or cond_age >= CNI_HOOK_FAILURE_GRACE_SECONDS
                    )
                    if cluster.status_reason == reason and grace_elapsed:
                        self._fail_cluster_and_nodegroups(
                            cluster, list(cluster.nodegroups), reason
                        )
                    else:
                        cluster.status_reason = reason
                        cluster.save()
                    return

                reason = self._get_cluster_status_reason(
                    capi_cluster, cni_status=cni_status
                )
                if topo_message:
                    reason = f"{reason}. {topo_message}"
                cluster.status_reason = reason
                cluster.save()
                return

            for condition in ("ControlPlaneReady", "InfrastructureReady", "Ready"):
                if status_map.get(condition) != "True":
                    cluster.status_reason = self._get_cluster_status_reason(
                        capi_cluster, cni_status=cni_status
                    )
                    cluster.save()
                    return

            api_endpoint = capi_cluster.obj["spec"]["controlPlaneEndpoint"]
            cluster.api_address = (
                f"https://{api_endpoint['host']}:{api_endpoint['port']}"
            )
            cluster.coe_version = capi_cluster.obj["spec"]["topology"]["version"]

            # NOTE(oleks): To avoid autoscaler crashes, we deploy it after the
            #              cluster api endpoint is reachable.
            if (
                cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS
                and utils.get_auto_scaling_enabled(cluster)
            ):
                resources.ClusterAutoscalerHelmRelease(self.k8s_api, cluster).apply()

            # Hold nodegroup and cluster completion while ClusterCNI is still
            # converging so CNI-only upgrades do not flip nodegroups to
            # UPDATE_COMPLETE before CNI finishes (or fails terminally).
            if cni_status and not cni_status.get("ready"):
                cluster.status_reason = cni_status.get("message") or (
                    "ClusterCNI Pending: waiting for CNI to be ready"
                )
                cluster.save()
                return

            # TODO: watch for topology change instead
            node_groups = [
                self.update_cluster_control_plane_status(context, cluster)
            ] + self.update_nodegroups_status(context, cluster)

            for ng in node_groups:
                if not ng.status.endswith("_COMPLETE"):
                    if cni_status and cni_status.get("message"):
                        cluster.status_reason = cni_status["message"]
                        cluster.save()
                    return
                if ng.status == fields.ClusterStatus.DELETE_COMPLETE:
                    should_destroy = (
                        not ng.is_default
                        or cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                    )
                    if should_destroy:
                        ng.destroy()
                    continue

            if cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS:
                cluster.status_reason = None
                cluster.status = fields.ClusterStatus.CREATE_COMPLETE
            if cluster.status == fields.ClusterStatus.UPDATE_IN_PROGRESS:
                cluster.status_reason = None
                cluster.status = fields.ClusterStatus.UPDATE_COMPLETE

            cluster.save()
            return

        # TODO: watch for topology change instead
        self.update_cluster_control_plane_status(context, cluster)
        self.update_nodegroups_status(context, cluster)

        if cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS:
            if capi_cluster and capi_cluster.exists():
                cluster.status_reason = self._get_cluster_status_reason(capi_cluster)
                cluster.save()
                return

            # NOTE(mnaser): We delete the application credentials at this stage
            #               to make sure CAPI doesn't lose access to OpenStack.
            # NOTE(maximmonin): Keystone policy may forbid extraction of project
            #                   application credentials with admin rights.
            osc.delete_application_credential(
                user_id=cluster.user_id,
                name=cluster.uuid,
            )

            resources.CloudConfigSecret(context, self.kube_client, cluster).delete()
            resources.ApiCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.EtcdCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.FrontProxyCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.ServiceAccountCertificateAuthoritySecret(
                context, self.kube_client, self.k8s_api, cluster
            ).delete()
            resources.ClusterServerGroups(context, cluster).delete()

            cluster.status_reason = None
            cluster.status = fields.ClusterStatus.DELETE_COMPLETE
            cluster.save()

    @cluster_lock_wrapper
    def update_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        scale_manager=None,
        rollback=False,
    ):
        """
        Update cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        raise NotImplementedError()

    @cluster_lock_wrapper
    def resize_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        resize_manager: scale_manager.ScaleManager,
        node_count: int,
        nodes_to_remove: list[str],
        nodegroup: magnum_objects.NodeGroup = None,
    ):
        """
        Resize cluster (primarily add or remove nodes).

        The cluster object passed to this method is already not in `UPDATE_IN_PROGRESS`
        state and the node group object passed to this method is in `UPDATE_IN_PROGRESS`
        state and saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_cluster(context, cluster, validate_cni_tag_label=False)
        self._clear_empty_failure_domains(cluster)

        if nodes_to_remove:
            machines = objects.Machine.objects(self.k8s_api).filter(
                namespace="magnum-system",
                selector={
                    "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                    "topology.cluster.x-k8s.io/deployment-name": nodegroup.name,
                },
            )

            for machine in machines:
                instance_uuid = machine.obj["spec"]["providerID"].split("/")[-1]
                if instance_uuid in nodes_to_remove:
                    machine.obj["metadata"].setdefault("annotations", {})
                    machine.obj["metadata"]["annotations"][
                        "cluster.x-k8s.io/delete-machine"
                    ] = "yes"
                    utils.kube_apply_patch(machine)

        self._update_nodegroup(context, cluster, nodegroup)

    @cluster_lock_wrapper
    def upgrade_cluster(
        self,
        context,
        cluster: magnum_objects.Cluster,
        cluster_template: magnum_objects.ClusterTemplate,
        max_batch_size,
        nodegroup: magnum_objects.NodeGroup,
        scale_manager=None,
        rollback=False,
    ):
        """
        Upgrade a cluster to a new version of Kubernetes.

        The only label that we change during the upgrade is the `kube_tag` label.
        Flavors that inherited the current ClusterTemplate's defaults are moved to
        the target ClusterTemplate's flavors so Cluster API can roll existing nodes
        onto them.  Explicit cluster or node group flavor overrides are preserved,
        and flavor changes are reverted if the topology update is not applied.

        Historically, the upgrade cluster has been a "hammer" that was used to sync the
        Kubernetes Cluster API objects with the Magnum objects.  However, by doing this,
        we're losing the ability to maintain the existing labels of the cluster.

        For now, upgrade cluster simply modifies the labels that are necessary for the
        upgrade, nothing else.  For the future, we can perhaps use the `update_cluster`
        API.

        This method is called synchonously by the Magnum API, therefore it will be blocking
        the Magnum API, so it should be as fast as possible.
        """
        # XXX(mnaser): The Magnum API historically only did upgrade one node group at a
        #              time.  This is a limitation of the Magnum API and not the Magnum
        #              Cluster API since doing multiple rolling upgrades was not very
        #              well supported in the past.
        #
        #              The Magnum Cluster API does not have this limitation in this case
        #              we ignore the `nodegroup` parameter and upgrade the entire cluster
        #              at once.
        old_template = getattr(cluster, "cluster_template", None)
        updated_labels = utils.validate_cluster_upgrade(cluster, cluster_template)

        old_template_id = cluster.cluster_template_id
        old_labels = dict(cluster.labels or {})
        old_master_flavor_id = cluster.master_flavor_id
        old_flavor_id = cluster.flavor_id

        old_default_flavors = {
            "master": getattr(old_template, "master_flavor_id", None),
            "worker": getattr(old_template, "flavor_id", None),
        }
        new_default_flavors = {
            "master": cluster_template.master_flavor_id,
            "worker": cluster_template.flavor_id,
        }

        cluster.cluster_template_id = cluster_template.uuid
        cluster.cluster_template = cluster_template
        if hasattr(cluster, "obj_reset_changes"):
            cluster.obj_reset_changes(["cluster_template"], recursive=True)
        # Reassigning `cluster.labels` (rather than mutating in place) ensures
        # oslo_versionedobjects marks `labels` dirty so Magnum persists it.
        cluster.labels = updated_labels
        cluster.master_flavor_id = _upgraded_flavor_id(
            cluster.master_flavor_id,
            old_default_flavors["master"],
            new_default_flavors["master"],
        )
        cluster.flavor_id = _upgraded_flavor_id(
            cluster.flavor_id,
            old_default_flavors["worker"],
            new_default_flavors["worker"],
        )

        nodegroups = list(cluster.nodegroups)
        nodegroup_snapshots = [
            (ng, ng.status, ng.image_id, ng.flavor_id, dict(ng.labels or {}))
            for ng in nodegroups
        ]
        mutated_nodegroups = []
        is_single_node = self._is_single_node(nodegroups)

        # NOTE(mnaser): We run a full apply on the cluster regardless of the changes, since
        #               the expectation is that running an upgrade operation will change
        #               the cluster in some way.
        cni_mutated = False
        cni_snapshot = None
        try:
            try:
                self.rust_driver.preflight_cluster_cni_check(
                    cluster, is_single_node=is_single_node
                )
            except magnum_cluster_api.CniValidationError as err:
                raise exceptions.ClusterCNIPreflightFailed(reason=str(err)) from err

            for snapshot in nodegroup_snapshots:
                ng, _, _, orig_flavor_id, orig_labels = snapshot
                role = "master" if ng.role == "master" else "worker"
                ng.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
                ng.image_id = cluster_template.image_id
                ng.flavor_id = _upgraded_flavor_id(
                    orig_flavor_id,
                    old_default_flavors[role],
                    new_default_flavors[role],
                )
                ng_labels = dict(orig_labels)
                ng_labels["kube_tag"] = cluster_template.labels["kube_tag"]
                ng.labels = ng_labels
                ng.save()
                mutated_nodegroups.append(snapshot)

            # Build and validate the CAPI Cluster manifest (OpenStack lookups,
            # immutable-field resolution, and CAPI validating webhook dry-run)
            # and apply addon secrets before deleting live CCM/CSI pods or
            # mutating ClusterCNI.
            capi_cluster_obj = resources.Cluster(
                context,
                self.kube_client,
                self.k8s_api,
                cluster,
                rust_driver=self.rust_driver,
            ).get_object()

            # Ensure the target release's ClusterClass exists before CAPI's
            # dry-run validating webhook checks spec.topology.class and its
            # variable schema (safe and idempotent for running clusters).
            self.rust_driver.apply_cluster_class()

            self._clear_empty_failure_domains(cluster)
            self.kube_client.update_cluster(
                "magnum-system",
                cluster.stack_id,
                capi_cluster_obj,
                dry_run=True,
            )
            resources.apply_cluster_from_magnum_cluster(
                context, self.kube_client, self.k8s_api, cluster
            )

            cni_snapshot = self.rust_driver.snapshot_cluster_cni(cluster.stack_id)
            cni_mutated = True
            self.rust_driver.upgrade_cluster(
                cluster, is_single_node=is_single_node, apply_cluster_class=False
            )

            self.kube_client.update_cluster(
                "magnum-system",
                cluster.stack_id,
                capi_cluster_obj,
            )
        except Exception:
            # Always restore in-memory cluster fields first so Magnum's conductor
            # cannot commit aborted template/label changes even if a downstream
            # rollback step raises.
            cluster.cluster_template_id = old_template_id
            if old_template is not None:
                cluster.cluster_template = old_template
            cluster.labels = old_labels
            cluster.master_flavor_id = old_master_flavor_id
            cluster.flavor_id = old_flavor_id
            if hasattr(cluster, "obj_reset_changes"):
                cluster.obj_reset_changes(
                    [
                        "cluster_template_id",
                        "cluster_template",
                        "labels",
                        "master_flavor_id",
                        "flavor_id",
                    ],
                    recursive=True,
                )
            if cni_mutated:
                try:
                    self.rust_driver.restore_cluster_cni(cluster.stack_id, cni_snapshot)
                except Exception:
                    LOG.warning(
                        "Failed to roll back ClusterCNI for cluster %s after upgrade failure.",
                        cluster.uuid,
                        exc_info=True,
                    )
            for (
                ng,
                orig_status,
                orig_image_id,
                orig_flavor_id,
                orig_labels,
            ) in mutated_nodegroups:
                try:
                    ng.status = orig_status
                    ng.image_id = orig_image_id
                    ng.flavor_id = orig_flavor_id
                    ng.labels = orig_labels
                    ng.save()
                except Exception:
                    LOG.warning(
                        "Failed to roll back nodegroup %s for cluster %s after upgrade failure.",
                        ng.name,
                        cluster.uuid,
                        exc_info=True,
                    )
            raise

        # NOTE(mnaser): We do not save the cluster object here because the Magnum driver
        #               will save the object that it passed to us here.

    @cluster_lock_wrapper
    def delete_cluster(self, context, cluster: magnum_objects.Cluster):
        """
        Delete cluster.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        if cluster.stack_id is None:
            return
        # NOTE(mnaser): This should be removed when this is fixed:
        #
        #               https://github.com/kubernetes-sigs/cluster-api-provider-openstack/issues/842
        #               https://github.com/kubernetes-sigs/cluster-api-provider-openstack/pull/990
        utils.delete_loadbalancers(context, cluster)

        if (cluster.labels or {}).get("kube_tag"):
            self.rust_driver.delete_cluster(cluster)
        resources.Cluster(
            context,
            self.kube_client,
            self.k8s_api,
            cluster,
            rust_driver=self.rust_driver,
        ).delete()
        resources.ClusterAutoscalerHelmRelease(self.k8s_api, cluster).delete()

    # magnum-cluster-api driver supports control plane resize
    def validate_master_resize(self, node_count):
        if node_count % 2 == 0 or node_count < 1:
            raise magnum_exception.MasterNGSizeInvalid(requested_size=node_count)

    def validate_cluster_template_create(
        self, context, cluster_template: magnum_objects.ClusterTemplate
    ):
        utils.validate_network_driver(cluster_template.network_driver)
        utils.validate_kube_tag(cluster_template.labels, required=False)
        utils.validate_cni_tag(cluster_template.network_driver, cluster_template.labels)

    def validate_cluster_template_update(
        self,
        context,
        cluster_template: magnum_objects.ClusterTemplate,
        changed_fields: set[str],
    ):
        driver_changed = bool(
            changed_fields & {"driver", "server_type", "cluster_distro", "coe"}
        )
        if driver_changed or "network_driver" in changed_fields:
            utils.validate_network_driver(cluster_template.network_driver)
        if driver_changed or "labels" in changed_fields:
            utils.validate_kube_tag(cluster_template.labels, required=False)
        if (
            driver_changed
            or "network_driver" in changed_fields
            or "labels" in changed_fields
        ):
            utils.validate_cni_tag(
                cluster_template.network_driver, cluster_template.labels
            )

    def validate_cluster_create(
        self,
        context,
        cluster: magnum_objects.Cluster,
        master_count: int | None = None,
        node_count: int | None = None,
    ):
        utils.validate_cluster(context, cluster, master_count=master_count)
        utils.validate_cluster_server_group_members_quota(
            context,
            cluster,
            master_count=master_count,
            node_count=node_count,
        )

    def validate_cluster_resize(
        self,
        context,
        cluster: magnum_objects.Cluster,
        node_count: int,
        nodes_to_remove: list[str] | None,
        nodegroup: magnum_objects.NodeGroup,
    ):
        if node_count <= nodegroup.node_count:
            return

        if nodegroup.role == "master":
            utils.validate_controlplane_server_group_members_quota(
                context, cluster, requested=node_count
            )
            return

        utils.validate_nodegroup_server_group_members_quota(
            context, cluster, nodegroup, requested=node_count
        )

    def validate_cluster_upgrade(
        self,
        context,
        cluster: magnum_objects.Cluster,
        cluster_template: magnum_objects.ClusterTemplate,
        max_batch_size,
        nodegroup: magnum_objects.NodeGroup,
    ):
        utils.validate_cluster_upgrade(cluster, cluster_template)

    def validate_nodegroup_create(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        utils.validate_nodegroup(nodegroup)
        utils.validate_nodegroup_server_group_members_quota(context, cluster, nodegroup)

    def validate_nodegroup_update(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
        changed_fields: set[str],
    ):
        if nodegroup.role == "master":
            return

        if not (changed_fields & {"max_node_count", "min_node_count"}):
            return

        if not utils.is_auto_scaling_enabled(cluster):
            return

        requested_members = utils.get_node_group_autoscaler_max_node_count(nodegroup)
        current_nodegroup = magnum_objects.NodeGroup.get_by_uuid(
            context, cluster.uuid, nodegroup.uuid
        )
        try:
            current_members = utils.get_node_group_autoscaler_max_node_count(
                current_nodegroup
            )
        except magnum_exception.InvalidParameterValue:
            current_members = None

        if current_members is None or requested_members > current_members:
            utils.validate_nodegroup_server_group_members_quota(
                context, cluster, nodegroup, requested=requested_members
            )

    @cluster_lock_wrapper
    def create_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Create node group.

        The cluster object passed to this method is already in `UPDATE_IN_PROGRESS` state
        and the node group object passed to this method is in `CREATE_IN_PROGRESS` state.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        utils.validate_nodegroup(nodegroup)
        utils.ensure_worker_server_group(
            ctx=context, cluster=cluster, node_group=nodegroup
        )
        self._clear_empty_failure_domains(cluster)

        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)
        cluster_resource.obj["spec"]["topology"]["workers"][
            "machineDeployments"
        ].append(resources.mutate_machine_deployment(context, cluster, nodegroup))

        utils.kube_apply_patch(cluster_resource)
        self._reconcile_cni_node_sizing(
            cluster, updated_nodegroup=nodegroup, best_effort=True
        )

    def update_nodegroups_status(
        self, context, cluster: magnum_objects.Cluster
    ) -> list[magnum_objects.NodeGroup]:
        cluster_resource = objects.Cluster.for_magnum_cluster_or_none(
            self.k8s_api, cluster
        )
        if cluster_resource is None:
            return cluster.nodegroups

        node_groups = []
        for node_group in cluster.nodegroups:
            # NOTE(mnaser): Nothing to do if the node group is in `DELETE_COMPLETE`
            #               state and skip work if it's a master node group.
            if node_group.role == "master":
                continue

            if node_group.status == fields.ClusterStatus.DELETE_COMPLETE:
                should_destroy = (
                    not node_group.is_default
                    or cluster.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                )
                if should_destroy:
                    node_group.destroy()
                continue

            node_groups.append(node_group)

            md = objects.MachineDeployment.for_node_group_or_none(
                self.k8s_api, cluster, node_group
            )

            # NOTE(mnaser): If the cluster is in `DELETE_IN_PROGRESS` state, we need to
            #               wait for the `MachineDeployment` to be deleted before we can
            #               mark the node group as `DELETE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.DELETE_IN_PROGRESS
                and md is None
            ):
                utils.delete_worker_server_group(
                    ctx=context, cluster=cluster, node_group=node_group
                )
                node_group.status = fields.ClusterStatus.DELETE_COMPLETE
                node_group.save()
                continue

            md_is_running = (
                md is not None and md.obj.get("status", {}).get("phase") == "Running"
            )

            # NOTE(mnaser): If the node group is in `CREATE_IN_PROGRESS` state, we need to
            #               wait for the `MachineDeployment` to be hit the `Running` phase
            #               before we can mark the node group as `CREATE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.CREATE_IN_PROGRESS
                and md_is_running
            ):
                node_group.status = fields.ClusterStatus.CREATE_COMPLETE
                node_group.save()
                continue

            # Get list of all of the OpenStackMachine objects for this node group
            machines = objects.OpenStackMachine.objects(
                self.k8s_api, namespace="magnum-system"
            ).filter(
                selector={
                    "cluster.x-k8s.io/cluster-name": cluster.stack_id,
                    "topology.cluster.x-k8s.io/deployment-name": node_group.name,
                },
            )

            # Ensure that the image ID from the spec matches all of the OpenStackMachine objects
            # for this node group
            md_spec = cluster_resource.get_machine_deployment_spec(node_group.name)
            md_variables = {
                i["name"]: i["value"] for i in md_spec["variables"]["overrides"]
            }
            image_id_match = all(
                [
                    machine.obj["spec"]["image"]["id"] == md_variables["imageUUID"]
                    for machine in machines
                ]
            )

            # Ensure that the flavor from the spec matches all of the OpenStackMachine objects
            # for this node group (while vertical resizing group)
            flavor_match = all(
                [
                    machine.obj["spec"]["flavor"] == md_variables["flavor"]
                    for machine in machines
                ]
            )

            # NOTE(mnaser): If the cluster is in `UPDATE_IN_PROGRESS` state, we need to
            #               wait for the `MachineDeployment` to match the desired state
            #               from the `Cluster` resource and that it is in the `Running`
            #               phase before we can mark the node group as `UPDATE_COMPLETE`.
            if (
                node_group.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
                and md_is_running
                and md.equals_spec(
                    cluster_resource.get_machine_deployment_spec(node_group.name)
                )
                and image_id_match
                and flavor_match
            ):
                node_group.status = fields.ClusterStatus.UPDATE_COMPLETE
                node_group.save()
                continue

        return node_groups

    @cluster_lock_wrapper
    def update_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Update node group (primarily resize it)

        This cluster object passed to this method is already in `UPDATE_IN_PROGRESS` state
        and the node group object passed to this method is in `UPDATE_IN_PROGRESS` state
        but it's not saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """
        self._clear_empty_failure_domains(cluster)
        self._update_nodegroup(context, cluster, nodegroup)

    def _update_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        utils.validate_nodegroup(nodegroup)

        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)

        if nodegroup.role == "master":
            current_count = cluster_resource.obj["spec"]["topology"]["controlPlane"][
                "replicas"
            ]
            if current_count == nodegroup.node_count:
                return

            cluster_resource.obj["spec"]["topology"]["controlPlane"][
                "replicas"
            ] = nodegroup.node_count
        else:
            utils.ensure_worker_server_group(
                ctx=context, cluster=cluster, node_group=nodegroup
            )

            current_md_spec = cluster_resource.get_machine_deployment_spec(
                nodegroup.name
            )
            target_md_spec = resources.mutate_machine_deployment(
                context,
                cluster,
                nodegroup,
                cluster_resource.get_machine_deployment_spec(nodegroup.name),
            )

            if current_md_spec == target_md_spec:
                return

            # Normal update for other changes
            cluster_resource.set_machine_deployment_spec(nodegroup.name, target_md_spec)

        scaling_to_single_node = self._target_is_single_node(
            cluster, updated_nodegroup=nodegroup
        )
        if scaling_to_single_node:
            self._reconcile_cni_node_sizing(
                cluster, updated_nodegroup=nodegroup, best_effort=False
            )

        utils.kube_apply_patch(cluster_resource)

        nodegroup.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        nodegroup.save()

        cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        cluster.save()

        if not scaling_to_single_node:
            self._reconcile_cni_node_sizing(
                cluster, updated_nodegroup=nodegroup, best_effort=True
            )

    @cluster_lock_wrapper
    def delete_nodegroup(
        self,
        context,
        cluster: magnum_objects.Cluster,
        nodegroup: magnum_objects.NodeGroup,
    ):
        """
        Delete node group.

        The cluster resource that is passed to this method is already in `UPDATE_IN_PROGRESS`
        however the node group object passed to this method is in `DELETE_IN_PROGRESS` state
        but it's not saved.

        This method is called asynchonously by the Magnum API, therefore it will not be
        blocking the Magnum API.
        """

        # NOTE(mnaser): We want to switch the node group to `DELETE_IN_PROGRESS` state
        #               as soon as possible to make sure that the Magnum API knows that
        #               the node group is being deleted.
        nodegroup.status = fields.ClusterStatus.DELETE_IN_PROGRESS
        nodegroup.save()

        self._clear_empty_failure_domains(cluster)
        cluster_resource = objects.Cluster.for_magnum_cluster(self.k8s_api, cluster)

        try:
            md_index = cluster_resource.get_machine_deployment_index(nodegroup.name)
        except exceptions.MachineDeploymentNotFound:
            # NOTE(mnaser): The Magnum node group API assumes that the node group is
            #               gone if we get `exc.HTTPNotFound` so we raise it here to
            #               let it destroy the node group.
            raise exc.HTTPNotFound()

        del cluster_resource.obj["spec"]["topology"]["workers"]["machineDeployments"][
            md_index
        ]

        scaling_to_single_node = self._target_is_single_node(
            cluster, updated_nodegroup=nodegroup
        )
        if scaling_to_single_node:
            self._reconcile_cni_node_sizing(
                cluster, updated_nodegroup=nodegroup, best_effort=False
            )

        utils.kube_apply_patch(cluster_resource)

        if not scaling_to_single_node:
            self._reconcile_cni_node_sizing(
                cluster, updated_nodegroup=nodegroup, best_effort=True
            )

    @cluster_lock_wrapper
    def get_monitor(self, context, cluster: magnum_objects.Cluster):
        return monitor.Monitor(context, cluster)

    # def rotate_ca_certificate(self, context, cluster):
    #     raise exception.NotSupported(
    #         "'rotate_ca_certificate' is not supported by this driver.")

    def create_federation(self, context, federation):
        raise NotImplementedError()

    def update_federation(self, context, federation):
        raise NotImplementedError()

    def delete_federation(self, context, federation):
        raise NotImplementedError()


class UbuntuDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "ubuntu", "coe": "kubernetes"},
        ]


class UbuntuFocalDriver(UbuntuDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "ubuntu-focal", "coe": "kubernetes"},
        ]


class DebianDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "debian", "coe": "kubernetes"},
        ]


class FlatcarDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "flatcar", "coe": "kubernetes"},
        ]


class RockyLinuxDriver(BaseDriver):
    @property
    def provides(self):
        return [
            {"server_type": "vm", "os": "rockylinux", "coe": "kubernetes"},
        ]
