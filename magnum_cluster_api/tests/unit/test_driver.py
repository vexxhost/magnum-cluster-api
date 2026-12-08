# Copyright (c) 2024 VEXXHOST, Inc.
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

import re
from datetime import datetime, timedelta, timezone
from unittest import mock

import openstack
import pykube
import pytest
import responses
from heatclient import exc  # type: ignore
from magnum import objects as magnum_objects  # type: ignore
from magnum.common import exception as magnum_exception  # type: ignore
from magnum.objects import fields  # type: ignore
from magnum.tests.unit.objects import utils  # type: ignore
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore
from oslo_serialization import base64, jsonutils  # type: ignore
from oslo_utils import uuidutils  # type: ignore
from oslo_versionedobjects import fields as ovo_fields  # type: ignore
from responses import matchers

from magnum_cluster_api import (
    driver,
    exceptions,
    magnum_cluster_api,
    objects,
    resources,
)


def test_base_driver_does_not_need_trust():
    assert driver.BaseDriver.needs_trust is False


def test_debian_driver_provides():
    debian_driver = driver.DebianDriver.__new__(driver.DebianDriver)

    assert debian_driver.provides == [
        {"server_type": "vm", "os": "debian", "coe": "kubernetes"},
    ]


@pytest.mark.parametrize(
    "cluster_status",
    [
        fields.ClusterStatus.CREATE_IN_PROGRESS,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
    ],
)
@pytest.mark.parametrize(
    "capi_cluster_obj",
    [{}, {"status": {}}],
    ids=["without-status", "with-empty-status"],
)
def test_update_cluster_status_without_capi_conditions(
    mocker,
    context,
    requests_mock,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    cluster_status,
    capi_cluster_obj,
):
    cluster_obj.status = cluster_status
    cluster_obj.refresh = mocker.MagicMock()
    ubuntu_driver._kube_client = mocker.MagicMock()

    mocker.patch.object(
        ubuntu_driver,
        "update_cluster_control_plane_status",
        return_value=cluster_obj.default_ng_master,
    )
    mocker.patch.object(ubuntu_driver, "update_nodegroups_status", return_value=[])
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    capi_cluster = mocker.Mock(obj=capi_cluster_obj)
    mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value = capi_cluster
    mocker.patch.object(
        ubuntu_driver, "_get_cluster_status_reason", return_value="CAPI pending"
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    capi_cluster.reload.assert_called_once_with()
    assert cluster_obj.status == cluster_status
    assert cluster_obj.status_reason == "CAPI pending"
    cluster_obj.save.assert_called_once_with()


def _ready_capi_cluster(mocker, kube_tag="v1.34.8", extra_conditions=None):
    conditions = [
        {"type": "ControlPlaneReady", "status": "True"},
        {"type": "InfrastructureReady", "status": "True"},
        {"type": "Ready", "status": "True"},
    ]
    if extra_conditions:
        conditions.extend(extra_conditions)
    return mocker.Mock(
        obj={
            "spec": {
                "controlPlaneEndpoint": {"host": "10.0.0.10", "port": 6443},
                "topology": {"version": kube_tag},
            },
            "status": {"conditions": conditions},
        },
        events=[],
        openstack_cluster=None,
    )


def _setup_status_poll(
    mocker,
    ubuntu_driver,
    cluster_obj,
    cluster_status,
    capi_cluster,
    cni_status,
    master_status=None,
    worker_nodegroups=None,
):
    cluster_obj.status = cluster_status
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.refresh = mocker.MagicMock()
    if master_status is None:
        master_status = (
            fields.ClusterStatus.CREATE_COMPLETE
            if cluster_status == fields.ClusterStatus.CREATE_IN_PROGRESS
            else fields.ClusterStatus.UPDATE_COMPLETE
        )
    cluster_obj.default_ng_master.status = master_status
    cluster_obj.default_ng_master.save.reset_mock()
    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = cni_status

    mocker.patch.object(
        ubuntu_driver,
        "update_cluster_control_plane_status",
        return_value=cluster_obj.default_ng_master,
    )
    mocker.patch.object(
        ubuntu_driver,
        "update_nodegroups_status",
        return_value=worker_nodegroups if worker_nodegroups is not None else [],
    )
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value = capi_cluster


@pytest.mark.parametrize(
    "cluster_status,expected_complete",
    [
        (fields.ClusterStatus.CREATE_IN_PROGRESS, fields.ClusterStatus.CREATE_COMPLETE),
        (fields.ClusterStatus.UPDATE_IN_PROGRESS, fields.ClusterStatus.UPDATE_COMPLETE),
    ],
)
def test_update_cluster_status_waits_for_cni_ready(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    cluster_status,
    expected_complete,
):
    capi_cluster = _ready_capi_cluster(mocker)
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        cluster_status,
        capi_cluster,
        cni_status={
            "ready": False,
            "terminal_failure": False,
            "reason": "Upgrading",
            "message": "ClusterCNI Upgrading: upgrading cilium to 1.19.11",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == cluster_status
    assert (
        cluster_obj.status_reason == "ClusterCNI Upgrading: upgrading cilium to 1.19.11"
    )
    cluster_obj.save.assert_called_once_with()

    # Once ClusterCNI reports Ready, the cluster completes and clears status_reason.
    cluster_obj.save.reset_mock()
    ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = {
        "ready": True,
        "terminal_failure": False,
        "reason": "Ready",
        "message": None,
    }

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == expected_complete
    assert cluster_obj.status_reason is None
    cluster_obj.save.assert_called_once_with()


@pytest.mark.parametrize(
    "cluster_status,expected_failed",
    [
        (fields.ClusterStatus.CREATE_IN_PROGRESS, fields.ClusterStatus.CREATE_FAILED),
        (fields.ClusterStatus.UPDATE_IN_PROGRESS, fields.ClusterStatus.UPDATE_FAILED),
    ],
)
def test_update_cluster_status_fails_fast_on_terminal_cni_error(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
    cluster_status,
    expected_failed,
):
    worker_node_group_obj.status = cluster_status
    worker_node_group_obj.save.reset_mock()
    capi_cluster = mocker.Mock(obj={})
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        cluster_status,
        capi_cluster,
        cni_status={
            "ready": False,
            "terminal_failure": True,
            "reason": "DowngradeRejected",
            "message": "ClusterCNI DowngradeRejected: 1.15.3 is older than 1.18.17",
        },
        master_status=cluster_status,
        worker_nodegroups=[worker_node_group_obj],
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    expected_reason = "ClusterCNI DowngradeRejected: 1.15.3 is older than 1.18.17"
    assert cluster_obj.status == expected_failed
    assert cluster_obj.status_reason == expected_reason
    cluster_obj.save.assert_called_once_with()
    assert cluster_obj.default_ng_master.status == expected_failed
    assert cluster_obj.default_ng_master.status_reason == expected_reason
    cluster_obj.default_ng_master.save.assert_called_once_with()
    assert worker_node_group_obj.status == expected_failed
    assert worker_node_group_obj.status_reason == expected_reason
    worker_node_group_obj.save.assert_called_once_with()


def test_update_cluster_status_terminal_cni_error_runs_before_nodegroup_status(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    """Nodegroups must not flip to UPDATE_COMPLETE before terminal CNI check."""
    cluster_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.refresh = mocker.MagicMock()
    cluster_obj.default_ng_master.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.default_ng_master.save.reset_mock()
    worker_node_group_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    worker_node_group_obj.save.reset_mock()

    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = {
        "ready": False,
        "terminal_failure": True,
        "reason": "DowngradeRejected",
        "message": "ClusterCNI DowngradeRejected: 1.15.3 is older than 1.18.17",
    }
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value = mocker.Mock(obj={})
    # Even if KCP looks untouched/ready, update_cluster_control_plane_status must
    # not be called before failing the cluster and its nodegroups.
    cp_spy = mocker.spy(ubuntu_driver, "update_cluster_control_plane_status")
    ng_spy = mocker.spy(ubuntu_driver, "update_nodegroups_status")

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    cp_spy.assert_not_called()
    ng_spy.assert_not_called()
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED
    assert cluster_obj.default_ng_master.status == fields.ClusterStatus.UPDATE_FAILED
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_FAILED


def test_update_cluster_status_waits_when_capi_observed_generation_stale(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    capi_cluster = _ready_capi_cluster(mocker)
    capi_cluster.obj["metadata"] = {"generation": 3}
    capi_cluster.obj["status"]["observedGeneration"] = 2
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "terminal_failure": False,
            "upgrade_compatible": True,
            "reason": "Ready",
            "message": None,
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.save.assert_not_called()


def test_update_cluster_status_waits_when_v1beta2_topology_generation_stale(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    """ClusterReconciler can advance status.observedGeneration before ClusterTopologyReconciler."""
    capi_cluster = _ready_capi_cluster(mocker)
    capi_cluster.obj["metadata"] = {"generation": 3}
    capi_cluster.obj["status"]["observedGeneration"] = 3
    capi_cluster.obj["status"]["v1beta2"] = {
        "conditions": [
            {
                "type": "TopologyReconciled",
                "status": "True",
                "observedGeneration": 2,
            }
        ]
    }
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "terminal_failure": False,
            "upgrade_compatible": True,
            "reason": "Ready",
            "message": None,
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.save.assert_not_called()


def test_update_cluster_control_plane_status_waits_for_target_version(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    cluster_obj.labels = {"kube_tag": "v1.34.8"}
    cluster_obj.default_ng_master.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.default_ng_master.node_count = 1
    kcp = mocker.Mock(
        obj={
            "metadata": {"generation": 2},
            "spec": {"version": "v1.33.12"},
            "status": {
                "observedGeneration": 2,
                "version": "v1.33.12",
                "replicas": 1,
                "updatedReplicas": 1,
                "ready": True,
            },
        }
    )
    mocker.patch(
        "magnum_cluster_api.resources.get_kubeadm_control_plane", return_value=kcp
    )

    ng = ubuntu_driver.update_cluster_control_plane_status(context, cluster_obj)

    assert ng.status == fields.ClusterStatus.UPDATE_IN_PROGRESS


def test_update_cluster_status_ignores_unrelated_extension_hook_failure(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "TopologyReconcileFailed",
                "message": (
                    'failed to call extension handler "generate-patches.other-ext": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Ready",
            "message": "ClusterCNI Incompatible: calico v3.31.7 does not support Kubernetes 1.36.0",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS


def _utc_iso(seconds_ago: int) -> str:
    return (
        (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago))
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def test_update_cluster_status_fails_fast_on_before_cluster_upgrade_even_while_rolling(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    worker_node_group_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    worker_node_group_obj.save.reset_mock()
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "TopologyReconcileFailed",
                "lastTransitionTime": _utc_iso(60),
                "message": (
                    'failed to call extension handler "before-cluster-upgrade.capi-cni": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": False,
            "generation_current": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Upgrading",
            "message": "ClusterCNI Upgrading: upgrading calico from v3.29.7 to v3.32.4",
        },
        master_status=fields.ClusterStatus.UPDATE_IN_PROGRESS,
        worker_nodegroups=[worker_node_group_obj],
    )

    # First poll records the hook failure reason without failing immediately.
    ubuntu_driver.update_cluster_status(context, cluster_obj)
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    assert "before-cluster-upgrade.capi-cni" in cluster_obj.status_reason

    # Second consecutive poll after grace window confirms persistent failure.
    ubuntu_driver.update_cluster_status(context, cluster_obj)
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED
    assert "before-cluster-upgrade.capi-cni" in cluster_obj.status_reason
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_FAILED


def test_update_cluster_status_holds_recent_hook_failure_within_grace_window(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    """Recent hook failures within the grace window must stay UPDATE_IN_PROGRESS even across rapid polls."""
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "TopologyReconcileFailed",
                "lastTransitionTime": _utc_iso(5),
                "message": (
                    'failed to call extension handler "before-cluster-upgrade.capi-cni": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "generation_current": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Ready",
            "message": "ClusterCNI Incompatible: cilium 1.17.18 does not support Kubernetes 1.34.8",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)
    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    assert (
        cluster_obj.status_reason
        == "ClusterCNI Incompatible: cilium 1.17.18 does not support Kubernetes 1.34.8"
    )


def test_update_cluster_status_ignores_before_cluster_upgrade_when_cni_gen_stale(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    """Stale informer-cache hook failure while ClusterCNI generation is unobserved must not fail."""
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "TopologyReconcileFailed",
                "message": (
                    'failed to call extension handler "before-cluster-upgrade.capi-cni": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": False,
            "generation_current": False,
            "terminal_failure": False,
            "upgrade_compatible": None,
            "reason": "Pending",
            "message": "ClusterCNI Pending: waiting for CNI controller to reconcile",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS


def test_update_cluster_status_uses_v1beta2_topology_reconciled_fallback(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    worker_node_group_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    worker_node_group_obj.save.reset_mock()
    capi_cluster = _ready_capi_cluster(mocker)
    capi_cluster.obj["metadata"] = {"generation": 2}
    capi_cluster.obj["status"]["observedGeneration"] = 2
    capi_cluster.obj["status"]["v1beta2"] = {
        "conditions": [
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "ReconcileFailed",
                "observedGeneration": 2,
                "lastTransitionTime": _utc_iso(60),
                "message": (
                    'failed to call extension handler "before-cluster-upgrade.capi-cni": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ]
    }
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "generation_current": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Ready",
            "message": "ClusterCNI Incompatible: cilium 1.17.18 does not support Kubernetes 1.34.8",
        },
        master_status=fields.ClusterStatus.UPDATE_IN_PROGRESS,
        worker_nodegroups=[worker_node_group_obj],
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_FAILED


@pytest.mark.parametrize("labels", [{}, {"kube_tag": ""}, None])
def test_update_cluster_control_plane_status_allows_missing_kube_tag(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    labels,
):
    cluster_obj.labels = labels
    cluster_obj.default_ng_master.status = fields.ClusterStatus.CREATE_COMPLETE
    cluster_obj.default_ng_master.node_count = 1
    cluster_obj.default_ng_master.save.reset_mock()

    kcp = mocker.Mock(
        obj={
            "metadata": {"generation": 1},
            "spec": {"version": "v1.31.0"},
            "status": {
                "observedGeneration": 1,
                "version": "v1.31.0",
                "ready": True,
                "replicas": 1,
                "updatedReplicas": 1,
            },
        }
    )
    mocker.patch(
        "magnum_cluster_api.resources.get_kubeadm_control_plane", return_value=kcp
    )

    ng = ubuntu_driver.update_cluster_control_plane_status(context, cluster_obj)

    assert ng.status == fields.ClusterStatus.CREATE_COMPLETE
    ng.save.assert_called_once()


def test_update_cluster_control_plane_status_normalizes_leading_v_in_kube_tag(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    cluster_obj.labels = {"kube_tag": "1.34.8"}
    cluster_obj.default_ng_master.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.default_ng_master.node_count = 1
    kcp = mocker.Mock(
        obj={
            "metadata": {"generation": 2},
            "spec": {"version": "v1.34.8"},
            "status": {
                "observedGeneration": 2,
                "version": "v1.34.8",
                "replicas": 1,
                "updatedReplicas": 1,
                "ready": True,
            },
        }
    )
    mocker.patch(
        "magnum_cluster_api.resources.get_kubeadm_control_plane", return_value=kcp
    )

    ng = ubuntu_driver.update_cluster_control_plane_status(context, cluster_obj)

    assert ng.status == fields.ClusterStatus.UPDATE_COMPLETE


def test_cni_only_upgrade_holds_nodegroups_until_cni_ready_or_failed(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    """Two-poll CNI-only upgrade: poll 1 Pending must not flip nodegroups to COMPLETE before poll 2 fails."""
    cluster_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.refresh = mocker.MagicMock()
    cluster_obj.default_ng_master.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    cluster_obj.default_ng_master.save.reset_mock()
    worker_node_group_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    worker_node_group_obj.save.reset_mock()

    capi_cluster = _ready_capi_cluster(mocker)
    ubuntu_driver._kube_client = mocker.MagicMock()
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    mocker.patch(
        "magnum_cluster_api.resources.Cluster"
    ).return_value.get_or_none.return_value = capi_cluster
    cp_spy = mocker.spy(ubuntu_driver, "update_cluster_control_plane_status")
    ng_spy = mocker.spy(ubuntu_driver, "update_nodegroups_status")

    # Poll 1: CNI Pending/Upgrading
    ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = {
        "ready": False,
        "generation_current": False,
        "terminal_failure": False,
        "reason": "Pending",
        "message": "ClusterCNI Pending: waiting for CNI controller to reconcile",
    }
    ubuntu_driver.update_cluster_status(context, cluster_obj)

    cp_spy.assert_not_called()
    ng_spy.assert_not_called()
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    assert (
        cluster_obj.default_ng_master.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    )
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS

    # Poll 2: CNI hits terminal failure -> cluster AND all nodegroups fail cleanly
    ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = {
        "ready": False,
        "generation_current": True,
        "terminal_failure": True,
        "reason": "DowngradeRejected",
        "message": "ClusterCNI DowngradeRejected: 1.15.3 is older than 1.18.17",
    }
    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED
    assert cluster_obj.default_ng_master.status == fields.ClusterStatus.UPDATE_FAILED
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_FAILED


@pytest.mark.parametrize(
    "failed_status",
    [
        fields.ClusterStatus.CREATE_FAILED,
        fields.ClusterStatus.UPDATE_FAILED,
        fields.ClusterStatus.DELETE_IN_PROGRESS,
    ],
)
def test_update_cluster_control_plane_status_preserves_failed_and_deleting_master(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    failed_status,
):
    cluster_obj.labels = {"kube_tag": "v1.34.8"}
    cluster_obj.default_ng_master.status = failed_status
    cluster_obj.default_ng_master.status_reason = "ClusterCNI DowngradeRejected"
    cluster_obj.default_ng_master.save.reset_mock()
    get_kcp = mocker.patch("magnum_cluster_api.resources.get_kubeadm_control_plane")

    ng = ubuntu_driver.update_cluster_control_plane_status(context, cluster_obj)

    get_kcp.assert_not_called()
    assert ng.status == failed_status
    assert ng.status_reason == "ClusterCNI DowngradeRejected"
    ng.save.assert_not_called()


def test_fail_cluster_and_nodegroups_handles_deleting_nodegroup(mocker, cluster_obj):
    cluster_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    deleting_ng = mocker.Mock(status=fields.ClusterStatus.DELETE_IN_PROGRESS)

    driver.BaseDriver._fail_cluster_and_nodegroups(
        cluster_obj, [deleting_ng], "ClusterCNI UnknownVersion: bad"
    )

    assert deleting_ng.status == fields.ClusterStatus.DELETE_FAILED
    assert deleting_ng.status_reason == "ClusterCNI UnknownVersion: bad"
    deleting_ng.save.assert_called_once_with()
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED


def test_update_cluster_status_waits_on_chained_upgrade_hook_blocking(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    """During a chained upgrade, LifecycleHookBlocking + UpgradeCompatible=False is transient."""
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "LifecycleHookBlocking",
                "message": "BeforeControlPlaneUpgrade hook requested retry",
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Ready",
            "message": "ClusterCNI Incompatible: calico v3.31.7 does not support Kubernetes 1.36.0",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    assert "BeforeControlPlaneUpgrade hook requested retry" in cluster_obj.status_reason


def test_update_cluster_status_fails_fast_when_hook_rejects_incompatible_cni(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    worker_node_group_obj.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
    worker_node_group_obj.save.reset_mock()
    capi_cluster = _ready_capi_cluster(
        mocker,
        extra_conditions=[
            {
                "type": "TopologyReconciled",
                "status": "False",
                "reason": "TopologyReconcileFailed",
                "lastTransitionTime": _utc_iso(60),
                "message": (
                    'failed to call extension handler "before-cluster-upgrade.capi-cni": '
                    "got failure response, please check controller logs for errors"
                ),
            }
        ],
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": True,
            "generation_current": True,
            "terminal_failure": False,
            "upgrade_compatible": False,
            "reason": "Ready",
            "message": "ClusterCNI Incompatible: cilium 1.17.18 does not support Kubernetes 1.34.8",
        },
        master_status=fields.ClusterStatus.UPDATE_IN_PROGRESS,
        worker_nodegroups=[worker_node_group_obj],
    )

    expected_reason = (
        "ClusterCNI Incompatible: cilium 1.17.18 does not support Kubernetes 1.34.8"
    )
    ubuntu_driver.update_cluster_status(context, cluster_obj)
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
    assert cluster_obj.status_reason == expected_reason

    ubuntu_driver.update_cluster_status(context, cluster_obj)
    assert cluster_obj.status == fields.ClusterStatus.UPDATE_FAILED
    assert cluster_obj.status_reason == expected_reason
    assert cluster_obj.default_ng_master.status == fields.ClusterStatus.UPDATE_FAILED
    assert worker_node_group_obj.status == fields.ClusterStatus.UPDATE_FAILED


def test_update_cluster_status_surfaces_cni_reason_while_capi_pending(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    capi_cluster = mocker.Mock(
        obj={"status": {"conditions": []}},
        events=[],
        openstack_cluster=None,
    )
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.CREATE_IN_PROGRESS,
        capi_cluster,
        cni_status={
            "ready": False,
            "terminal_failure": False,
            "reason": "Installing",
            "message": "ClusterCNI Installing: installing calico v3.32.4",
        },
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.CREATE_IN_PROGRESS
    assert "ClusterCNI Installing: installing calico v3.32.4" in (
        cluster_obj.status_reason
    )


def test_update_cluster_status_allows_legacy_cluster_without_clustercni(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    capi_cluster = _ready_capi_cluster(mocker)
    _setup_status_poll(
        mocker,
        ubuntu_driver,
        cluster_obj,
        fields.ClusterStatus.UPDATE_IN_PROGRESS,
        capi_cluster,
        cni_status=None,
    )

    ubuntu_driver.update_cluster_status(context, cluster_obj)

    assert cluster_obj.status == fields.ClusterStatus.UPDATE_COMPLETE
    assert cluster_obj.status_reason is None


@pytest.mark.parametrize(
    "network_driver,tag_key,old_tpl_labels,cluster_labels,new_tpl_labels,expected_labels",
    [
        # New template sets explicit CNI pin
        (
            "cilium",
            "cilium_tag",
            {},
            {"kube_tag": "v1.33.12"},
            {"kube_tag": "v1.34.8", "cilium_tag": "1.19"},
            {"kube_tag": "v1.34.8", "cilium_tag": "1.19"},
        ),
        # Cluster inherited pin from old template; new auto-managed template drops it
        (
            "cilium",
            "cilium_tag",
            {"kube_tag": "v1.33.12", "cilium_tag": "v1.15.3"},
            {"kube_tag": "v1.33.12", "cilium_tag": "v1.15.3"},
            {"kube_tag": "v1.34.8"},
            {"kube_tag": "v1.34.8"},
        ),
        # Explicit cluster-level pin (absent on old template) survives auto-managed template
        (
            "cilium",
            "cilium_tag",
            {"kube_tag": "v1.33.12"},
            {"kube_tag": "v1.33.12", "cilium_tag": "1.18.17"},
            {"kube_tag": "v1.34.8"},
            {"kube_tag": "v1.34.8", "cilium_tag": "1.18.17"},
        ),
        # New template explicitly unpins with empty string
        (
            "calico",
            "calico_tag",
            {"kube_tag": "v1.33.12"},
            {"kube_tag": "v1.33.12", "calico_tag": "v3.31.7"},
            {"kube_tag": "v1.34.8", "calico_tag": ""},
            {"kube_tag": "v1.34.8"},
        ),
    ],
)
def test_upgrade_cluster_syncs_cni_labels(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    network_driver,
    tag_key,
    old_tpl_labels,
    cluster_labels,
    new_tpl_labels,
    expected_labels,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver=network_driver,
        labels=dict(old_tpl_labels),
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver=network_driver,
        labels=dict(new_tpl_labels),
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = dict(cluster_labels)
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.obj_reset_changes(recursive=True)
        ng.save.reset_mock()

    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver.rust_driver.reset_mock()
    mocker.patch("magnum_cluster_api.resources.apply_cluster_from_magnum_cluster")
    mocker.patch(
        "magnum_cluster_api.resources.Cluster.get_object", return_value={"spec": {}}
    )

    ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)

    assert cluster_obj.labels == expected_labels
    assert "labels" in cluster_obj.obj_what_changed()
    assert "cluster_template_id" in cluster_obj.obj_what_changed()
    assert "cluster_template" not in cluster_obj.obj_what_changed()
    assert cluster_obj.cluster_template.uuid == new_template.uuid
    for ng in cluster_obj.nodegroups:
        assert ng.labels["kube_tag"] == new_tpl_labels["kube_tag"]
        assert "labels" in ng.obj_what_changed()
        ng.save.assert_called_once()
    ubuntu_driver.rust_driver.upgrade_cluster.assert_called_once_with(
        cluster_obj, is_single_node=False, apply_cluster_class=False
    )


def test_upgrade_cluster_rejects_network_driver_change_before_mutating_nodegroups(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="calico",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        labels={"kube_tag": "v1.34.8"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.save.reset_mock()

    ubuntu_driver.rust_driver.reset_mock()

    with pytest.raises(magnum_exception.NotSupported):
        ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)

    assert cluster_obj.obj_what_changed() == set()
    ubuntu_driver.rust_driver.upgrade_cluster.assert_not_called()
    for ng in cluster_obj.nodegroups:
        ng.save.assert_not_called()


def test_upgrade_cluster_restores_cluster_fields_on_rust_driver_failure(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="cilium",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        labels={"kube_tag": "v1.34.8", "cilium_tag": "1.19"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = {"kube_tag": "v1.33.12"}
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.save.reset_mock()

    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    ubuntu_driver.rust_driver.preflight_cluster_cni_check.side_effect = magnum_cluster_api.CniValidationError(
        "ClusterCNI CRD (cni.vexxhost.com/v1alpha1) is not installed on the management cluster"
    )

    try:
        with pytest.raises(
            exceptions.ClusterCNIPreflightFailed,
            match="ClusterCNI CRD",
        ) as exc_info:
            ubuntu_driver.upgrade_cluster(
                context, cluster_obj, new_template, None, None
            )
    finally:
        ubuntu_driver.rust_driver.preflight_cluster_cni_check.side_effect = None

    assert isinstance(exc_info.value, magnum_exception.NotSupported)
    assert exc_info.value.code == 400
    assert str(exc_info.value).split(".", 1)[0] == "Cluster CNI preflight check failed"
    assert cluster_obj.cluster_template_id == old_template.uuid
    assert cluster_obj.cluster_template.uuid == old_template.uuid
    assert cluster_obj.labels == {"kube_tag": "v1.33.12"}
    assert cluster_obj.obj_what_changed() == set()
    ubuntu_driver.rust_driver.upgrade_cluster.assert_not_called()
    for ng in cluster_obj.nodegroups:
        ng.save.assert_not_called()


def test_resize_cluster_allows_legacy_custom_cni_tag(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mock_update_ng = mocker.patch.object(drv, "_update_nodegroup")

    cluster = mocker.Mock()
    cluster.uuid = "cluster-uuid"
    cluster.stack_id = "kube-legacy"
    cluster.cluster_template.network_driver = "cilium"
    cluster.labels = {"kube_tag": "v1.31.0", "cilium_tag": "v1.15.3-custom"}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None
    ng = mocker.Mock()

    ctx = mocker.Mock()
    drv.resize_cluster(ctx, cluster, mocker.Mock(), 2, [], nodegroup=ng)

    drv.rust_driver.clear_empty_failure_domains.assert_called_once_with("kube-legacy")
    mock_update_ng.assert_called_once_with(ctx, cluster, ng)


def test_upgrade_cluster_aborts_before_rust_upgrade_on_get_object_error(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="cilium",
        image_id="old-image",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        image_id="new-image",
        labels={"kube_tag": "v1.34.8", "cilium_tag": "1.19"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = {"kube_tag": "v1.33.12"}
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.status = fields.ClusterStatus.CREATE_COMPLETE
        ng.image_id = "old-image"
        ng.labels = {"kube_tag": "v1.33.12"}
        ng.obj_reset_changes(recursive=True)
        ng.save.reset_mock()

    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    mocker.patch(
        "magnum_cluster_api.resources.Cluster.get_object",
        side_effect=RuntimeError("immutable field violation"),
    )

    with pytest.raises(RuntimeError, match="immutable field violation"):
        ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)

    ubuntu_driver.rust_driver.upgrade_cluster.assert_not_called()
    assert cluster_obj.cluster_template_id == old_template.uuid
    assert cluster_obj.labels == {"kube_tag": "v1.33.12"}
    assert cluster_obj.obj_what_changed() == set()
    for ng in cluster_obj.nodegroups:
        assert ng.status == fields.ClusterStatus.CREATE_COMPLETE
        assert ng.image_id == "old-image"
        assert ng.labels == {"kube_tag": "v1.33.12"}


def test_upgrade_cluster_restores_cluster_and_nodegroups_on_kube_update_failure(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="cilium",
        image_id="old-image",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        image_id="new-image",
        labels={"kube_tag": "v1.34.8", "cilium_tag": "1.19"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = {"kube_tag": "v1.33.12"}
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.status = fields.ClusterStatus.CREATE_COMPLETE
        ng.image_id = "old-image"
        ng.labels = {"kube_tag": "v1.33.12"}
        ng.obj_reset_changes(recursive=True)
        ng.save.reset_mock()

    ubuntu_driver._kube_client = mocker.MagicMock()
    # Dry-run succeeds, final live update_cluster fails -> ClusterCNI must roll back.
    ubuntu_driver._kube_client.update_cluster.side_effect = [
        None,
        RuntimeError("apiserver 500"),
    ]
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    ubuntu_driver.rust_driver.snapshot_cluster_cni.return_value = '{"type":"cilium"}'
    mocker.patch("magnum_cluster_api.resources.apply_cluster_from_magnum_cluster")
    mocker.patch(
        "magnum_cluster_api.resources.Cluster.get_object", return_value={"spec": {}}
    )

    with pytest.raises(RuntimeError, match="apiserver 500"):
        ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)

    ubuntu_driver.rust_driver.restore_cluster_cni.assert_called_once_with(
        "kube-abcde", '{"type":"cilium"}'
    )
    assert cluster_obj.cluster_template_id == old_template.uuid
    assert cluster_obj.cluster_template.uuid == old_template.uuid
    assert cluster_obj.labels == {"kube_tag": "v1.33.12"}
    assert cluster_obj.obj_what_changed() == set()
    for ng in cluster_obj.nodegroups:
        assert ng.status == fields.ClusterStatus.CREATE_COMPLETE
        assert ng.image_id == "old-image"
        assert ng.labels == {"kube_tag": "v1.33.12"}
        assert ng.save.call_count == 2


def test_upgrade_cluster_aborts_before_rust_upgrade_on_dry_run_webhook_failure(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="cilium",
        image_id="old-image",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        image_id="new-image",
        labels={"kube_tag": "v1.35.5"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = {"kube_tag": "v1.33.12"}
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.status = fields.ClusterStatus.CREATE_COMPLETE
        ng.image_id = "old-image"
        ng.labels = {"kube_tag": "v1.33.12"}
        ng.obj_reset_changes(recursive=True)
        ng.save.reset_mock()

    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver._kube_client.update_cluster.side_effect = RuntimeError(
        "webhook rejected version jump"
    )
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    mocker.patch(
        "magnum_cluster_api.resources.Cluster.get_object", return_value={"spec": {}}
    )

    with pytest.raises(RuntimeError, match="webhook rejected version jump"):
        ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)

    ubuntu_driver.rust_driver.upgrade_cluster.assert_not_called()
    ubuntu_driver.rust_driver.restore_cluster_cni.assert_not_called()
    assert cluster_obj.cluster_template_id == old_template.uuid
    assert cluster_obj.obj_what_changed() == set()


def test_upgrade_cluster_applies_cluster_class_before_dry_run_and_rolls_back_cni_on_upgrade_error(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
):
    old_template = utils.get_test_cluster_template(
        context,
        network_driver="cilium",
        image_id="old-image",
        labels={"kube_tag": "v1.33.12"},
    )
    new_template = utils.get_test_cluster_template(
        context,
        uuid=uuidutils.generate_uuid(),
        network_driver="cilium",
        image_id="new-image",
        labels={"kube_tag": "v1.34.8"},
    )
    cluster_obj.cluster_template = old_template
    cluster_obj.cluster_template_id = old_template.uuid
    cluster_obj.labels = {"kube_tag": "v1.33.12"}
    cluster_obj.stack_id = "kube-abcde"
    cluster_obj.obj_reset_changes(recursive=True)
    for ng in cluster_obj.nodegroups:
        ng.status = fields.ClusterStatus.CREATE_COMPLETE
        ng.image_id = "old-image"
        ng.labels = {"kube_tag": "v1.33.12"}
        ng.obj_reset_changes(recursive=True)
        ng.save.reset_mock()

    call_order = []
    ubuntu_driver._kube_client = mocker.MagicMock()
    ubuntu_driver._kube_client.update_cluster.side_effect = (
        lambda _ns, _name, _obj, dry_run=False: call_order.append(
            "update_cluster(dry_run)" if dry_run else "update_cluster(live)"
        )
    )
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    ubuntu_driver.rust_driver.preflight_cluster_cni_check.side_effect = (
        lambda *_a, **_kw: call_order.append("preflight_cni")
    )
    ubuntu_driver.rust_driver.apply_cluster_class.side_effect = (
        lambda *_a, **_kw: call_order.append("apply_cluster_class")
    )
    ubuntu_driver.rust_driver.snapshot_cluster_cni.side_effect = lambda *_a, **_kw: (
        call_order.append("snapshot_cni"),
        '{"type":"cilium"}',
    )[1]
    ubuntu_driver.rust_driver.upgrade_cluster.side_effect = (
        lambda *_a, **_kw: call_order.append("rust_upgrade")
    )
    mocker.patch(
        "magnum_cluster_api.resources.apply_cluster_from_magnum_cluster",
        side_effect=lambda *_a, **_kw: call_order.append("apply_secrets"),
    )
    mocker.patch(
        "magnum_cluster_api.resources.Cluster.get_object", return_value={"spec": {}}
    )

    try:
        ubuntu_driver.upgrade_cluster(context, cluster_obj, new_template, None, None)
        assert call_order == [
            "preflight_cni",
            "apply_cluster_class",
            "update_cluster(dry_run)",
            "apply_secrets",
            "snapshot_cni",
            "rust_upgrade",
            "update_cluster(live)",
        ]

        # Ambiguous timeout during rust_driver.upgrade_cluster must still roll back CNI.
        ubuntu_driver.rust_driver.restore_cluster_cni.reset_mock()
        ubuntu_driver.rust_driver.upgrade_cluster.side_effect = RuntimeError(
            "response timeout after write"
        )
        with pytest.raises(RuntimeError, match="response timeout after write"):
            ubuntu_driver.upgrade_cluster(
                context, cluster_obj, new_template, None, None
            )
        ubuntu_driver.rust_driver.restore_cluster_cni.assert_called_once_with(
            "kube-abcde", '{"type":"cilium"}'
        )
    finally:
        ubuntu_driver.rust_driver.reset_mock(side_effect=True)
        ubuntu_driver.rust_driver.get_cluster_cni_status.return_value = None


def test_reconcile_cni_node_sizing_tracks_cilium_scale_changes(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    cluster_obj.cluster_template = utils.get_test_cluster_template(
        context, network_driver="cilium"
    )
    ubuntu_driver.rust_driver.reset_mock()

    # Scaling worker down to 0 leaves 1 master node -> is_single_node=True
    worker_node_group_obj.node_count = 0
    ubuntu_driver._reconcile_cni_node_sizing(
        cluster_obj, updated_nodegroup=worker_node_group_obj
    )
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
        cluster_obj.stack_id, is_single_node=True
    )

    # Legacy Cilium cluster lacking kube_tag still reconciles via stack_id
    ubuntu_driver.rust_driver.reset_mock()
    cluster_obj.labels = {}
    ubuntu_driver._reconcile_cni_node_sizing(
        cluster_obj, updated_nodegroup=worker_node_group_obj
    )
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
        cluster_obj.stack_id, is_single_node=True
    )

    # Missing stack_id skips CNI node sizing reconciliation
    ubuntu_driver.rust_driver.reset_mock()
    orig_stack_id = cluster_obj.stack_id
    cluster_obj.stack_id = None
    ubuntu_driver._reconcile_cni_node_sizing(
        cluster_obj, updated_nodegroup=worker_node_group_obj
    )
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_not_called()
    cluster_obj.stack_id = orig_stack_id

    # Calico clusters skip CNI node sizing reconciliation entirely
    ubuntu_driver.rust_driver.reset_mock()
    cluster_obj.cluster_template = utils.get_test_cluster_template(
        context, network_driver="calico"
    )
    ubuntu_driver._reconcile_cni_node_sizing(
        cluster_obj, updated_nodegroup=worker_node_group_obj
    )
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_not_called()


def test_update_nodegroup_reconciles_cni_before_patch_on_scale_down_and_after_on_scale_up(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    cluster_obj.cluster_template = utils.get_test_cluster_template(
        context, network_driver="cilium"
    )
    worker_node_group_obj.node_count = 0
    worker_node_group_obj.save.reset_mock()
    cluster_obj.save.reset_mock()

    call_order = []
    worker_node_group_obj.save.side_effect = lambda: call_order.append("ng.save")
    cluster_obj.save.side_effect = lambda: call_order.append("cluster.save")
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.side_effect = (
        lambda *_a, **_kw: call_order.append("reconcile_cni")
    )

    cluster_resource = mocker.MagicMock()
    cluster_resource.get_machine_deployment_spec.return_value = {"replicas": 1}
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster",
        return_value=cluster_resource,
    )
    mocker.patch("magnum_cluster_api.utils.validate_nodegroup")
    mocker.patch("magnum_cluster_api.utils.ensure_worker_server_group")
    mocker.patch(
        "magnum_cluster_api.resources.mutate_machine_deployment",
        return_value={"replicas": 0},
    )
    mocker.patch(
        "magnum_cluster_api.utils.kube_apply_patch",
        side_effect=lambda *_a, **_kw: call_order.append("kube_apply_patch"),
    )

    try:
        # Scale down to 1 total node: reconcile CNI BEFORE patching CAPI Cluster
        ubuntu_driver._update_nodegroup(context, cluster_obj, worker_node_group_obj)
        assert call_order == [
            "reconcile_cni",
            "kube_apply_patch",
            "ng.save",
            "cluster.save",
        ]
        ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
            cluster_obj.stack_id, is_single_node=True
        )

        # Scale up to 2+ nodes: patch & save BEFORE best-effort CNI reconcile
        call_order.clear()
        ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.reset_mock()
        worker_node_group_obj.node_count = 2
        ubuntu_driver._update_nodegroup(context, cluster_obj, worker_node_group_obj)
        assert call_order == [
            "kube_apply_patch",
            "ng.save",
            "cluster.save",
            "reconcile_cni",
        ]
        ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
            cluster_obj.stack_id, is_single_node=False
        )
    finally:
        ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.side_effect = None
        worker_node_group_obj.save.side_effect = None
        cluster_obj.save.side_effect = None


def test_create_and_delete_nodegroup_reconcile_cilium_node_sizing(
    mocker,
    context,
    mock_rust_driver,
    ubuntu_driver,
    cluster_obj,
    worker_node_group_obj,
):
    cluster_obj.cluster_template = utils.get_test_cluster_template(
        context, network_driver="cilium"
    )
    ubuntu_driver.rust_driver.reset_mock(side_effect=True)

    cluster_resource = mocker.MagicMock()
    cluster_resource.obj = {
        "spec": {
            "topology": {
                "workers": {"machineDeployments": [{"name": "default-worker"}]}
            }
        }
    }
    cluster_resource.get_machine_deployment_index.return_value = 0
    mocker.patch(
        "magnum_cluster_api.objects.Cluster.for_magnum_cluster",
        return_value=cluster_resource,
    )
    mocker.patch("magnum_cluster_api.utils.validate_nodegroup")
    mocker.patch("magnum_cluster_api.utils.ensure_worker_server_group")
    mocker.patch(
        "magnum_cluster_api.resources.mutate_machine_deployment",
        return_value={"name": "extra-worker"},
    )
    mocker.patch("magnum_cluster_api.utils.kube_apply_patch")

    # create_nodegroup -> multi-node (best-effort)
    extra_ng = utils.get_test_nodegroup(
        context, name="extra-worker", role="worker", node_count=1
    )
    ubuntu_driver.create_nodegroup(context, cluster_obj, extra_ng)
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
        cluster_obj.stack_id, is_single_node=False
    )

    # delete_nodegroup leaving only 1 master -> is_single_node=True
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.reset_mock()
    ubuntu_driver.delete_nodegroup(context, cluster_obj, worker_node_group_obj)
    ubuntu_driver.rust_driver.reconcile_existing_cluster_cni.assert_called_once_with(
        cluster_obj.stack_id, is_single_node=True
    )


def test_is_single_node_excludes_deleting_nodegroups(mocker):
    master = mocker.Mock(node_count=1, status=fields.ClusterStatus.CREATE_COMPLETE)
    deleting_worker = mocker.Mock(
        node_count=2, status=fields.ClusterStatus.DELETE_IN_PROGRESS
    )
    active_worker = mocker.Mock(
        node_count=1, status=fields.ClusterStatus.CREATE_COMPLETE
    )
    zero_worker = mocker.Mock(node_count=0, status=fields.ClusterStatus.CREATE_COMPLETE)

    assert driver.BaseDriver._is_single_node([master, deleting_worker]) is True
    assert driver.BaseDriver._is_single_node([master, zero_worker]) is True
    assert driver.BaseDriver._is_single_node([master, active_worker]) is False


@pytest.mark.parametrize(
    "auto_scaling_enabled", [True, False], ids=lambda x: f"auto_scaling_enabled={x}"
)
@pytest.mark.parametrize(
    "auto_healing_enabled", [True, False], ids=lambda x: f"auto_healing_enabled={x}"
)
class TestDriver:
    @pytest.fixture(autouse=True)
    def setup(
        self,
        context,
        mocker,
        auto_scaling_enabled,
        auto_healing_enabled,
        cluster_obj,
    ):
        self.cluster = cluster_obj

        if auto_scaling_enabled is not None:
            self.cluster.labels["auto_scaling_enabled"] = str(auto_scaling_enabled)

        if auto_healing_enabled is not None:
            self.cluster.labels["auto_healing_enabled"] = str(auto_healing_enabled)

        self.node_group = utils.get_test_nodegroup(
            context, labels={}, name="default-worker"
        )
        if auto_scaling_enabled is not None:
            self.node_group.min_node_count = 1
            self.node_group.max_node_count = 3
        self.node_group.save = mocker.MagicMock()

        self.server_side_apply_matcher = matchers.query_param_matcher(
            {
                "fieldManager": "atmosphere-operator",
                "force": "True",
            }
        )

        mocker.patch(
            "magnum_cluster_api.utils.lookup_flavor",
            return_value=sdk_flavor.Flavor(
                name="fake-flavor", disk=10, ram=1024, vcpus=1
            ),
        )

        mocker.patch(
            "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type",
            return_value="nvme",
        )

        mocker.patch(
            "magnum_cluster_api.utils.lookup_image",
            return_value={"id": uuidutils.generate_uuid()},
        )

    def _assert_node_group_status(self, expected_status):
        assert self.node_group.status == expected_status
        self.node_group.save.assert_called_once()

        assert self.cluster.status == fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.cluster.save.assert_called_once()

    def _response_for_cluster_with_machine_deployments(
        self, *machine_deployments, method: str = responses.GET
    ):
        obj = {
            "metadata": {
                "name": self.cluster.stack_id,
                "namespace": "magnum-system",
                "managedFields": None,
            },
            "spec": {
                "topology": {
                    "workers": {
                        "machineDeployments": list(machine_deployments),
                    }
                }
            },
        }

        match = []
        if method == responses.PATCH:
            match.append(self.server_side_apply_matcher)
            match.append(matchers.json_params_matcher(obj))

        return responses.Response(
            method,
            re.compile(
                f"http://localhost/apis/{objects.Cluster.version}/namespaces/magnum-system/{objects.Cluster.endpoint}/\\w"  # noqa
            ),
            json=obj,
            match=match,
        )

    def _response_for_machine_deployment_spec(
        self, machine_deployment_spec=None, deleted=False
    ):
        json = {"items": []}

        if machine_deployment_spec and not deleted:
            json["items"].append(
                {
                    "metadata": {
                        "name": machine_deployment_spec["name"],
                        "namespace": "magnum-system",
                    },
                    "spec": {
                        "replicas": machine_deployment_spec["replicas"],
                        "template": {
                            "metadata": machine_deployment_spec["metadata"],
                        },
                    },
                }
            )

        return responses.Response(
            responses.GET,
            "http://localhost/apis/%s/namespaces/%s/%s"
            % (
                objects.MachineDeployment.version,
                "magnum-system",
                objects.MachineDeployment.endpoint,
            ),
            match=[
                matchers.query_param_matcher(
                    {
                        "labelSelector": "cluster.x-k8s.io/cluster-name=%s,topology.cluster.x-k8s.io/deployment-name=%s"
                        % (self.cluster.stack_id, machine_deployment_spec["name"])
                    }
                ),
            ],
            json=json,
        )

    def _response_for_openstack_machines(self, deployment_name, machine_specs=None):
        """Helper method to create a mock response for OpenStackMachine API calls."""
        json = {"items": []}

        if machine_specs:
            for spec in machine_specs:
                json["items"].append(
                    {
                        "metadata": {
                            "name": spec.get("name", "test-machine"),
                            "namespace": "magnum-system",
                        },
                        "spec": {
                            "image": {"id": spec.get("image_id", "test-image-id")},
                            "flavor": spec.get("flavor", "test-flavor"),
                        },
                    }
                )

        return responses.Response(
            responses.GET,
            "http://localhost/apis/%s/namespaces/%s/%s"
            % (
                objects.OpenStackMachine.version,
                "magnum-system",
                objects.OpenStackMachine.endpoint,
            ),
            match=[
                matchers.query_param_matcher(
                    {
                        "labelSelector": "cluster.x-k8s.io/cluster-name=%s,topology.cluster.x-k8s.io/deployment-name=%s"
                        % (self.cluster.stack_id, deployment_name)
                    }
                ),
            ],
            json=json,
        )

    def _prepare_upgrade(self, context, ubuntu_driver, cluster_template, mocker):
        """
        Set up a cluster on `cluster_template` whose default node groups inherit
        its flavors, plus a custom worker pool with an explicit flavor override.
        """
        cluster_template.master_flavor_id = "old-control-plane-flavor"
        cluster_template.flavor_id = "old-worker-flavor"

        self.cluster.cluster_template_id = cluster_template.uuid
        self.cluster.master_flavor_id = cluster_template.master_flavor_id
        self.cluster.flavor_id = cluster_template.flavor_id

        control_plane, default_worker = self.cluster.nodegroups
        control_plane.uuid = uuidutils.generate_uuid()
        control_plane.flavor_id = cluster_template.master_flavor_id
        default_worker.uuid = uuidutils.generate_uuid()
        default_worker.flavor_id = cluster_template.flavor_id

        custom_worker = utils.get_test_nodegroup(
            context,
            uuid=uuidutils.generate_uuid(),
            name="gpu-worker",
            role="worker",
            node_count=1,
            flavor_id="gpu-flavor",
            image_id=cluster_template.image_id,
            labels=dict(cluster_template.labels),
            status=fields.ClusterStatus.CREATE_COMPLETE,
        )
        custom_worker.save = mocker.MagicMock()
        mocker.patch(
            "magnum.objects.NodeGroup.list",
            return_value=[control_plane, default_worker, custom_worker],
        )

        mocker.patch("magnum_cluster_api.resources.apply_cluster_from_magnum_cluster")
        mocker.patch(
            "magnum_cluster_api.utils.lookup_flavor",
            side_effect=lambda _osc, flavor_id: sdk_flavor.Flavor(
                name=f"flavor-{flavor_id}", disk=10, ram=1024, vcpus=1
            ),
        )
        mocker.patch(
            "magnum_cluster_api.utils.ensure_worker_server_group",
            return_value="worker-server-group",
        )
        mocker.patch(
            "magnum_cluster_api.utils.ensure_controlplane_server_group",
            return_value="control-plane-server-group",
        )
        ubuntu_driver._kube_client = mocker.MagicMock()

        return control_plane, default_worker, custom_worker

    def _new_cluster_template(self, context, cluster_template, mocker, **kwargs):
        new_cluster_template = utils.get_test_cluster_template(
            context,
            uuid=uuidutils.generate_uuid(),
            image_id=cluster_template.image_id,
            master_lb_enabled=True,
            external_network_id=cluster_template.external_network_id,
            dns_nameserver="8.8.8.8",
            cluster_distro="ubuntu",
            network_driver="calico",
            labels=dict(cluster_template.labels),
            **kwargs,
        )
        cluster_templates = {
            cluster_template.uuid: cluster_template,
            new_cluster_template.uuid: new_cluster_template,
        }
        mocker.patch(
            "magnum.objects.ClusterTemplate.get_by_uuid",
            side_effect=lambda _ctx, uuid: cluster_templates[uuid],
        )
        return new_cluster_template

    def _topology_flavors(self, ubuntu_driver):
        cluster_object = ubuntu_driver.kube_client.update_cluster.call_args.args[2]
        topology = cluster_object["spec"]["topology"]
        variables = {v["name"]: v["value"] for v in topology["variables"]}
        worker_flavors = {
            md["name"]: next(
                v["value"]
                for v in md["variables"]["overrides"]
                if v["name"] == "flavor"
            )
            for md in topology["workers"]["machineDeployments"]
        }
        return variables["controlPlaneFlavor"], worker_flavors

    def test_upgrade_cluster_updates_inherited_flavors_and_preserves_overrides(
        self,
        context,
        requests_mock,
        mock_rust_driver,
        mock_osc,
        ubuntu_driver,
        cluster_template,
        mocker,
    ):
        control_plane, default_worker, custom_worker = self._prepare_upgrade(
            context, ubuntu_driver, cluster_template, mocker
        )
        new_cluster_template = self._new_cluster_template(
            context,
            cluster_template,
            mocker,
            master_flavor_id="new-control-plane-flavor",
            flavor_id="new-worker-flavor",
        )

        ubuntu_driver.upgrade_cluster(
            context, self.cluster, new_cluster_template, None, None
        )

        assert self.cluster.cluster_template_id == new_cluster_template.uuid
        assert self.cluster.master_flavor_id == "new-control-plane-flavor"
        assert self.cluster.flavor_id == "new-worker-flavor"
        assert control_plane.flavor_id == "new-control-plane-flavor"
        assert default_worker.flavor_id == "new-worker-flavor"
        assert custom_worker.flavor_id == "gpu-flavor"

        control_plane_flavor, worker_flavors = self._topology_flavors(ubuntu_driver)
        assert control_plane_flavor == "flavor-new-control-plane-flavor"
        assert worker_flavors == {
            default_worker.name: "flavor-new-worker-flavor",
            custom_worker.name: "flavor-gpu-flavor",
        }

    def test_upgrade_cluster_to_same_template_preserves_flavor_overrides(
        self,
        context,
        requests_mock,
        mock_rust_driver,
        mock_osc,
        ubuntu_driver,
        cluster_template,
        mocker,
    ):
        control_plane, default_worker, custom_worker = self._prepare_upgrade(
            context, ubuntu_driver, cluster_template, mocker
        )
        self.cluster.master_flavor_id = "override-control-plane-flavor"
        self.cluster.flavor_id = "override-worker-flavor"
        control_plane.flavor_id = "override-control-plane-flavor"
        default_worker.flavor_id = "override-worker-flavor"

        ubuntu_driver.upgrade_cluster(
            context, self.cluster, cluster_template, None, None
        )

        assert self.cluster.master_flavor_id == "override-control-plane-flavor"
        assert self.cluster.flavor_id == "override-worker-flavor"
        assert control_plane.flavor_id == "override-control-plane-flavor"
        assert default_worker.flavor_id == "override-worker-flavor"
        assert custom_worker.flavor_id == "gpu-flavor"

        control_plane_flavor, worker_flavors = self._topology_flavors(ubuntu_driver)
        assert control_plane_flavor == "flavor-override-control-plane-flavor"
        assert worker_flavors == {
            default_worker.name: "flavor-override-worker-flavor",
            custom_worker.name: "flavor-gpu-flavor",
        }

    @pytest.mark.parametrize(
        "omitted_field", ["master_flavor_id", "flavor_id"], ids=lambda f: f"omit-{f}"
    )
    def test_upgrade_cluster_keeps_flavor_omitted_by_target_template(
        self,
        context,
        requests_mock,
        mock_rust_driver,
        mock_osc,
        ubuntu_driver,
        cluster_template,
        mocker,
        omitted_field,
    ):
        control_plane, default_worker, _ = self._prepare_upgrade(
            context, ubuntu_driver, cluster_template, mocker
        )
        new_flavors = {
            "master_flavor_id": "new-control-plane-flavor",
            "flavor_id": "new-worker-flavor",
        }
        new_flavors[omitted_field] = None
        new_cluster_template = self._new_cluster_template(
            context, cluster_template, mocker, **new_flavors
        )

        ubuntu_driver.upgrade_cluster(
            context, self.cluster, new_cluster_template, None, None
        )

        expected_master = new_flavors["master_flavor_id"] or "old-control-plane-flavor"
        expected_worker = new_flavors["flavor_id"] or "old-worker-flavor"
        assert self.cluster.master_flavor_id == expected_master
        assert self.cluster.flavor_id == expected_worker
        assert control_plane.flavor_id == expected_master
        assert default_worker.flavor_id == expected_worker

        control_plane_flavor, worker_flavors = self._topology_flavors(ubuntu_driver)
        assert control_plane_flavor == f"flavor-{expected_master}"
        assert worker_flavors[default_worker.name] == f"flavor-{expected_worker}"

    def test_upgrade_cluster_restores_flavors_when_topology_is_rejected(
        self,
        context,
        requests_mock,
        mock_rust_driver,
        mock_osc,
        ubuntu_driver,
        cluster_template,
        mocker,
    ):
        control_plane, default_worker, custom_worker = self._prepare_upgrade(
            context, ubuntu_driver, cluster_template, mocker
        )
        new_cluster_template = self._new_cluster_template(
            context,
            cluster_template,
            mocker,
            master_flavor_id="new-control-plane-flavor",
            flavor_id="new-worker-flavor",
        )
        ubuntu_driver.kube_client.update_cluster.side_effect = RuntimeError(
            "admission webhook denied the request"
        )
        control_plane.save.reset_mock()
        default_worker.save.reset_mock()
        custom_worker.save.reset_mock()

        with pytest.raises(RuntimeError, match="admission webhook denied"):
            ubuntu_driver.upgrade_cluster(
                context, self.cluster, new_cluster_template, None, None
            )

        assert self.cluster.cluster_template_id == cluster_template.uuid
        assert self.cluster.master_flavor_id == "old-control-plane-flavor"
        assert self.cluster.flavor_id == "old-worker-flavor"
        assert control_plane.flavor_id == "old-control-plane-flavor"
        assert default_worker.flavor_id == "old-worker-flavor"
        assert custom_worker.flavor_id == "gpu-flavor"
        # Every mutated node group is saved again with its previous values.
        assert control_plane.save.call_count == 2
        assert default_worker.save.call_count == 2
        assert custom_worker.save.call_count == 2
        assert not {"master_flavor_id", "flavor_id"} & self.cluster.obj_what_changed()

    def test_create_cluster(
        self,
        requests_mock,
        context,
        ubuntu_driver,
        mock_validate_cluster,
        mock_osc,
        mock_certificates,
        mock_get_server_group,
        mock_rust_driver,
    ):
        ubuntu_driver._kube_client = mock.MagicMock()

        with requests_mock as rsps:
            rsps.add(
                responses.GET,
                re.compile(
                    f"http://localhost/apis/{objects.Cluster.version}/namespaces/magnum-system/{objects.Cluster.endpoint}/\\w+"  # noqa
                ),
                status=404,
            )
            rsps.add(
                responses.GET,
                re.compile(
                    f"http://localhost/api/{pykube.Secret.version}/namespaces/magnum-system/\\w"
                ),
                json={
                    "data": {
                        "clouds.yaml": base64.encode_as_text(
                            jsonutils.dumps(
                                {
                                    "clouds": {
                                        "default": {
                                            "region_name": "RegionOne",
                                            "verify": True,
                                            "auth": {
                                                "application_credential_id": "fake_application_credential_id",
                                                "application_credential_secret": "fake_application_credential_secret",
                                            },
                                        }
                                    }
                                }
                            )
                        ),
                    }
                },
            )

            ubuntu_driver.create_cluster(context, self.cluster, 60)

            assert ubuntu_driver._kube_client.create_or_update.call_args_list == [
                mock.call(
                    resources.CloudConfigSecret(
                        context,
                        ubuntu_driver._kube_client,
                        self.cluster,
                        "RegionOne",
                        openstack.identity.v3.application_credential.ApplicationCredential(
                            id="fake_id", secret="fake_secret"
                        ),
                    ).get_resource()
                ),
                mock.call(
                    resources.ApiCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.EtcdCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.FrontProxyCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.ServiceAccountCertificateAuthoritySecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.LegacyClusterResourcesSecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.CloudProviderClusterResourcesSecret(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                    ).get_resource()
                ),
                mock.call(
                    resources.Cluster(
                        context,
                        ubuntu_driver._kube_client,
                        ubuntu_driver.k8s_api,
                        self.cluster,
                        rust_driver=ubuntu_driver.rust_driver,
                    ).get_resource()
                ),
            ]

        assert self.cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS
        self.cluster.save.assert_called_once()
        ubuntu_driver.rust_driver.create_cluster.assert_called_with(
            self.cluster, is_single_node=False
        )

    def setup_node_group_tests(self, rsps, before, after=None):
        rsps.add(
            self._response_for_cluster_with_machine_deployments(*before),
        )
        if after:
            rsps.add(
                self._response_for_cluster_with_machine_deployments(
                    *after,
                    method=responses.PATCH,
                )
            )

    @pytest.fixture
    def clear_empty_failure_domains(self, mock_rust_driver):
        clear_empty_failure_domains = (
            mock_rust_driver.return_value.clear_empty_failure_domains
        )
        clear_empty_failure_domains.reset_mock()
        return clear_empty_failure_domains

    def test_create_nodegroup(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.CREATE_IN_PROGRESS

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[],
                after=[
                    resources.mutate_machine_deployment(
                        context,
                        self.cluster,
                        self.node_group,
                    ),
                ],
            )

            ubuntu_driver.create_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)

    def test_update_nodegroup(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": self.node_group.name,
                    }
                ],
                after=[
                    resources.mutate_machine_deployment(
                        context,
                        self.cluster,
                        self.node_group,
                        {
                            "name": self.node_group.name,
                        },
                    ),
                ],
            )

            ubuntu_driver.update_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)
        self._assert_node_group_status(fields.ClusterStatus.UPDATE_IN_PROGRESS)

    def test_update_nodegroup_with_multiple_node_groups(
        self, context, ubuntu_driver, requests_mock
    ):
        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    {
                        "name": self.node_group.name,
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
                after=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    resources.mutate_machine_deployment(
                        context,
                        self.cluster,
                        self.node_group,
                        {
                            "name": self.node_group.name,
                        },
                    ),
                ],
            )

            ubuntu_driver.update_nodegroup(context, self.cluster, self.node_group)

        self._assert_node_group_status(fields.ClusterStatus.UPDATE_IN_PROGRESS)

    def test_delete_nodegroup_with_multiple_node_groups(
        self, context, clear_empty_failure_domains, ubuntu_driver, requests_mock
    ):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.DELETE_IN_PROGRESS

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                    {
                        "name": self.node_group.name,
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
                after=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    },
                ],
            )

            ubuntu_driver.delete_nodegroup(context, self.cluster, self.node_group)

        clear_empty_failure_domains.assert_called_once_with(self.cluster.stack_id)
        assert self.node_group.status == fields.ClusterStatus.DELETE_IN_PROGRESS
        self.node_group.save.assert_called_once()

    def test_delete_missing_nodegroup(self, context, ubuntu_driver, requests_mock):
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS

        with requests_mock as rsps:
            self.setup_node_group_tests(
                rsps,
                before=[
                    {
                        "name": "unrelated-machine-deployment",
                        "replicas": 1,
                        "metadata": {
                            "annotations": {},
                        },
                    }
                ],
            )

            with pytest.raises(exc.HTTPNotFound):
                ubuntu_driver.delete_nodegroup(context, self.cluster, self.node_group)

    def test_update_nodegroups_status_delete_complete(
        self, context, ubuntu_driver, requests_mock
    ):
        """Test that nodegroups in DELETE_COMPLETE status are properly destroyed."""
        self.cluster.status = fields.ClusterStatus.UPDATE_IN_PROGRESS
        self.node_group.status = fields.ClusterStatus.DELETE_COMPLETE
        self.node_group.is_default = False
        self.node_group.destroy = mock.MagicMock()

        with mock.patch(
            "magnum.objects.NodeGroup.list", return_value=[self.node_group]
        ):
            with requests_mock as rsps:
                rsps.add(
                    self._response_for_cluster_with_machine_deployments(
                        {
                            "name": self.node_group.name,
                            "replicas": 1,
                            "metadata": {"labels": {}},
                            "variables": {
                                "overrides": [
                                    {"name": "flavor", "value": "test-flavor"},
                                    {"name": "imageUUID", "value": "test-image-id"},
                                ]
                            },
                        }
                    )
                )

                ubuntu_driver.update_nodegroups_status(context, self.cluster)

                # Verify the nodegroup was destroyed
                self.node_group.destroy.assert_called_once()

    @pytest.mark.parametrize(
        "cluster_status,should_destroy",
        [
            (fields.ClusterStatus.UPDATE_IN_PROGRESS, False),
            (fields.ClusterStatus.DELETE_IN_PROGRESS, True),
        ],
    )
    def test_update_nodegroups_status_delete_complete_default_nodegroup(
        self, context, ubuntu_driver, requests_mock, cluster_status, should_destroy
    ):

        self.cluster.status = cluster_status
        self.node_group.status = fields.ClusterStatus.DELETE_COMPLETE
        self.node_group.is_default = True
        self.node_group.destroy = mock.MagicMock()

        with mock.patch(
            "magnum.objects.NodeGroup.list", return_value=[self.node_group]
        ):
            with requests_mock as rsps:
                rsps.add(
                    self._response_for_cluster_with_machine_deployments(
                        {
                            "name": "default-worker",
                            "replicas": 1,
                            "metadata": {"labels": {}},
                            "variables": {
                                "overrides": [
                                    {"name": "flavor", "value": "test-flavor"},
                                    {"name": "imageUUID", "value": "test-image-id"},
                                ]
                            },
                        }
                    )
                )

                ubuntu_driver.update_nodegroups_status(context, self.cluster)

                if should_destroy:
                    self.node_group.destroy.assert_called_once()
                else:
                    self.node_group.destroy.assert_not_called()


def test_driver_api_validation_hooks(mocker):
    # Instantiating the driver directly in magnum-api must not touch Kubernetes
    mock_pykube = mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    mock_rust_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.Driver")
    mock_osc_client = mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value
    mock_osc_client.get_server_group_members_quota_limit.return_value = 10

    drv = driver.UbuntuDriver()
    ctx = mocker.Mock(is_admin=False)

    ct = mocker.Mock(network_driver="calico", labels={"kube_tag": "v1.31.0"})
    drv.validate_cluster_template_create(ctx, ct)
    drv.validate_cluster_template_update(ctx, ct, {"name"})
    drv.validate_cluster_template_update(ctx, ct, {"network_driver"})
    drv.validate_cluster_template_update(ctx, ct, {"labels"})
    drv.validate_cluster_template_update(ctx, ct, {"driver"})

    # Omitting kube_tag on a template is allowed (may be supplied at cluster create)
    ct_no_tag = mocker.Mock(network_driver="calico", labels={})
    drv.validate_cluster_template_create(ctx, ct_no_tag)

    # Malformed kube_tag on a template is rejected immediately
    ct_bad_tag = mocker.Mock(network_driver="calico", labels={"kube_tag": "1.31.0"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_create(ctx, ct_bad_tag)
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_update(ctx, ct_bad_tag, {"labels"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_template_update(ctx, ct_bad_tag, {"driver"})

    # Malformed CNI version tag on a template is rejected immediately
    ct_bad_cni_tag = mocker.Mock(
        network_driver="cilium",
        labels={"kube_tag": "v1.33.12", "cilium_tag": "1.19.0-rc1"},
    )
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_template_create(ctx, ct_bad_cni_tag)
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_template_update(ctx, ct_bad_cni_tag, {"labels"})
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_template_update(ctx, ct_bad_cni_tag, {"network_driver"})
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_template_update(ctx, ct_bad_cni_tag, {"driver"})
    # Unchanged fields are not re-validated on update
    drv.validate_cluster_template_update(ctx, ct_bad_cni_tag, {"name"})

    bad_ct = mocker.Mock(network_driver="flannel", labels={})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_create(ctx, bad_ct)
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_update(ctx, bad_ct, {"network_driver"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_template_update(ctx, bad_ct, {"driver"})
    # Unchanged network_driver/driver is not re-validated on update
    drv.validate_cluster_template_update(ctx, bad_ct, {"name"})

    cluster = mocker.Mock()
    cluster.cluster_template.network_driver = "cilium"
    cluster.cluster_template.labels = {"kube_tag": "v1.31.0"}
    cluster.labels = {"kube_tag": "v1.31.0"}
    cluster.name = "test-cluster"
    cluster.stack_id = None
    cluster.master_count = 0
    cluster.fixed_network = None
    cluster.fixed_subnet = None
    drv.validate_cluster_create(ctx, cluster, master_count=3, node_count=2)

    cluster.labels = {"kube_tag": "v1.31.0", "cilium_tag": "1.19"}
    drv.validate_cluster_create(ctx, cluster, master_count=3, node_count=2)

    cluster.labels = {"kube_tag": "v1.31.0", "cilium_tag": "latest"}
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_create(ctx, cluster, master_count=1, node_count=1)

    cluster.labels = {}
    with pytest.raises(exceptions.KubeTagRequired):
        drv.validate_cluster_create(ctx, cluster, master_count=1, node_count=1)

    cluster.labels = {"kube_tag": "not-a-semver"}
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_create(ctx, cluster, master_count=1, node_count=1)

    cluster.labels = {"kube_tag": "v1.31.0"}
    ng = mocker.Mock()
    ng.name = "valid-pool"
    ng.node_count = 2
    ng.role = "worker"
    drv.validate_nodegroup_create(ctx, cluster, ng)

    cilium_ct = mocker.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.33.12", "cilium_tag": "1.19"}
    )
    drv.validate_cluster_upgrade(ctx, cluster, cilium_ct, 1, ng)

    # Switching CNI driver (cilium -> calico) is rejected synchronously
    with pytest.raises(magnum_exception.NotSupported):
        drv.validate_cluster_upgrade(ctx, cluster, ct, 1, ng)

    # Malformed target template CNI tag is rejected synchronously
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_upgrade(ctx, cluster, ct_bad_cni_tag, 1, ng)

    # Invalid surviving cluster-level CNI pin is rejected synchronously
    cluster.labels = {"kube_tag": "v1.31.0", "cilium_tag": "bad-pin"}
    cilium_auto_ct = mocker.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.33.12"}
    )
    with pytest.raises(exceptions.InvalidCNITag):
        drv.validate_cluster_upgrade(ctx, cluster, cilium_auto_ct, 1, ng)
    cluster.labels = {"kube_tag": "v1.31.0"}

    with pytest.raises(exceptions.KubeTagRequired):
        drv.validate_cluster_upgrade(ctx, cluster, bad_ct, 1, ng)

    with pytest.raises(exceptions.InvalidKubeTag):
        drv.validate_cluster_upgrade(ctx, cluster, ct_bad_tag, 1, ng)

    bad_cni_ct = mocker.Mock(network_driver="flannel", labels={"kube_tag": "v1.31.0"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.validate_cluster_upgrade(ctx, cluster, bad_cni_ct, 1, ng)

    for bad_name in ("Invalid_Name", "invalid_name"):
        bad_ng = mocker.Mock()
        bad_ng.name = bad_name
        with pytest.raises(exceptions.MachineInvalidName):
            drv.validate_nodegroup_create(ctx, cluster, bad_ng)

    mock_pykube.assert_not_called()
    mock_rust_cls.assert_not_called()


def _prepare_unsaved_ovo(obj):
    """Mirror Magnum's validation.prepare_object_for_validation on unsaved objects."""
    clone = obj.obj_clone()
    populated = []
    for name, field in clone.fields.items():
        if clone.obj_attr_is_set(name) or name == "cluster_template":
            continue
        if field.default is not ovo_fields.UnspecifiedDefault:
            setattr(clone, name, field.default)
            populated.append(name)
        elif field.nullable:
            setattr(clone, name, None)
            populated.append(name)
    if populated:
        clone.obj_reset_changes(populated)
    return clone


def test_driver_api_validation_hooks_cluster_and_nodegroup_create_quota(
    context, mocker
):
    mock_pykube = mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    mock_rust_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.Driver")
    mock_kube_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.KubeClient")
    mock_osc_client = mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api"
    ).return_value
    mock_osc_client.get_server_group_members_quota_limit.return_value = 3

    drv = driver.UbuntuDriver()

    # Exercise real unsaved VersionedObjects prepared like magnum-api
    ct = utils.get_test_cluster_template(
        context, network_driver="calico", labels={"kube_tag": "v1.31.0"}
    )
    unsaved_cluster = _prepare_unsaved_ovo(
        magnum_objects.Cluster(
            context,
            uuid=uuidutils.generate_uuid(),
            name="sp-cluster",
            project_id=context.project_id,
            user_id=context.user_id,
            cluster_template_id=ct.uuid,
            labels={"kube_tag": "v1.31.0"},
        )
    )
    unsaved_cluster.cluster_template = ct

    drv.validate_cluster_create(context, unsaved_cluster, master_count=3, node_count=3)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_create(
            context, unsaved_cluster, master_count=5, node_count=1
        )
    assert exc.value.code == 400
    assert "sp-cluster" in str(exc.value)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_create(
            context, unsaved_cluster, master_count=1, node_count=4
        )
    assert exc.value.code == 400
    assert "sp-cluster-default-worker" in str(exc.value)

    unsaved_cluster.labels = {
        "kube_tag": "v1.31.0",
        "auto_scaling_enabled": "True",
        "max_node_count": "5",
    }
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_create(
            context, unsaved_cluster, master_count=1, node_count=1
        )
    assert exc.value.code == 400
    assert "requested 5" in str(exc.value).lower()

    cluster = utils.get_test_cluster(
        context,
        name="sp-cluster",
        stack_id="kube-abcde",
        labels={"kube_tag": "v1.31.0"},
    )
    ng = _prepare_unsaved_ovo(
        magnum_objects.NodeGroup(
            context,
            uuid=uuidutils.generate_uuid(),
            cluster_id=cluster.uuid,
            project_id=context.project_id,
            name="pool.1",
            role="worker",
            node_count=4,
            min_node_count=1,
            labels={},
        )
    )
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_nodegroup_create(context, cluster, ng)
    assert exc.value.code == 400
    assert str(exc.value).split(".", 1)[0] == "Server group members quota exceeded"
    assert "kube-abcde-pool.1" in str(exc.value)

    cluster.labels = {"kube_tag": "v1.31.0", "auto_scaling_enabled": "True"}
    ng.node_count = 1
    ng.max_node_count = 4
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_nodegroup_create(context, cluster, ng)
    assert exc.value.code == 400
    assert "requested 4" in str(exc.value).lower()

    ng.max_node_count = 3
    drv.validate_nodegroup_create(context, cluster, ng)

    mock_pykube.assert_not_called()
    mock_rust_cls.assert_not_called()
    mock_kube_cls.assert_not_called()


def test_driver_api_validation_hooks_cluster_resize_quota(context, mocker):
    mock_pykube = mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    mock_rust_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.Driver")
    mock_kube_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.KubeClient")
    mock_get_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    mock_get_osc.return_value.get_server_group_members_quota_limit.return_value = 3

    drv = driver.UbuntuDriver()
    cluster = utils.get_test_cluster(
        context, name="sp-cluster", stack_id="kube-abcde", labels={}
    )

    worker_ng = utils.get_test_nodegroup(
        context, name="default-worker", role="worker", node_count=2, labels={}
    )
    drv.validate_cluster_resize(context, cluster, 3, [], worker_ng)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_resize(context, cluster, 4, [], worker_ng)
    assert exc.value.code == 400
    assert "kube-abcde-default-worker" in str(exc.value)

    # Autoscaled cluster resize still validates explicit scale-up node_count
    cluster.labels = {"auto_scaling_enabled": "True"}
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_resize(context, cluster, 4, [], worker_ng)
    assert exc.value.code == 400
    assert "requested 4" in str(exc.value).lower()
    cluster.labels = {}

    master_ng = utils.get_test_nodegroup(
        context, name="default-master", role="master", node_count=3, labels={}
    )
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_cluster_resize(context, cluster, 5, [], master_ng)
    assert exc.value.code == 400
    assert "kube-abcde" in str(exc.value)

    # Scale-downs must remain allowed even when the project quota is below current size
    mock_get_osc.reset_mock()
    oversized_worker = utils.get_test_nodegroup(
        context, name="default-worker", role="worker", node_count=6, labels={}
    )
    drv.validate_cluster_resize(context, cluster, 4, [], oversized_worker)

    oversized_master = utils.get_test_nodegroup(
        context, name="default-master", role="master", node_count=5, labels={}
    )
    drv.validate_cluster_resize(context, cluster, 3, [], oversized_master)
    mock_get_osc.assert_not_called()

    mock_pykube.assert_not_called()
    mock_rust_cls.assert_not_called()
    mock_kube_cls.assert_not_called()


def test_driver_api_validation_hooks_nodegroup_update_quota(context, mocker):
    mock_pykube = mocker.patch("magnum_cluster_api.clients.get_pykube_api")
    mock_rust_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.Driver")
    mock_kube_cls = mocker.patch("magnum_cluster_api.magnum_cluster_api.KubeClient")
    mock_get_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    mock_get_osc.return_value.get_server_group_members_quota_limit.return_value = 3

    drv = driver.UbuntuDriver()
    cluster = utils.get_test_cluster(
        context,
        name="sp-cluster",
        stack_id="kube-abcde",
        labels={"auto_scaling_enabled": "True"},
    )

    persisted_ng = utils.get_test_nodegroup(
        context,
        cluster_id=cluster.uuid,
        name="default-worker",
        role="worker",
        min_node_count=1,
        max_node_count=3,
        labels={},
    )
    mock_get_ng = mocker.patch(
        "magnum.objects.NodeGroup.get_by_uuid", return_value=persisted_ng
    )

    updated_ng = persisted_ng.obj_clone()
    updated_ng.max_node_count = 10

    # Unrelated field update skips DB and Nova lookups
    drv.validate_nodegroup_update(context, cluster, updated_ng, {"node_labels"})
    mock_get_ng.assert_not_called()
    mock_get_osc.assert_not_called()

    # Master nodegroup updates skip DB and Nova lookups
    master_ng = utils.get_test_nodegroup(
        context, cluster_id=cluster.uuid, name="default-master", role="master"
    )
    drv.validate_nodegroup_update(context, cluster, master_ng, {"max_node_count"})
    mock_get_ng.assert_not_called()
    mock_get_osc.assert_not_called()

    # Raising max_node_count above quota is rejected synchronously
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    assert exc.value.code == 400
    assert "requested 10" in str(exc.value).lower()
    mock_get_ng.assert_called_once_with(context, cluster.uuid, updated_ng.uuid)

    # Removing max_node_count (3 -> None) falls back to labels["max_node_count"]
    persisted_ng.max_node_count = 3
    updated_ng.max_node_count = None
    updated_ng.labels = {"max_node_count": "6"}
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    assert exc.value.code == 400
    assert "requested 6" in str(exc.value).lower()
    updated_ng.labels = {}

    # Raising min_node_count when max_node_count is unset raises effective max (min + 1)
    persisted_ng.max_node_count = None
    persisted_ng.min_node_count = 1
    updated_ng.max_node_count = None
    updated_ng.min_node_count = 4
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        drv.validate_nodegroup_update(context, cluster, updated_ng, {"min_node_count"})
    assert exc.value.code == 400
    assert "requested 5" in str(exc.value).lower()

    # Repairing a corrupt legacy max_node_count label via PATCH is allowed within quota
    persisted_ng.max_node_count = None
    persisted_ng.labels = {"max_node_count": "bad"}
    updated_ng.min_node_count = 1
    updated_ng.max_node_count = 3
    drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    updated_ng.max_node_count = 4
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded):
        drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    persisted_ng.labels = {}

    # Lowering max_node_count remains allowed even if still above quota
    mock_get_osc.reset_mock()
    persisted_ng.max_node_count = 10
    updated_ng.max_node_count = 6
    drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    mock_get_osc.assert_not_called()

    # Malformed auto_scaling_enabled raises HTTP 400 before DB or Nova lookups
    mock_get_ng.reset_mock()
    cluster.labels = {"auto_scaling_enabled": "maybe"}
    with pytest.raises(magnum_exception.InvalidParameterValue) as exc:
        drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    assert exc.value.code == 400
    mock_get_ng.assert_not_called()
    mock_get_osc.assert_not_called()

    # Non-autoscaled clusters skip nodegroup update quota check
    cluster.labels = {"auto_scaling_enabled": "False"}
    updated_ng.max_node_count = 20
    drv.validate_nodegroup_update(context, cluster, updated_ng, {"max_node_count"})
    mock_get_ng.assert_not_called()
    mock_get_osc.assert_not_called()

    mock_pykube.assert_not_called()
    mock_rust_cls.assert_not_called()
    mock_kube_cls.assert_not_called()


def test_create_cluster_validates_before_saving_stack_id(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()

    mock_gen_name = mocker.patch("magnum_cluster_api.utils.generate_cluster_api_name")
    cluster = mocker.Mock()
    cluster.cluster_template.network_driver = "calico"
    cluster.labels = {}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    with pytest.raises(exceptions.KubeTagRequired):
        drv.create_cluster(mocker.Mock(), cluster, 60)

    cluster.labels = {"kube_tag": "v1.33.12", "calico_tag": "invalid"}
    with pytest.raises(exceptions.InvalidCNITag):
        drv.create_cluster(mocker.Mock(), cluster, 60)

    mock_gen_name.assert_not_called()
    cluster.save.assert_not_called()
    drv.rust_driver.create_cluster.assert_not_called()


@pytest.mark.parametrize("labels", [None, {}])
def test_delete_cluster_without_kube_tag_skips_rust_driver(mocker, labels):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    drv._kube_client = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.delete_loadbalancers")
    mock_cluster_res = mocker.patch("magnum_cluster_api.resources.Cluster")
    mock_autoscaler = mocker.patch(
        "magnum_cluster_api.resources.ClusterAutoscalerHelmRelease"
    )

    cluster = mocker.Mock(uuid="cluster-uuid", stack_id="kube-abcde", labels=labels)
    drv.delete_cluster(mocker.Mock(), cluster)

    drv.rust_driver.delete_cluster.assert_not_called()
    mock_cluster_res.return_value.delete.assert_called_once_with()
    mock_autoscaler.return_value.delete.assert_called_once_with()


def test_delete_cluster_with_kube_tag_calls_rust_driver(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()
    drv._kube_client = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    mocker.patch("magnum_cluster_api.utils.delete_loadbalancers")
    mocker.patch("magnum_cluster_api.resources.Cluster")
    mocker.patch("magnum_cluster_api.resources.ClusterAutoscalerHelmRelease")

    cluster = mocker.Mock(
        uuid="cluster-uuid", stack_id="kube-abcde", labels={"kube_tag": "v1.31.0"}
    )
    drv.delete_cluster(mocker.Mock(), cluster)

    drv.rust_driver.delete_cluster.assert_called_once_with(cluster)


def test_upgrade_cluster_validates_before_mutating_nodegroups(mocker):
    drv = driver.UbuntuDriver()
    drv.k8s_api = mocker.Mock()
    drv.rust_driver = mocker.Mock()

    mocker.patch("magnum_cluster_api.sync.ClusterLock")
    ng = mocker.Mock()
    cluster = mocker.Mock(uuid="cluster-uuid", labels={"kube_tag": "v1.31.0"})
    cluster.nodegroups = [ng]
    bad_ct = mocker.Mock(network_driver="calico", labels={})

    with pytest.raises(exceptions.KubeTagRequired):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_ct, 1, ng)

    bad_tag_ct = mocker.Mock(network_driver="calico", labels={"kube_tag": "1.31.0"})
    with pytest.raises(exceptions.InvalidKubeTag):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_tag_ct, 1, ng)

    bad_cni_ct = mocker.Mock(network_driver="flannel", labels={"kube_tag": "v1.31.0"})
    with pytest.raises(exceptions.UnsupportedCNI):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_cni_ct, 1, ng)

    bad_cni_tag_ct = mocker.Mock(
        network_driver="calico",
        labels={"kube_tag": "v1.31.0", "calico_tag": "latest"},
    )
    with pytest.raises(exceptions.InvalidCNITag):
        drv.upgrade_cluster(mocker.Mock(), cluster, bad_cni_tag_ct, 1, ng)

    ng.save.assert_not_called()
    drv.rust_driver.upgrade_cluster.assert_not_called()


def test_driver_lazy_client_initialization_and_new(mocker):
    mock_pykube = mocker.patch(
        "magnum_cluster_api.clients.get_pykube_api", return_value=mock.sentinel.k8s
    )
    mock_rust_cls = mocker.patch(
        "magnum_cluster_api.magnum_cluster_api.Driver",
        return_value=mock.sentinel.rust,
    )
    mocker.patch("magnum_cluster_api.utils.tpool_wrap", side_effect=lambda obj: obj)

    drv = driver.UbuntuDriver.__new__(driver.UbuntuDriver)
    assert drv.k8s_api is mock.sentinel.k8s
    assert drv.k8s_api is mock.sentinel.k8s
    assert drv.rust_driver is mock.sentinel.rust
    assert drv.rust_driver is mock.sentinel.rust
    mock_pykube.assert_called_once_with()
    mock_rust_cls.assert_called_once_with("magnum-system")
