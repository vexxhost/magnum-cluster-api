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
from openstack.compute.v2 import flavor as sdk_flavor
from openstack.load_balancer.v2 import load_balancer as sdk_load_balancer
from oslo_serialization import base64, jsonutils
from oslo_utils import uuidutils
from oslotest import base

from magnum_cluster_api import exceptions, utils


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

        mock_get_openstack_api = mocker.patch(
            "magnum_cluster_api.clients.get_openstack_api"
        ).return_value
        mock_get_openstack_api.url_for.return_value = "http://localhost/v3"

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


class TestGetDefaultBootVolumeSize(base.BaseTestCase):
    def _cluster(self, server_type):
        cluster = mock.Mock()
        cluster.cluster_template = mock.Mock(server_type=server_type)
        return cluster

    def test_vm_returns_passed_default(self):
        cluster = self._cluster("vm")
        self.assertEqual(20, utils.get_default_boot_volume_size(cluster, 20))

    def test_bm_returns_zero(self):
        cluster = self._cluster("bm")
        self.assertEqual(0, utils.get_default_boot_volume_size(cluster, 20))

    def test_bm_ignores_nonzero_default(self):
        cluster = self._cluster("bm")
        self.assertEqual(0, utils.get_default_boot_volume_size(cluster, 100))

    def test_missing_server_type_attr_falls_back_to_vm(self):
        cluster = mock.Mock()
        cluster.cluster_template = object()  # no server_type attr
        self.assertEqual(20, utils.get_default_boot_volume_size(cluster, 20))


class TestValidateBaremetalFlavors(base.BaseTestCase):
    def _baremetal_extra_specs(self, resource_class="BAREMETAL"):
        return {
            f"resources:CUSTOM_{resource_class}": "1",
            "resources:VCPU": "0",
            "resources:MEMORY_MB": "0",
            "resources:DISK_GB": "0",
        }

    def _flavor(self, extra_specs):
        return sdk_flavor.Flavor(extra_specs=extra_specs)

    def _cluster(self, server_type, master="bm-master", worker="bm-worker"):
        cluster = mock.Mock()
        cluster.cluster_template = mock.Mock(server_type=server_type)
        cluster.master_flavor_id = master
        cluster.flavor_id = worker
        return cluster

    def _client(self, lookup_results):
        cli = mock.Mock()

        def _list():
            return list(lookup_results.values())

        cli.list_flavors.side_effect = _list
        cli.compute.return_value.fetch_flavor_extra_specs.side_effect = (
            lambda flavor: flavor
        )
        # lookup_flavor matches by name or id
        for name, flavor in lookup_results.items():
            flavor.name = name
            flavor.id = name
        return cli

    def test_is_baremetal_flavor_true_for_custom_resource_class(self):
        flavor = self._flavor(self._baremetal_extra_specs())
        self.assertTrue(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_false_without_standard_resource_zeros(self):
        flavor = self._flavor({"resources:CUSTOM_BAREMETAL": "1"})
        self.assertFalse(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_false_with_standard_resource_request(self):
        extra_specs = self._baremetal_extra_specs()
        extra_specs["resources:VCPU"] = "1"
        flavor = self._flavor(extra_specs)
        self.assertFalse(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_false_for_empty_extra_specs(self):
        flavor = self._flavor({})
        self.assertFalse(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_false_for_unrelated_extra_specs(self):
        flavor = self._flavor({"hw:cpu_policy": "dedicated"})
        self.assertFalse(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_accepts_sdk_extra_specs(self):
        flavor = sdk_flavor.Flavor(extra_specs=self._baremetal_extra_specs("BM_GPU"))
        self.assertTrue(utils._is_baremetal_flavor(flavor))

    def test_is_baremetal_flavor_false_without_extra_specs(self):
        self.assertFalse(utils._is_baremetal_flavor(sdk_flavor.Flavor()))

    def test_validator_noop_for_vm_template(self):
        cluster = self._cluster("vm")
        cli = mock.Mock()
        utils.validate_baremetal_flavors(cli, cluster)
        cli.list_flavors.assert_not_called()

    def test_validator_passes_when_both_flavors_are_baremetal(self):
        cluster = self._cluster("bm")
        cli = self._client(
            {
                "bm-master": self._flavor(self._baremetal_extra_specs()),
                "bm-worker": self._flavor(self._baremetal_extra_specs("BM_GPU")),
            }
        )
        utils.validate_baremetal_flavors(cli, cluster)

    def test_validator_fetches_specs_missing_from_flavor_list(self):
        cluster = self._cluster("bm")
        cli = self._client(
            {
                "bm-master": sdk_flavor.Flavor(),
                "bm-worker": sdk_flavor.Flavor(),
            }
        )
        cli.compute.return_value.fetch_flavor_extra_specs.side_effect = lambda flavor: (
            sdk_flavor.Flavor(
                id=flavor.id,
                name=flavor.name,
                extra_specs=self._baremetal_extra_specs(),
            )
        )

        utils.validate_baremetal_flavors(cli, cluster)

    def test_validator_rejects_virtual_master_flavor(self):
        cluster = self._cluster("bm", master="m1.small", worker="bm-worker")
        cli = self._client(
            {
                "m1.small": self._flavor({}),
                "bm-worker": self._flavor(self._baremetal_extra_specs()),
            }
        )
        with pytest.raises(exception.InvalidParameterValue) as excinfo:
            utils.validate_baremetal_flavors(cli, cluster)
        assert "master_flavor_id" in str(excinfo.value)
        assert "m1.small" in str(excinfo.value)

    def test_validator_rejects_virtual_worker_flavor(self):
        cluster = self._cluster("bm", master="bm-master", worker="m1.small")
        cli = self._client(
            {
                "bm-master": self._flavor(self._baremetal_extra_specs()),
                "m1.small": self._flavor({}),
            }
        )
        with pytest.raises(exception.InvalidParameterValue) as excinfo:
            utils.validate_baremetal_flavors(cli, cluster)
        assert "flavor_id" in str(excinfo.value)

    def test_nodegroup_validator_rejects_virtual_flavor_override(self):
        cluster = self._cluster("bm")
        nodegroup = mock.Mock(name="gpu", flavor_id="m1.small")
        nodegroup.name = "gpu"
        cli = self._client({"m1.small": self._flavor({})})

        with mock.patch(
            "magnum_cluster_api.utils.clients.get_openstack_api",
            return_value=cli,
        ):
            with pytest.raises(exception.InvalidParameterValue) as excinfo:
                utils.validate_nodegroup(
                    nodegroup,
                    ctx=mock.sentinel.context,
                    cluster=cluster,
                )

        assert "nodegroup 'gpu' flavor_id" in str(excinfo.value)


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
