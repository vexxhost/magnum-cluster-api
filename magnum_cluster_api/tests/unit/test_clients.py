# Copyright (c) 2026 VEXXHOST, Inc.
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

import types

import keystoneauth1.exceptions.http as keystone_http
import openstack.exceptions as sdk_exceptions
import pytest
from magnum.common import exception as magnum_exception

from magnum_cluster_api import clients


def make_openstack_clients(mocker, **client_factories):
    osc = clients.OpenStackClients.__new__(clients.OpenStackClients)
    for name, client in client_factories.items():
        setattr(osc, name, mocker.Mock(return_value=client))
    return osc


def test_create_application_credential_legacy(mocker):
    credential = types.SimpleNamespace(id="app-cred-id", secret="secret")
    manager = types.SimpleNamespace(create=mocker.Mock(return_value=credential))
    identity = types.SimpleNamespace(application_credentials=manager)
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    result = osc.create_application_credential(
        user_id="user-id",
        name="cluster-id",
        description="Magnum cluster",
    )

    assert result == credential
    manager.create.assert_called_once_with(
        user="user-id",
        name="cluster-id",
        description="Magnum cluster",
    )


def test_create_application_credential_sdk(mocker):
    credential = types.SimpleNamespace(id="app-cred-id", secret="secret")
    identity = types.SimpleNamespace(
        create_application_credential=mocker.Mock(return_value=credential)
    )
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    result = osc.create_application_credential(
        user_id="user-id",
        name="cluster-id",
        description="Magnum cluster",
    )

    assert result == credential
    identity.create_application_credential.assert_called_once_with(
        user="user-id",
        name="cluster-id",
        description="Magnum cluster",
    )


def test_delete_application_credential_legacy(mocker):
    credential = types.SimpleNamespace(delete=mocker.Mock())
    manager = types.SimpleNamespace(find=mocker.Mock(return_value=credential))
    identity = types.SimpleNamespace(application_credentials=manager)
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    osc.delete_application_credential(user_id="user-id", name="cluster-id")

    manager.find.assert_called_once_with(name="cluster-id", user="user-id")
    credential.delete.assert_called_once_with()


def test_delete_application_credential_sdk(mocker):
    credential = types.SimpleNamespace(id="app-cred-id")
    identity = types.SimpleNamespace(
        find_application_credential=mocker.Mock(return_value=credential),
        delete_application_credential=mocker.Mock(),
    )
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    osc.delete_application_credential(user_id="user-id", name="cluster-id")

    identity.find_application_credential.assert_called_once_with(
        "user-id", "cluster-id"
    )
    identity.delete_application_credential.assert_called_once_with(
        "user-id", credential
    )


def test_delete_application_credential_sdk_missing(mocker):
    identity = types.SimpleNamespace(
        find_application_credential=mocker.Mock(return_value=None),
        delete_application_credential=mocker.Mock(),
    )
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    osc.delete_application_credential(user_id="user-id", name="cluster-id")

    identity.find_application_credential.assert_called_once_with(
        "user-id", "cluster-id"
    )
    identity.delete_application_credential.assert_not_called()


def test_is_service_enabled_legacy(mocker):
    manager = types.SimpleNamespace(
        list=mocker.Mock(return_value=[types.SimpleNamespace(enabled=True)])
    )
    identity = types.SimpleNamespace(services=manager)
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    assert osc.is_service_enabled("block-storage")
    manager.list.assert_called_once_with(type="block-storage")


def test_is_service_enabled_sdk(mocker):
    identity = types.SimpleNamespace(
        services=mocker.Mock(return_value=[types.SimpleNamespace(is_enabled=True)])
    )
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(client=identity)
    )

    assert osc.is_service_enabled("block-storage")
    identity.services.assert_called_once_with(type="block-storage")


def test_list_volume_types_and_default_legacy(mocker):
    volume_type = types.SimpleNamespace(name="fast")
    default_volume_type = types.SimpleNamespace(name="__DEFAULT__")
    manager = types.SimpleNamespace(
        list=mocker.Mock(return_value=[volume_type]),
        default=mocker.Mock(return_value=default_volume_type),
    )
    cinder = types.SimpleNamespace(volume_types=manager)
    osc = make_openstack_clients(mocker, cinder=cinder)

    assert osc.list_volume_types() == [volume_type]
    assert osc.get_default_volume_type() == default_volume_type
    manager.list.assert_called_once_with()
    manager.default.assert_called_once_with()


def test_list_volume_types_and_default_sdk(mocker):
    volume_type = types.SimpleNamespace(name="fast")
    response = types.SimpleNamespace(
        status_code=200,
        json=mocker.Mock(return_value={"volume_type": {"name": "__DEFAULT__"}}),
    )
    cinder = types.SimpleNamespace(
        types=mocker.Mock(return_value=[volume_type]),
        get=mocker.Mock(return_value=response),
    )
    osc = make_openstack_clients(mocker, cinder=cinder)

    assert osc.list_volume_types() == [volume_type]
    assert osc.get_default_volume_type().name == "__DEFAULT__"
    cinder.types.assert_called_once_with()
    cinder.get.assert_called_once_with("/types/default")


def test_default_volume_type_falls_back_for_sdk_not_found(mocker):
    volume_type = types.SimpleNamespace(name="fallback")
    response = types.SimpleNamespace(
        status_code=404,
        raise_for_status=mocker.Mock(),
    )
    cinder = types.SimpleNamespace(
        types=mocker.Mock(return_value=[volume_type]),
        get=mocker.Mock(return_value=response),
    )
    osc = make_openstack_clients(mocker, cinder=cinder)

    assert osc.get_default_volume_type() is volume_type
    response.raise_for_status.assert_not_called()


def test_default_volume_type_raises_unexpected_sdk_response(mocker):
    response = types.SimpleNamespace(
        status_code=500,
        raise_for_status=mocker.Mock(side_effect=RuntimeError("boom")),
    )
    cinder = types.SimpleNamespace(
        types=mocker.Mock(),
        get=mocker.Mock(return_value=response),
    )
    osc = make_openstack_clients(mocker, cinder=cinder)

    try:
        osc.get_default_volume_type()
    except RuntimeError as exc:
        assert str(exc) == "boom"
    else:
        raise AssertionError("expected RuntimeError")
    response.raise_for_status.assert_called_once_with()


def test_compute_builds_sdk_proxy_from_nova_options(mocker):
    connection = mocker.patch("openstack.connection.Connection")
    osc = make_openstack_clients(
        mocker, keystone=types.SimpleNamespace(session=mocker.sentinel.session)
    )
    osc._compute = None
    osc.url_for = mocker.Mock(return_value="https://nova.example.com/v2.1")
    mocker.patch.object(
        osc,
        "_get_client_option",
        side_effect=lambda client, option: f"{client}-{option}",
    )

    assert osc.compute() is connection.return_value.compute
    assert osc.compute() is connection.return_value.compute

    osc.url_for.assert_called_once_with(
        service_type="compute",
        interface="nova-endpoint_type",
        region_name="nova-region_name",
    )
    connection.assert_called_once_with(
        session=mocker.sentinel.session,
        compute_endpoint_override="https://nova.example.com/v2.1",
    )


def test_compute_ignores_magnum_nova_client(mocker):
    # On Magnum 2026.1 and older, nova() returns novaclient.
    compute = mocker.Mock(
        flavors=mocker.Mock(return_value=iter([mocker.sentinel.flavor])),
        server_groups=mocker.Mock(return_value=iter([mocker.sentinel.server_group])),
    )
    osc = make_openstack_clients(mocker, compute=compute, nova=mocker.sentinel.nova)

    assert osc.list_flavors() == [mocker.sentinel.flavor]
    assert osc.list_server_groups(all_projects=True) == [mocker.sentinel.server_group]
    osc.create_server_group("name", ["soft-anti-affinity"])
    osc.delete_server_group("server-group")

    osc.nova.assert_not_called()
    compute.flavors.assert_called_once_with()
    compute.server_groups.assert_called_once_with(all_projects=True)
    compute.create_server_group.assert_called_once_with(
        name="name", policies=["soft-anti-affinity"]
    )
    compute.delete_server_group.assert_called_once_with(
        "server-group", ignore_missing=True
    )


def test_get_server_group_members_quota_limit(mocker):
    absolute_limits = types.SimpleNamespace(server_group_members=10)
    compute = types.SimpleNamespace(
        get_limits=mocker.Mock(
            return_value=types.SimpleNamespace(absolute=absolute_limits)
        )
    )
    osc = make_openstack_clients(mocker, compute=compute)

    assert osc.get_server_group_members_quota_limit("project-id") == 10

    compute.get_limits.assert_called_once_with(tenant_id="project-id")


def test_get_server_group_members_quota_limit_for_context_project(mocker):
    absolute_limits = types.SimpleNamespace(server_group_members=10)
    compute = types.SimpleNamespace(
        get_limits=mocker.Mock(
            return_value=types.SimpleNamespace(absolute=absolute_limits)
        )
    )
    osc = make_openstack_clients(mocker, compute=compute)

    assert osc.get_server_group_members_quota_limit() == 10

    compute.get_limits.assert_called_once_with()


@pytest.mark.parametrize(
    "limits_response",
    [
        None,
        types.SimpleNamespace(absolute=None),
        types.SimpleNamespace(
            absolute=types.SimpleNamespace(server_group_members=None)
        ),
    ],
)
def test_get_server_group_members_quota_limit_handles_missing_limits(
    mocker, limits_response
):
    compute = types.SimpleNamespace(
        get_limits=mocker.Mock(return_value=limits_response)
    )
    osc = make_openstack_clients(mocker, compute=compute)

    assert osc.get_server_group_members_quota_limit() is None


@pytest.mark.parametrize(
    "error",
    [
        sdk_exceptions.ForbiddenException(message="forbidden"),
        sdk_exceptions.HttpException(
            message="unauthorized",
            response=types.SimpleNamespace(
                status_code=401, headers={}, text="unauthorized"
            ),
        ),
        keystone_http.Forbidden("forbidden"),
        keystone_http.Unauthorized("unauthorized"),
    ],
)
def test_get_server_group_members_quota_limit_maps_auth_errors(mocker, error):
    compute = types.SimpleNamespace(get_limits=mocker.Mock(side_effect=error))
    osc = make_openstack_clients(mocker, compute=compute)

    with pytest.raises(magnum_exception.AuthorizationFailure) as exc_info:
        osc.get_server_group_members_quota_limit("other-project")

    assert exc_info.value.code == 403


def test_get_server_group_members_quota_limit_propagates_server_errors(mocker):
    error = sdk_exceptions.HttpException(
        message="unavailable",
        response=types.SimpleNamespace(status_code=503, headers={}, text="unavailable"),
    )
    compute = types.SimpleNamespace(get_limits=mocker.Mock(side_effect=error))
    osc = make_openstack_clients(mocker, compute=compute)

    with pytest.raises(sdk_exceptions.HttpException):
        osc.get_server_group_members_quota_limit()


def test_load_balancers_legacy(mocker):
    octavia = types.SimpleNamespace(
        load_balancer_list=mocker.Mock(
            return_value={
                "loadbalancers": [
                    {
                        "id": "lb-id",
                        "description": "Kubernetes service from cluster cluster-id",
                        "provisioning_status": "ACTIVE",
                        "vip_port_id": "port-id",
                    }
                ]
            }
        ),
    )
    osc = make_openstack_clients(mocker, octavia=octavia)

    load_balancers = osc.list_load_balancers()

    assert load_balancers[0]["id"] == "lb-id"
    assert load_balancers[0]["vip_port_id"] == "port-id"
    octavia.load_balancer_list.assert_called_once_with()


def test_load_balancers_sdk(mocker):
    load_balancer = types.SimpleNamespace(
        id="lb-id",
        description="Kubernetes service from cluster cluster-id",
        provisioning_status="ACTIVE",
        vip_port_id="port-id",
    )
    octavia = types.SimpleNamespace(
        load_balancers=mocker.Mock(return_value=[load_balancer]),
    )
    osc = make_openstack_clients(mocker, octavia=octavia)

    assert osc.list_load_balancers() == [load_balancer]

    octavia.load_balancers.assert_called_once_with()
