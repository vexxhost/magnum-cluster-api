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

from magnum_cluster_api import driver, exceptions, objects, resources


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

        assert self.cluster.status == fields.ClusterStatus.CREATE_IN_PROGRESS
        self.cluster.save.assert_called_once()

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
    cluster.labels = {"kube_tag": "v1.31.0"}
    cluster.name = "test-cluster"
    cluster.stack_id = None
    cluster.master_count = 0
    cluster.fixed_network = None
    cluster.fixed_subnet = None
    drv.validate_cluster_create(ctx, cluster, master_count=3, node_count=2)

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
    drv.validate_cluster_upgrade(ctx, cluster, ct, 1, ng)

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
