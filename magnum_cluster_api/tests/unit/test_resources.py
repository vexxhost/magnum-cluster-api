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

from types import SimpleNamespace
from unittest import mock

import pytest
import yaml
from magnum.objects import fields
from magnum.tests.unit.objects import utils
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore

from magnum_cluster_api import resources


def test_generate_machine_deployments_for_cluster_with_deleting_node_group(
    context, mocker
):
    cluster_template = mocker.Mock()
    cluster_template.labels = {"kube_tag": "v1.26.2"}

    cluster = mocker.Mock()
    cluster.cluster_template = cluster_template
    cluster.labels = {}
    cluster.nodegroups = [
        mocker.Mock(
            name="creating-worker",
            status=fields.ClusterStatus.CREATE_IN_PROGRESS,
            labels={},
        ),
        mocker.Mock(
            name="created-worker",
            status=fields.ClusterStatus.CREATE_COMPLETE,
            labels={},
        ),
        mocker.Mock(
            name="deleting-worker",
            status=fields.ClusterStatus.DELETE_IN_PROGRESS,
            labels={},
        ),
        mocker.Mock(
            name="deleted-worker",
            status=fields.ClusterStatus.DELETE_COMPLETE,
            labels={},
        ),
    ]

    cluster_get_by_uuid = mocker.patch("magnum.objects.Cluster.get_by_uuid")
    cluster_get_by_uuid.return_value = cluster

    mock_get_default_boot_volume_type = mocker.patch(
        "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type"
    )
    mock_get_default_boot_volume_type.return_value = "foo"

    mock_lookup_image = mocker.patch("magnum_cluster_api.utils.lookup_image")
    mock_lookup_image.return_value = {"id": "foo"}

    mock_lookup_flavor = mocker.patch("magnum_cluster_api.utils.lookup_flavor")
    mock_lookup_flavor.return_value = sdk_flavor.Flavor(
        name="fake-flavor", disk=10, ram=1024, vcpus=1
    )

    mock_ensure_worker_server_group = mocker.patch(
        "magnum_cluster_api.utils.ensure_worker_server_group"
    )
    mock_ensure_worker_server_group.return_value = "foo"

    mds = resources.generate_machine_deployments_for_cluster(
        context,
        cluster,
    )

    assert len(mds) == 2


def test_cluster_control_plane_labels_match_cloud_controller_manager(context, mocker):
    cluster = mocker.Mock()
    cluster.cluster_template = mocker.Mock(
        network_driver="calico",
        dns_nameserver="1.1.1.1",
        external_network_id="public",
    )
    cluster.default_ng_master = mocker.Mock(image_id="image")
    cluster.docker_volume_size = None
    cluster.fixed_network = None
    cluster.fixed_subnet = None
    cluster.flavor_id = "worker"
    cluster.keypair = None
    cluster.labels = {}
    cluster.master_count = 1
    cluster.master_flavor_id = "control-plane"
    cluster.master_lb_enabled = True
    cluster.nodegroups = []
    cluster.stack_id = "kube-test"

    default_volume_type = SimpleNamespace(name="fast")
    openstack_client = mocker.Mock()
    openstack_client.cinder.return_value.volume_types.default.return_value = (
        default_volume_type
    )
    mocker.patch(
        "magnum_cluster_api.resources.clients.get_openstack_api",
        return_value=openstack_client,
    )
    mocker.patch(
        "magnum_cluster_api.resources.cinder.get_default_boot_volume_type",
        return_value=default_volume_type.name,
    )
    mocker.patch(
        "magnum_cluster_api.resources.generate_machine_deployments_for_cluster",
        return_value=[],
    )
    mocker.patch(
        "magnum_cluster_api.resources.neutron.get_external_network_id",
        return_value="external-network",
    )
    mocker.patch(
        "magnum_cluster_api.resources.neutron.get_fixed_subnet_id",
        return_value=None,
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.ensure_controlplane_server_group",
        return_value="server-group",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.generate_api_cert_san_list",
        return_value="",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.generate_apt_proxy_config",
        return_value="",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.generate_containerd_config",
        return_value="",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.generate_systemd_proxy_config",
        return_value="",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.get_cluster_container_infra_prefix",
        return_value="",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.get_fixed_network_id",
        return_value=None,
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.get_kube_tag",
        return_value="v1.34.3",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.get_operating_system",
        return_value="ubuntu",
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.is_controlplane_different_failure_domain",
        return_value=False,
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.lookup_flavor",
        side_effect=[
            SimpleNamespace(name="control-plane"),
            SimpleNamespace(name="worker"),
        ],
    )
    mocker.patch(
        "magnum_cluster_api.resources.utils.lookup_image",
        return_value={"id": "image"},
    )

    rust_driver = mocker.Mock()
    rust_driver.resolve_immutable_fields.return_value = {
        "apiServerLoadBalancer": {"enabled": True}
    }

    resource = resources.Cluster(
        context,
        mocker.Mock(),
        mocker.Mock(),
        cluster,
        rust_driver,
    ).get_object()

    assert resource["spec"]["topology"]["controlPlane"]["metadata"]["labels"] == {
        "node-role.kubernetes.io/master": "",
        "node-role.kubernetes.io/control-plane": "",
    }


@pytest.mark.parametrize(
    "auto_scaling_enabled",
    [True, False, None],
    ids=lambda x: f"auto_scaling_enabled={x}",
)
@pytest.mark.parametrize(
    "auto_healing_enabled",
    [True, False, None],
    ids=lambda x: f"auto_healing_enabled={x}",
)
class TestExistingMutateMachineDeployment:
    @pytest.fixture(autouse=True)
    def setup(self, auto_scaling_enabled, auto_healing_enabled, context, mocker):
        self.cluster = utils.get_test_cluster(context, labels={})
        if auto_scaling_enabled is not None:
            self.cluster.labels["auto_scaling_enabled"] = str(auto_scaling_enabled)

        if auto_healing_enabled is not None:
            self.cluster.labels["auto_healing_enabled"] = str(auto_healing_enabled)

        self.node_group = utils.get_test_nodegroup(context, labels={})
        if auto_scaling_enabled is not None:
            self.node_group.min_node_count = 1
            self.node_group.max_node_count = 3

        mock_lookup_image = mocker.patch("magnum_cluster_api.utils.lookup_image")
        mock_lookup_image.return_value = {"id": "foo"}

        mock_lookup_flavor = mocker.patch("magnum_cluster_api.utils.lookup_flavor")
        mock_lookup_flavor.return_value = sdk_flavor.Flavor(
            name="fake-flavor", disk=10, ram=1024, vcpus=1
        )

    def _assert_no_mutations(self, md):
        assert md["name"] == self.node_group.name
        assert "class" not in md

    def _assert_common_machine_deployment_values(self, md):
        assert md["name"] == self.node_group.name
        assert md["metadata"]["labels"] == {
            f"node-role.kubernetes.io/{self.node_group.role}": "",
            "node.cluster.x-k8s.io/nodegroup": self.node_group.name,
        }
        assert (
            md["nodeVolumeDetachTimeout"]
            == resources.CLUSTER_CLASS_NODE_VOLUME_DETACH_TIMEOUT
        )

    def test_mutate_machine_deployment(self, context, auto_scaling_enabled):
        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
            },
        )

        self._assert_common_machine_deployment_values(md)
        self._assert_no_mutations(md)

        if auto_scaling_enabled:
            assert "replicas" not in md
            assert md["metadata"]["annotations"][
                resources.AUTOSCALE_ANNOTATION_MIN
            ] == str(self.node_group.min_node_count)
            assert md["metadata"]["annotations"][
                resources.AUTOSCALE_ANNOTATION_MAX
            ] == str(self.node_group.max_node_count)
            assert md["metadata"]["annotations"][
                "capacity.cluster-autoscaler.kubernetes.io/labels"
            ] == (
                f"node-role.kubernetes.io/{self.node_group.role}=,"
                f"node.cluster.x-k8s.io/nodegroup={self.node_group.name}"
            )
        else:
            assert md["replicas"] == self.node_group.node_count
            assert md["metadata"]["annotations"] == {}

    def test_mutate_machine_deployment_removes_empty_failure_domain(self, context):
        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
                "failureDomain": "",
            },
        )

        assert "failureDomain" not in md

    def test_mutate_machine_deployment_updates_empty_failure_domain(self, context):
        self.node_group.labels["availability_zone"] = "nova"

        md = resources.mutate_machine_deployment(
            context,
            self.cluster,
            self.node_group,
            {
                "name": self.node_group.name,
                "failureDomain": "",
            },
        )

        assert md["failureDomain"] == "nova"


def _patch_new_machine_deployment_dependencies(mocker):
    mocker.patch("magnum_cluster_api.utils.lookup_image", return_value={"id": "foo"})
    mocker.patch(
        "magnum_cluster_api.utils.lookup_flavor",
        return_value=sdk_flavor.Flavor(name="bm-flavor", disk=0, ram=4096, vcpus=4),
    )
    mocker.patch(
        "magnum_cluster_api.integrations.cinder.get_default_boot_volume_type",
        return_value="rbd1",
    )
    mocker.patch(
        "magnum_cluster_api.utils.ensure_worker_server_group",
        return_value="server-group",
    )


def test_new_machine_deployment_omits_unset_failure_domain(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(context, labels={})
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert "failureDomain" not in md


def test_new_machine_deployment_omits_replicas_when_autoscaling_enabled(
    context, mocker
):
    cluster = utils.get_test_cluster(context, labels={"auto_scaling_enabled": "true"})
    node_group = utils.get_test_nodegroup(context, labels={})
    node_group.min_node_count = 1
    node_group.max_node_count = 3
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert "replicas" not in md


def test_new_machine_deployment_sets_failure_domain(context, mocker):
    cluster = utils.get_test_cluster(context, labels={})
    node_group = utils.get_test_nodegroup(
        context,
        labels={"availability_zone": "nova"},
    )
    _patch_new_machine_deployment_dependencies(mocker)

    md = resources.mutate_machine_deployment(context, cluster, node_group)

    assert md["failureDomain"] == "nova"


class TestCloudProviderClusterResourcesSecretVolumeBindingMode:
    @pytest.fixture(autouse=True)
    def setup(self, context, mocker):
        self.context = context

        volume_type = mock.MagicMock()
        volume_type.name = "standard"

        mock_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
        mock_osc.return_value.list_volume_types.return_value = [volume_type]
        mock_osc.return_value.get_default_volume_type.return_value.name = "other"

        mocker.patch(
            "magnum_cluster_api.integrations.cinder.is_enabled", return_value=True
        )
        mocker.patch(
            "magnum_cluster_api.integrations.manila.is_enabled", return_value=False
        )
        mocker.patch(
            "magnum_cluster_api.magnum_cluster_api.Driver"
            ".get_cloud_provider_cluster_resource_secret_data",
            return_value={},
        )
        mocker.patch(
            "magnum_cluster_api.magnum_cluster_api.Driver"
            ".get_cinder_csi_cluster_resource_secret_data",
            return_value={},
        )
        mocker.patch(
            "magnum_cluster_api.utils.generate_cloud_controller_manager_config",
            return_value="",
        )
        mocker.patch("magnum.common.utils.get_openstack_ca", return_value="")

    def _get_storage_class(self, cluster_labels):
        cluster = mock.MagicMock()
        cluster.labels = cluster_labels

        secret = resources.CloudProviderClusterResourcesSecret(
            self.context,
            mock.MagicMock(),
            mock.MagicMock(),
            cluster,
        )
        obj = secret.get_object()
        sc_yaml = obj["stringData"]["storageclass-block-standard.yaml"]
        return yaml.safe_load(sc_yaml)

    def test_default_is_immediate(self):
        sc = self._get_storage_class({})
        assert sc["volumeBindingMode"] == "Immediate"

    def test_label_overrides_binding_mode(self):
        sc = self._get_storage_class(
            {"cinder_csi_volume_binding_mode": "WaitForFirstConsumer"}
        )
        assert sc["volumeBindingMode"] == "WaitForFirstConsumer"

    def test_label_is_case_insensitive(self):
        sc = self._get_storage_class(
            {"cinder_csi_volume_binding_mode": "waitforfirstconsumer"}
        )
        assert sc["volumeBindingMode"] == "WaitForFirstConsumer"

    def test_unknown_label_value_falls_back_to_immediate(self):
        sc = self._get_storage_class({"cinder_csi_volume_binding_mode": "Delayed"})
        assert sc["volumeBindingMode"] == "Immediate"


@pytest.mark.parametrize("network_driver", ["calico", "cilium"])
def test_legacy_cluster_resources_secret_omits_cni_manifests(
    context, mocker, network_driver
):
    cluster = utils.get_test_cluster(context, labels={"keystone_auth_enabled": "false"})
    cluster.cluster_template = utils.get_test_cluster_template(
        context, network_driver=network_driver
    )

    mocker.patch(
        "magnum_cluster_api.integrations.manila.is_enabled", return_value=False
    )
    mocker.patch(
        "magnum_cluster_api.utils.generate_cloud_controller_manager_config",
        return_value="cloud-config",
    )
    mocker.patch("magnum.common.utils.get_openstack_ca", return_value="")
    mocker.patch("magnum_cluster_api.clients.get_openstack_api")

    secret = resources.LegacyClusterResourcesSecret(
        context,
        mock.MagicMock(),
        mock.MagicMock(),
        cluster,
    )
    obj = secret.get_object()
    string_data = obj["stringData"]

    assert "cloud-config-secret.yaml" in string_data
    assert "calico.yml" not in string_data
    assert "cilium.yaml" not in string_data


def test_cluster_resource_labels_omit_legacy_cni_label(context):
    cluster = utils.get_test_cluster(context, labels={})
    cluster.cluster_template = utils.get_test_cluster_template(
        context, network_driver="calico"
    )
    capi_cluster = resources.Cluster(
        context,
        mock.MagicMock(),
        mock.MagicMock(),
        cluster,
        rust_driver=mock.MagicMock(),
    )

    assert capi_cluster.labels == {"cluster-uuid": cluster.uuid}
