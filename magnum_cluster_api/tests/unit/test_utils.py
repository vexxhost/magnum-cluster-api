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

import sys
import textwrap
import types
from unittest import mock

import pykube
import pytest
import responses
from eventlet import tpool  # type: ignore
from magnum.common import exception
from magnum.tests.unit.objects import utils as magnum_test_utils  # type: ignore
from openstack.load_balancer.v2 import load_balancer as sdk_load_balancer
from oslo_config import cfg
from oslo_serialization import base64, jsonutils
from oslo_utils import uuidutils
from oslotest import base

from magnum_cluster_api import exceptions, utils


def _mock_server_group_members_limit(mocker, limit):
    osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api").return_value
    osc.get_server_group_members_quota_limit.return_value = limit
    return osc


def _get_cluster_with_worker(context, worker_count=1):
    cluster = magnum_test_utils.get_test_cluster(
        context,
        name="my-cluster",
        labels={},
    )
    cluster.stack_id = "kube-test"

    worker = magnum_test_utils.get_test_nodegroup(
        context,
        name="default-worker",
        role="worker",
        node_count=worker_count,
        labels={},
    )

    return cluster, worker


def test_validate_cluster_server_group_members_quota_api_create_without_nodegroups(
    context, mocker
):
    cluster = magnum_test_utils.get_test_cluster(
        context,
        name="my-cluster",
        labels={},
    )
    cluster.stack_id = None
    mock_ng_list = mocker.patch("magnum.objects.NodeGroup.list")
    _mock_server_group_members_limit(mocker, 2)

    utils.validate_cluster_server_group_members_quota(
        context, cluster, master_count=1, node_count=2
    )
    mock_ng_list.assert_not_called()

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=3, node_count=1
        )
    assert exc.value.code == 400
    assert str(exc.value).split(".", 1)[0] == "Server group members quota exceeded"
    assert "my-cluster" in str(exc.value)
    assert "requested 3" in str(exc.value).lower()
    assert "None" not in str(exc.value)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=1, node_count=3
        )
    assert exc.value.code == 400
    assert "my-cluster-default-worker" in str(exc.value)
    assert "requested 3" in str(exc.value).lower()
    assert "None" not in str(exc.value)
    mock_ng_list.assert_not_called()


def test_validate_cluster_server_group_members_quota_api_create_autoscaler_labels(
    context, mocker
):
    cluster = magnum_test_utils.get_test_cluster(
        context,
        name="my-cluster",
        labels={"auto_scaling_enabled": "True", "max_node_count": "5"},
    )
    cluster.stack_id = None
    _mock_server_group_members_limit(mocker, 3)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=1, node_count=1
        )
    assert "requested 5" in str(exc.value).lower()

    cluster.labels = {"auto_scaling_enabled": "True", "min_node_count": "4"}
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=1, node_count=1
        )
    assert "requested 5" in str(exc.value).lower()


@pytest.mark.parametrize(
    "labels",
    [
        {"auto_scaling_enabled": "True", "max_node_count": "not-an-int"},
        {"auto_scaling_enabled": "True", "max_node_count": "-1"},
        {"auto_scaling_enabled": "True", "min_node_count": "-1"},
        {
            "auto_scaling_enabled": "True",
            "min_node_count": "5",
            "max_node_count": "2",
        },
        {"auto_scaling_enabled": "maybe"},
    ],
)
def test_validate_cluster_server_group_members_quota_rejects_invalid_autoscaler_labels(
    context, mocker, labels
):
    cluster = magnum_test_utils.get_test_cluster(
        context,
        name="my-cluster",
        labels=labels,
    )
    cluster.stack_id = None
    mock_get_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")

    # Fails with HTTP 400 before calling Nova, even if master_count would exceed quota
    with pytest.raises(exception.InvalidParameterValue) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=5, node_count=1
        )
    assert exc.value.code == 400
    mock_get_osc.assert_not_called()


def test_validate_cluster_server_group_members_quota_boundaries(context, mocker):
    cluster = magnum_test_utils.get_test_cluster(
        context,
        name="my-cluster",
        labels={},
    )
    cluster.stack_id = None

    # Zero quota allows zero-sized requests and rejects >= 1
    _mock_server_group_members_limit(mocker, 0)
    utils.validate_cluster_server_group_members_quota(
        context, cluster, master_count=0, node_count=0
    )
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded):
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=1, node_count=0
        )

    # Zero worker nodes with autoscaling still checks autoscaler max
    cluster.labels = {"auto_scaling_enabled": "True", "max_node_count": "2"}
    _mock_server_group_members_limit(mocker, 1)
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_cluster_server_group_members_quota(
            context, cluster, master_count=1, node_count=0
        )
    assert "requested 2" in str(exc.value).lower()

    # None limit (unset/unknown) is treated as unconstrained
    _mock_server_group_members_limit(mocker, None)
    utils.validate_cluster_server_group_members_quota(
        context, cluster, master_count=3, node_count=10
    )


def test_validate_nodegroup_server_group_members_quota_dotted_name_title(
    context, mocker
):
    cluster, worker = _get_cluster_with_worker(context, worker_count=4)
    worker.name = "pool.1"
    _mock_server_group_members_limit(mocker, 2)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_nodegroup_server_group_members_quota(context, cluster, worker)

    assert exc.value.code == 400
    assert str(exc.value).split(".", 1)[0] == "Server group members quota exceeded"
    assert "kube-test-pool.1" in str(exc.value)


def test_validate_nodegroup_server_group_members_quota_uses_autoscaler_max(
    context, mocker
):
    cluster, worker = _get_cluster_with_worker(context, worker_count=1)
    cluster.labels["auto_scaling_enabled"] = "True"
    worker.max_node_count = 5
    _mock_server_group_members_limit(mocker, 3)

    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_nodegroup_server_group_members_quota(context, cluster, worker)

    assert "requested 5" in str(exc.value).lower()

    # When max_node_count is None, inherits labels["max_node_count"] or min_node_count + 1
    worker.max_node_count = None
    worker.min_node_count = 1
    worker.labels = {"max_node_count": "6"}
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_nodegroup_server_group_members_quota(context, cluster, worker)
    assert "requested 6" in str(exc.value).lower()

    worker.labels = {}
    worker.min_node_count = 4
    with pytest.raises(exceptions.ServerGroupMembersQuotaExceeded) as exc:
        utils.validate_nodegroup_server_group_members_quota(context, cluster, worker)
    assert "requested 5" in str(exc.value).lower()

    # Negative or inverted label values raise HTTP 400 before calling Nova
    mock_get_osc = mocker.patch("magnum_cluster_api.clients.get_openstack_api")
    for bad_labels in ({"max_node_count": "-1"}, {"max_node_count": "2"}):
        worker.labels = bad_labels
        with pytest.raises(exception.InvalidParameterValue) as exc:
            utils.validate_nodegroup_server_group_members_quota(
                context, cluster, worker
            )
        assert exc.value.code == 400
    mock_get_osc.assert_not_called()


def test_validate_nodegroup_server_group_members_quota_ignores_unlimited_quota(
    context, mocker
):
    cluster, worker = _get_cluster_with_worker(context, worker_count=100)
    _mock_server_group_members_limit(mocker, -1)

    utils.validate_nodegroup_server_group_members_quota(context, cluster, worker)


def test_validate_controlplane_server_group_members_quota_admin_project_scoping(
    context, mocker
):
    cluster, _worker = _get_cluster_with_worker(context)
    context.is_admin = True

    # Same-project admin omits tenant_id to avoid Nova's other_project policy check
    cluster.project_id = context.project_id
    osc = _mock_server_group_members_limit(mocker, 10)
    utils.validate_controlplane_server_group_members_quota(
        context, cluster, requested=1
    )
    osc.get_server_group_members_quota_limit.assert_called_once_with(None)

    # Cross-project admin queries the target cluster's project_id
    osc.reset_mock()
    cluster.project_id = "other-project-id"
    utils.validate_controlplane_server_group_members_quota(
        context, cluster, requested=1
    )
    osc.get_server_group_members_quota_limit.assert_called_once_with("other-project-id")


def test_generate_cluster_api_name(mocker):
    mock_cluster_exists = mocker.patch("magnum_cluster_api.utils.cluster_exists")
    mock_cluster_exists.return_value = False

    api = mocker.Mock()

    cluster_api_name = utils.generate_cluster_api_name(api)

    # NOTE(mnaser): We need to make sure that the cluster_api_name is shorter
    #               than X characters so the node names are under 63 characters
    potential_node_name = "-".join(
        [cluster_api_name, "default-worker", "abcde", "abcdefghij"]
    )

    assert len(potential_node_name) <= 63


class TestGenerateCloudControllerManagerConfig:
    @pytest.fixture(autouse=True)
    def setup(self, context, pykube_api, mocker):
        self.context = context
        self.pykube_api = pykube_api

        self.cluster = magnum_test_utils.get_test_cluster(context, labels={})
        self.cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            self.context
        )

        self.mock_osc = mocker.patch(
            "magnum_cluster_api.clients.get_openstack_api"
        ).return_value
        self.mock_osc.url_for.return_value = "http://localhost/v3"

    def _response_for_cloud_config_secret(self):
        return responses.Response(
            responses.GET,
            "http://localhost/api/%s/namespaces/%s/%s/%s"
            % (
                pykube.Secret.version,
                "magnum-system",
                pykube.Secret.endpoint,
                utils.get_cluster_api_cloud_config_secret_name(self.cluster),
            ),
            json={
                "data": {
                    "clouds.yaml": base64.encode_as_text(
                        jsonutils.dumps(
                            {
                                "clouds": {
                                    "default": {
                                        "region_name": "RegionOne",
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

    def test_generate_cloud_controller_manager_config(self, mocker, requests_mock):
        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            os-endpoint-type=public
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=amphorav2
            lb-method=ROUND_ROBIN
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_amphora(self, requests_mock):
        self.cluster.labels = {"octavia_provider": "amphora"}

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            os-endpoint-type=public
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=amphora
            lb-method=ROUND_ROBIN
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_amphora_without_monitor(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_healthcheck": "False",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            os-endpoint-type=public
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=False
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn(self, requests_mock):
        self.cluster.labels = {"octavia_provider": "ovn"}

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            os-endpoint-type=public
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn_with_correct_algorithm(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_algorithm": "SOURCE_IP_PORT",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        assert config == textwrap.dedent(
            """\
            [Global]
            auth-url=http://localhost/v3
            os-endpoint-type=public
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=ovn
            lb-method=SOURCE_IP_PORT
            create-monitor=True
            """
        )

    def test_generate_cloud_controller_manager_config_for_ovn_with_invalid_algorithm(
        self, requests_mock
    ):
        self.cluster.labels = {
            "octavia_provider": "ovn",
            "octavia_lb_algorithm": "ROUND_ROBIN",
        }

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            with pytest.raises(exceptions.InvalidOctaviaLoadBalancerAlgorithm):
                utils.generate_cloud_controller_manager_config(
                    self.context, self.pykube_api, self.cluster
                )

    @pytest.mark.parametrize(
        "endpoint_type,workload_endpoint_type,interface",
        [
            ("publicURL", None, "public"),
            ("internalURL", None, "internal"),
            ("publicURL", "internalURL", "internal"),
            ("internalURL", "publicURL", "public"),
        ],
    )
    def test_generate_cloud_controller_manager_config_endpoint_type(
        self,
        requests_mock,
        capi_client_endpoint_type,
        endpoint_type,
        workload_endpoint_type,
        interface,
    ):
        capi_client_endpoint_type(endpoint_type, workload_endpoint_type)
        self.mock_osc.url_for.side_effect = (
            lambda service_type, interface: f"http://{interface}.localhost/v3"
        )

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_cloud_controller_manager_config(
                self.context, self.pykube_api, self.cluster
            )

        self.mock_osc.url_for.assert_called_once_with(
            service_type="identity", interface=interface
        )
        assert config == textwrap.dedent(
            f"""\
            [Global]
            auth-url=http://{interface}.localhost/v3
            os-endpoint-type={interface}
            region=RegionOne
            application-credential-id=fake_application_credential_id
            application-credential-secret=fake_application_credential_secret
            tls-insecure=false

            [LoadBalancer]
            lb-provider=amphorav2
            lb-method=ROUND_ROBIN
            create-monitor=True
            """
        )


@pytest.fixture
def capi_client_endpoint_type():
    def _set(endpoint_type, workload_endpoint_type=None):
        cfg.CONF.set_override("endpoint_type", endpoint_type, group="capi_client")
        cfg.CONF.set_override(
            "workload_endpoint_type", workload_endpoint_type, group="capi_client"
        )

    yield _set

    cfg.CONF.clear_override("endpoint_type", group="capi_client")
    cfg.CONF.clear_override("workload_endpoint_type", group="capi_client")


@pytest.mark.parametrize(
    "endpoint_type,workload_endpoint_type,interface",
    [
        ("publicURL", None, "public"),
        ("internalURL", None, "internal"),
        ("publicURL", "internalURL", "internal"),
        ("internalURL", "publicURL", "public"),
        ("internalURL", "internal", "internal"),
    ],
)
def test_get_workload_endpoint_interface(
    capi_client_endpoint_type, endpoint_type, workload_endpoint_type, interface
):
    capi_client_endpoint_type(endpoint_type, workload_endpoint_type)

    assert utils.get_workload_endpoint_interface() == interface


class TestGenerateManilaCSICloudConfig:
    @pytest.fixture(autouse=True)
    def setup(self, context, pykube_api, mocker):
        self.context = context
        self.pykube_api = pykube_api

        self.cluster = magnum_test_utils.get_test_cluster(context, labels={})
        self.cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            self.context
        )

        self.mock_osc = mocker.patch(
            "magnum_cluster_api.clients.get_openstack_api"
        ).return_value
        self.mock_osc.url_for.side_effect = (
            lambda service_type, interface: f"http://{interface}.localhost/v3"
        )
        mocker.patch(
            "magnum_cluster_api.utils.magnum_utils.get_openstack_ca",
            return_value="",
        )

    def _response_for_cloud_config_secret(self):
        return responses.Response(
            responses.GET,
            "http://localhost/api/%s/namespaces/%s/%s/%s"
            % (
                pykube.Secret.version,
                "magnum-system",
                pykube.Secret.endpoint,
                utils.get_cluster_api_cloud_config_secret_name(self.cluster),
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

    @pytest.mark.parametrize(
        "endpoint_type,workload_endpoint_type,interface",
        [
            ("publicURL", None, "public"),
            ("internalURL", None, "internal"),
            ("publicURL", "internalURL", "internal"),
            ("internalURL", "publicURL", "public"),
        ],
    )
    def test_generate_manila_csi_cloud_config_endpoint_type(
        self,
        requests_mock,
        capi_client_endpoint_type,
        endpoint_type,
        workload_endpoint_type,
        interface,
    ):
        capi_client_endpoint_type(endpoint_type, workload_endpoint_type)

        with requests_mock as rsps:
            rsps.add(self._response_for_cloud_config_secret())

            config = utils.generate_manila_csi_cloud_config(
                self.context, self.pykube_api, self.cluster
            )

        self.mock_osc.url_for.assert_called_once_with(
            service_type="identity", interface=interface
        )
        assert config == {
            "os-authURL": f"http://{interface}.localhost/v3",
            "os-endpointType": interface,
            "os-region": "RegionOne",
            "os-applicationCredentialID": "fake_application_credential_id",
            "os-applicationCredentialSecret": "fake_application_credential_secret",
            "os-TLSInsecure": "false",
        }


class TestGenerateSystemdProxyConfig:
    def test_with_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context,
            http_proxy="http://proxy.example.com:3128",
            https_proxy="https://proxy.example.com:3128",
            no_proxy="localhost,127.0.0.1",
        )

        config = utils.generate_systemd_proxy_config(cluster)

        assert "[Service]" in config
        assert 'Environment="http_proxy=http://proxy.example.com:3128"' in config
        assert 'Environment="https_proxy=https://proxy.example.com:3128"' in config
        assert 'Environment="no_proxy=localhost,127.0.0.1"' in config

    def test_without_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context, http_proxy=None, https_proxy=None, no_proxy=None
        )

        config = utils.generate_systemd_proxy_config(cluster)

        assert config == ""


class TestGenerateAptProxyConfig:
    def test_with_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context,
            http_proxy="http://proxy.example.com:3128",
            https_proxy="https://proxy.example.com:3128",
        )

        config = utils.generate_apt_proxy_config(cluster)

        assert 'Acquire::http::Proxy "http://proxy.example.com:3128"' in config
        assert 'Acquire::https::Proxy "https://proxy.example.com:3128"' in config

    def test_without_proxy(self, context):
        cluster = magnum_test_utils.get_test_cluster(context, labels={})
        cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
            context, http_proxy=None, https_proxy=None
        )

        config = utils.generate_apt_proxy_config(cluster)

        assert config == ""


@pytest.mark.parametrize("cluster_distro", ["debian", "debian-13"])
def test_get_operating_system_for_debian(context, cluster_distro):
    cluster = magnum_test_utils.get_test_cluster(context, labels={})
    cluster.cluster_template = magnum_test_utils.get_test_cluster_template(
        context,
        cluster_distro=cluster_distro,
    )

    assert utils.get_operating_system(cluster) == "debian"


class TestUtils(base.BaseTestCase):
    """Test case for utils."""

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_uuid(self, mock_get_network):
        context = mock.Mock()
        fixed_network = uuidutils.generate_uuid()

        network = utils.get_fixed_network_id(context, fixed_network)

        mock_get_network.assert_not_called()
        self.assertEqual(fixed_network, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_name(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        network_id = uuidutils.generate_uuid()
        mock_get_network.return_value = network_id

        network = utils.get_fixed_network_id(context, fixed_network)

        mock_get_network.assert_called_once_with(
            context, fixed_network, source="name", target="id", external=False
        )
        self.assertEqual(network_id, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_no_fixed_network(self, mock_get_network):
        context = mock.Mock()

        network = utils.get_fixed_network_id(context, None)

        mock_get_network.assert_not_called()
        self.assertEqual(None, network)

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_missing_network(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        mock_get_network.side_effect = exception.FixedNetworkNotFound(
            network=fixed_network
        )

        self.assertRaises(
            exception.FixedNetworkNotFound,
            utils.get_fixed_network_id,
            context,
            fixed_network,
        )

    @mock.patch("magnum.common.neutron.get_network")
    def test_get_fixed_network_id_with_multiple_networks(self, mock_get_network):
        context = mock.Mock()
        fixed_network = "fake-network"

        mock_get_network.side_effect = exception.Conflict(
            "Multiple networks exist with same name '%s'. Please use the "
            "network ID instead." % fixed_network
        )

        self.assertRaises(
            exception.Conflict,
            utils.get_fixed_network_id,
            context,
            fixed_network,
        )


def test_delete_loadbalancers(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"

    load_balancer = {
        "id": "lb-id",
        "description": "Kubernetes service from cluster cluster-id",
        "provisioning_status": "ACTIVE",
        "vip_port_id": "port-id",
    }
    unrelated_load_balancer = {
        "id": "other-lb-id",
        "description": "unrelated",
        "provisioning_status": "ACTIVE",
        "vip_port_id": "other-port-id",
    }
    octavia_admin_client = mocker.Mock()
    octavia_client = mocker.Mock()
    admin_clients = mocker.Mock()
    admin_clients.octavia.return_value = octavia_admin_client
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [
        load_balancer,
        unrelated_load_balancer,
    ]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_loadbalancers = mocker.patch(
        "magnum_cluster_api.utils.octavia._delete_loadbalancers",
        return_value={"lb-id"},
    )
    wait_for_lb_deleted = mocker.patch(
        "magnum_cluster_api.utils.octavia.wait_for_lb_deleted"
    )

    utils.delete_loadbalancers(ctx, cluster)

    delete_loadbalancers.assert_called_once_with(
        ctx,
        [load_balancer],
        cluster,
        octavia_admin_client,
        remove_fip=True,
    )
    wait_for_lb_deleted.assert_called_once_with(octavia_client, {"lb-id"})


def test_delete_loadbalancers_supports_sdk_load_balancer_proxy(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="ACTIVE",
        vip_port_id="port-id",
    )
    unrelated_load_balancer = types.SimpleNamespace(
        id="other-lb-id",
        description="unrelated",
        provisioning_status="ACTIVE",
        vip_port_id="other-port-id",
    )
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(
            side_effect=[[load_balancer, unrelated_load_balancer], []]
        ),
        delete_load_balancer=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.side_effect = [
        [load_balancer, unrelated_load_balancer]
    ]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client.delete_load_balancer.assert_called_once_with(
        load_balancer,
        ignore_missing=True,
        cascade=True,
    )
    delete_floatingip.assert_called_once_with(ctx, "port-id", cluster)


def test_delete_loadbalancers_skips_pending_sdk_load_balancers(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="PENDING_DELETE",
        vip_port_id="port-id",
    )
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(return_value=[load_balancer]),
        delete_load_balancer=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [load_balancer]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client.delete_load_balancer.assert_not_called()
    delete_floatingip.assert_not_called()


def test_delete_loadbalancers_supports_generic_sdk_proxy(mocker):
    ctx = mocker.Mock()
    cluster = mocker.Mock()
    cluster.uuid = "cluster-id"
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="ACTIVE",
        vip_port_id="port-id",
    )
    octavia_client = types.SimpleNamespace(
        _list=mocker.Mock(side_effect=[[load_balancer], []]),
        _delete=mocker.Mock(),
    )
    admin_clients = mocker.Mock()
    user_clients = mocker.Mock()
    user_clients.octavia.return_value = octavia_client
    user_clients.list_load_balancers.return_value = [load_balancer]
    mocker.patch("magnum_cluster_api.utils.context.get_admin_context")
    mocker.patch(
        "magnum_cluster_api.clients.get_openstack_api",
        side_effect=[admin_clients, user_clients],
    )
    delete_floatingip = mocker.patch(
        "magnum_cluster_api.utils.neutron.delete_floatingip"
    )

    utils.delete_loadbalancers(ctx, cluster)

    octavia_client._delete.assert_called_once_with(
        sdk_load_balancer.LoadBalancer,
        load_balancer,
        ignore_missing=True,
    )
    assert load_balancer.cascade is True
    delete_floatingip.assert_called_once_with(ctx, "port-id", cluster)


def test_wait_for_sdk_loadbalancers_deleted_times_out(mocker):
    lb = types.SimpleNamespace(id="lb-id", provisioning_status="ACTIVE")
    octavia_client = types.SimpleNamespace(
        load_balancers=mocker.Mock(return_value=[lb])
    )
    mocker.patch("magnum_cluster_api.utils.CONF.cluster.pre_delete_lb_timeout", 1)
    mocker.patch("magnum_cluster_api.utils.time.time", side_effect=[0, 0, 2])
    sleep = mocker.patch("magnum_cluster_api.utils.time.sleep")

    with pytest.raises(Exception, match="Timeout waiting for the load balancers"):
        utils._wait_for_sdk_loadbalancers_deleted(octavia_client, {"lb-id"})

    sleep.assert_called_once_with(1)


def test_tpool_wrap_under_eventlet(mocker):
    mocker.patch("eventlet.patcher.is_monkey_patched", return_value=True)

    wrapped = utils.tpool_wrap(mock.sentinel.obj)

    assert isinstance(wrapped, tpool.Proxy)
    assert wrapped._obj is mock.sentinel.obj


def test_tpool_wrap_eventlet_not_patched(mocker):
    # A tpool.Proxy without monkey-patching hangs on calls from every native
    # thread but the first caller, which is how the conductor serves RPC.
    mocker.patch("eventlet.patcher.is_monkey_patched", return_value=False)

    assert utils.tpool_wrap(mock.sentinel.obj) is mock.sentinel.obj


def test_tpool_wrap_eventlet_not_imported(mocker):
    mocker.patch.dict(sys.modules)
    sys.modules.pop("eventlet.patcher", None)

    assert utils.tpool_wrap(mock.sentinel.obj) is mock.sentinel.obj


@pytest.mark.parametrize("network_driver", ["calico", "cilium"])
def test_validate_network_driver_supported(network_driver):
    utils.validate_network_driver(network_driver)


@pytest.mark.parametrize("network_driver", ["flannel", None, ""])
def test_validate_network_driver_unsupported(network_driver):
    with pytest.raises(exceptions.UnsupportedCNI) as exc_info:
        utils.validate_network_driver(network_driver)
    assert exc_info.value.code == 400


@pytest.mark.parametrize(
    "network_driver,labels,expected",
    [
        ("cilium", None, None),
        ("cilium", {}, None),
        ("cilium", {"cilium_tag": None}, None),
        ("cilium", {"cilium_tag": ""}, None),
        ("cilium", {"cilium_tag": "   "}, None),
        ("cilium", {"cilium_tag": "1.19"}, "1.19"),
        ("cilium", {"cilium_tag": "v1.19.11"}, "v1.19.11"),
        ("calico", {"calico_tag": "3.31"}, "3.31"),
        ("calico", {"calico_tag": "v3.31.7"}, "v3.31.7"),
        # Unrelated driver's tag or unknown driver is ignored here
        ("cilium", {"calico_tag": "not-a-version"}, None),
        ("flannel", {"cilium_tag": "not-a-version"}, None),
        (None, {"cilium_tag": "not-a-version"}, None),
    ],
)
def test_validate_cni_tag_valid(network_driver, labels, expected):
    assert utils.validate_cni_tag(network_driver, labels) == expected


@pytest.mark.parametrize(
    "network_driver,tag_key",
    [("cilium", "cilium_tag"), ("calico", "calico_tag")],
)
@pytest.mark.parametrize(
    "bad_value",
    ["latest", "1", "1.2.3.4", "v1.18.0-rc1", "vv1.18", "1..18", 0, False, 1.19],
)
def test_validate_cni_tag_invalid(network_driver, tag_key, bad_value):
    with pytest.raises(exceptions.InvalidCNITag) as exc_info:
        utils.validate_cni_tag(network_driver, {tag_key: bad_value})
    assert exc_info.value.code == 400
    assert str(exc_info.value).split(".", 1)[0] == f"Invalid '{tag_key}' label"


def test_validate_cluster_rejects_invalid_cni_tag(mocker):
    ctx = mocker.Mock()
    cluster = mock.Mock()
    cluster.cluster_template.network_driver = "cilium"
    cluster.labels = {"kube_tag": "v1.33.12", "cilium_tag": "latest"}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    with pytest.raises(exceptions.InvalidCNITag) as exc_info:
        utils.validate_cluster(ctx, cluster, master_count=1)
    assert exc_info.value.code == 400


def test_validate_cluster_upgrade_cni_rules():
    cluster = mock.Mock()
    cluster.cluster_template = mock.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.33.12", "cilium_tag": "1.18"}
    )
    cluster.labels = {"kube_tag": "v1.33.12", "cilium_tag": "1.18"}

    # Switching CNI driver is rejected with HTTP 400 NotSupported
    calico_ct = mock.Mock(network_driver="calico", labels={"kube_tag": "v1.34.8"})
    with pytest.raises(exception.NotSupported) as exc_info:
        utils.validate_cluster_upgrade(cluster, calico_ct)
    assert exc_info.value.code == 400

    # Malformed tag on target template is rejected with HTTP 400 InvalidCNITag
    bad_target_ct = mock.Mock(
        network_driver="cilium",
        labels={"kube_tag": "v1.34.8", "cilium_tag": "1.19.0-rc1"},
    )
    with pytest.raises(exceptions.InvalidCNITag) as exc_info:
        utils.validate_cluster_upgrade(cluster, bad_target_ct)
    assert exc_info.value.code == 400

    # Upgrading to auto-managed template clears inherited pin cleanly
    auto_ct = mock.Mock(network_driver="cilium", labels={"kube_tag": "v1.34.8"})
    updated = utils.validate_cluster_upgrade(cluster, auto_ct)
    assert updated == {"kube_tag": "v1.34.8"}

    # Invalid explicit cluster-level pin that survives upgrade is rejected
    cluster.cluster_template = mock.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.33.12"}
    )
    cluster.labels = {"kube_tag": "v1.33.12", "cilium_tag": "invalid-pin"}
    with pytest.raises(exceptions.InvalidCNITag):
        utils.validate_cluster_upgrade(cluster, auto_ct)

    # Explicit empty string on target template clears the invalid cluster pin
    clear_ct = mock.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.34.8", "cilium_tag": ""}
    )
    assert utils.validate_cluster_upgrade(cluster, clear_ct) == {"kube_tag": "v1.34.8"}

    # Explicit valid pin on target template overrides the invalid cluster pin
    pin_ct = mock.Mock(
        network_driver="cilium", labels={"kube_tag": "v1.34.8", "cilium_tag": "1.19"}
    )
    assert utils.validate_cluster_upgrade(cluster, pin_ct) == {
        "kube_tag": "v1.34.8",
        "cilium_tag": "1.19",
    }


@pytest.mark.parametrize(
    "kube_tag", ["v1.31.0", "v1.35.5", "v1.36.0-rc.1", "v1.31.0+k3s1"]
)
def test_validate_kube_tag_present(kube_tag):
    assert utils.validate_kube_tag({"kube_tag": kube_tag}) == kube_tag


@pytest.mark.parametrize("labels", [None, {}, {"kube_tag": ""}, {"kube_tag": None}])
def test_validate_kube_tag_missing(labels):
    with pytest.raises(exceptions.KubeTagRequired) as exc_info:
        utils.validate_kube_tag(labels)
    assert exc_info.value.code == 400
    assert (
        str(exc_info.value).split(".", 1)[0] == "Cluster label 'kube_tag' is required"
    )
    assert utils.validate_kube_tag(labels, required=False) is None


@pytest.mark.parametrize(
    "kube_tag",
    [
        "1.31.0",
        "v1.31",
        "not-a-semver",
        "vfoo",
        " ",
        " v1.31.0",
        "v1.31.0\n",
        0,
        False,
        123,
    ],
)
def test_validate_kube_tag_invalid(kube_tag):
    with pytest.raises(exceptions.InvalidKubeTag) as exc_info:
        utils.validate_kube_tag({"kube_tag": kube_tag})
    assert exc_info.value.code == 400
    assert str(exc_info.value).split(".", 1)[0] == "Invalid 'kube_tag' label"
    with pytest.raises(exceptions.InvalidKubeTag):
        utils.validate_kube_tag({"kube_tag": kube_tag}, required=False)


def test_validate_cluster_uses_explicit_master_count(mocker):
    ctx = mocker.Mock()
    cluster = mock.Mock()
    cluster.cluster_template.network_driver = "calico"
    cluster.labels = {"kube_tag": "v1.31.0"}
    cluster.master_count = 0
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    utils.validate_cluster(ctx, cluster, master_count=3)

    for bad_count in (0, -1, 2):
        with pytest.raises(exceptions.ClusterMasterCountEven) as exc_info:
            utils.validate_cluster(ctx, cluster, master_count=bad_count)
        assert exc_info.value.code == 400

    cluster.master_count = 1
    utils.validate_cluster(ctx, cluster)


def test_validate_cluster_missing_kube_tag(mocker):
    ctx = mocker.Mock()
    cluster = mock.Mock()
    cluster.cluster_template.network_driver = "cilium"
    cluster.labels = {}
    cluster.master_count = 1
    cluster.fixed_network = None
    cluster.fixed_subnet = None

    with pytest.raises(exceptions.KubeTagRequired):
        utils.validate_cluster(ctx, cluster, master_count=1)


@pytest.mark.parametrize("name", ["default-worker", "pool.1", "a"])
def test_validate_nodegroup_name_valid(name):
    ng = mock.Mock()
    ng.name = name
    utils.validate_nodegroup_name(ng)


@pytest.mark.parametrize(
    "name", ["Invalid_Name", "invalid_name", "a@b", "-bad", "bad-"]
)
def test_validate_nodegroup_name_invalid(name):
    ng = mock.Mock()
    ng.name = name
    with pytest.raises(exceptions.MachineInvalidName) as exc_info:
        utils.validate_nodegroup_name(ng)
    assert exc_info.value.code == 400
