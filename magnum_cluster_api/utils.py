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

import json
import re
import string
import sys
import textwrap
import time
import typing

import pykube  # type: ignore
import semver
import shortuuid
import yaml
from magnum import objects as magnum_objects  # type: ignore
from magnum.api import attr_validator  # type: ignore
from magnum.common import context, exception, neutron, octavia  # type: ignore
from magnum.common import utils as magnum_utils
from openstack.compute.v2 import flavor as sdk_flavor  # type: ignore
from openstack.load_balancer.v2 import (
    load_balancer as sdk_load_balancer,  # type: ignore
)
from oslo_config import cfg  # type: ignore
from oslo_serialization import base64  # type: ignore
from oslo_utils import strutils, uuidutils  # type: ignore
from tenacity import retry, retry_if_exception_type

from magnum_cluster_api import clients
from magnum_cluster_api import exceptions as mcapi_exceptions
from magnum_cluster_api import image_utils, images, objects
from magnum_cluster_api.cache import ServerGroupCache

AVAILABLE_OPERATING_SYSTEMS = ["ubuntu", "debian", "flatcar", "rockylinux"]
DEFAULT_SERVER_GROUP_POLICIES = ["soft-anti-affinity"]
AVAILABLE_SERVER_GROUP_POLICIES = [
    "affinity",
    "anti-affinity",
    "soft-affinity",
    "soft-anti-affinity",
]
CONF = cfg.CONF


g_server_group_cache = ServerGroupCache()


_T = typing.TypeVar("_T")


def concurrency_mode_threading() -> bool:
    """Return True when Magnum runs on native threads instead of eventlet.

    Magnum 2026.1 and older monkey-patch their services with eventlet, while
    2026.2 dropped eventlet and runs on native threads. This driver supports
    both, and it does not own the patching, so it reads eventlet's patcher
    state. If eventlet was never imported, nothing has been patched, and
    eventlet is not imported here either.
    """
    patcher = sys.modules.get("eventlet.patcher")
    return patcher is None or not patcher.is_monkey_patched("thread")


def tpool_wrap(obj: _T) -> _T:
    """Keep blocking calls on obj from stalling the conductor.

    Under eventlet, a blocking call made on the hub stops every green thread,
    so obj is wrapped in tpool.Proxy and its methods run on eventlet's native
    thread pool. On native threads obj is returned unchanged: tpool delivers
    results through the hub of the thread that first used the pool, so a call
    from any other native thread would never return. This matches
    nova.utils.tpool_wrap and cinder.utils.tpool_wrap.
    """
    if concurrency_mode_threading():
        return obj

    from eventlet import tpool  # type: ignore

    return typing.cast(_T, tpool.Proxy(obj))


def get_cluster_api_cloud_config_secret_name(cluster: magnum_objects.Cluster) -> str:
    return f"{cluster.stack_id}-cloud-config"


def get_or_generate_cluster_api_cloud_config_secret_name(
    api: pykube.HTTPClient, cluster: magnum_objects.Cluster
) -> str:
    return f"{get_or_generate_cluster_api_name(api, cluster)}-cloud-config"


def get_or_generate_cluster_api_name(
    api: pykube.HTTPClient, cluster: magnum_objects.Cluster
) -> str:
    if cluster.stack_id is None:
        cluster.stack_id = generate_cluster_api_name(api)
        cluster.save()
    return cluster.stack_id


@retry(retry=retry_if_exception_type(exception.Conflict))
def generate_cluster_api_name(
    api: pykube.HTTPClient,
) -> str:
    alphabet = string.ascii_lowercase + string.digits
    su = shortuuid.ShortUUID(alphabet=alphabet)

    name = "kube-%s" % (su.random(length=5))
    if cluster_exists(api, name):
        raise exception.Conflict("Generated name already exists")
    return name


def cluster_exists(api: pykube.HTTPClient, name: str) -> bool:
    try:
        objects.Cluster.objects(api, namespace="magnum-system").get(name=name)
        return True
    except pykube.exceptions.ObjectDoesNotExist:
        return False


def get_capi_client_ca_cert() -> str:
    ca_file = CONF.capi_client.ca_file

    if ca_file:
        with open(ca_file) as fd:
            return fd.read()
    else:
        return ""


def generate_cloud_controller_manager_config(
    ctx: context.RequestContext,
    api: pykube.HTTPClient,
    cluster: magnum_objects.Cluster,
) -> str:
    """
    Generate coniguration for openstack-cloud-controller-manager if it does
    already exist.
    """

    osc = clients.get_openstack_api(ctx)
    data = pykube.Secret.objects(api, namespace="magnum-system").get_by_name(
        get_cluster_api_cloud_config_secret_name(cluster)
    )
    clouds_yaml = base64.decode_as_text(data.obj["data"]["clouds.yaml"])
    cloud_config = yaml.safe_load(clouds_yaml)

    octavia_provider = cluster.labels.get("octavia_provider", "amphorav2")
    octavia_lb_algorithm = cluster.labels.get("octavia_lb_algorithm")
    octavia_lb_healthcheck = cluster.labels.get("octavia_lb_healthcheck", True)

    if octavia_provider in ("amphora", "amphorav2") and octavia_lb_algorithm is None:
        octavia_lb_algorithm = "ROUND_ROBIN"
    elif octavia_provider == "ovn" and octavia_lb_algorithm is None:
        octavia_lb_algorithm = "SOURCE_IP_PORT"
    elif octavia_provider == "ovn" and octavia_lb_algorithm != "SOURCE_IP_PORT":
        raise mcapi_exceptions.InvalidOctaviaLoadBalancerAlgorithm(
            octavia_lb_algorithm=octavia_lb_algorithm
        )

    return textwrap.dedent(
        f"""\
        [Global]
        auth-url={osc.url_for(service_type="identity", interface="public")}
        region={cloud_config["clouds"]["default"]["region_name"]}
        application-credential-id={cloud_config["clouds"]["default"]["auth"]["application_credential_id"]}
        application-credential-secret={cloud_config["clouds"]["default"]["auth"]["application_credential_secret"]}
        tls-insecure={"false" if CONF.drivers.verify_ca else "true"}
        {"ca-file=/etc/config/ca.crt" if magnum_utils.get_openstack_ca() else ""}
        [LoadBalancer]
        lb-provider={octavia_provider}
        lb-method={octavia_lb_algorithm}
        create-monitor={octavia_lb_healthcheck}
        """
    )


def generate_manila_csi_cloud_config(
    ctx: context.RequestContext,
    api: pykube.HTTPClient,
    cluster: magnum_objects.Cluster,
) -> dict[str, str]:
    """
    Generate coniguration of Openstack authentication  for manila csi
    """
    osc = clients.get_openstack_api(ctx)
    data = pykube.Secret.objects(api, namespace="magnum-system").get_by_name(
        get_cluster_api_cloud_config_secret_name(cluster)
    )
    clouds_yaml = base64.decode_as_text(data.obj["data"]["clouds.yaml"])
    cloud_config = yaml.safe_load(clouds_yaml)

    config = {
        "os-authURL": osc.url_for(service_type="identity", interface="public"),
        "os-region": cloud_config["clouds"]["default"]["region_name"],
        "os-applicationCredentialID": cloud_config["clouds"]["default"]["auth"][
            "application_credential_id"
        ],
        "os-applicationCredentialSecret": cloud_config["clouds"]["default"]["auth"][
            "application_credential_secret"
        ],
        "os-TLSInsecure": (
            ("false" if CONF.drivers.verify_ca else "true")
            if cloud_config["clouds"]["default"]["verify"]
            else "true"
        ),
    }

    if magnum_utils.get_openstack_ca():
        config["os-certAuthorityPath"] = "/etc/config/ca.crt"

    return config


def get_kube_tag(cluster: magnum_objects.Cluster) -> str:
    return cluster.labels.get("kube_tag", "v1.25.3")


def get_auto_scaling_enabled(cluster: magnum_objects.Cluster) -> bool:
    return get_cluster_label_as_bool(cluster, "auto_scaling_enabled", False)


def get_auto_healing_enabled(cluster: magnum_objects.Cluster) -> bool:
    return get_cluster_label_as_bool(cluster, "auto_healing_enabled", True)


def get_cluster_container_infra_prefix(cluster: magnum_objects.Cluster) -> str:
    return cluster.labels.get("container_infra_prefix", "")


def get_cluster_floating_ip_disabled(cluster: magnum_objects.Cluster) -> bool:
    return not get_cluster_label_as_bool(cluster, "master_lb_floating_ip_enabled", True)


def get_cluster_managed_security_groups_enabled(
    cluster: magnum_objects.Cluster,
) -> bool:
    server_type = getattr(cluster.cluster_template, "server_type", "vm")
    return get_cluster_label_as_bool(
        cluster,
        "managed_security_groups_enabled",
        server_type != "bm",
    )


def generate_containerd_config(
    cluster: magnum_objects.Cluster,
):
    image_repository = get_cluster_container_infra_prefix(cluster)
    sandbox_image = image_utils.get_image(images.PAUSE, image_repository)

    return textwrap.dedent(
        """\
        # Use config version 2 to enable new configuration fields.
        # Config file is parsed as version 1 by default.
        version = 2

        imports = ["/etc/containerd/conf.d/*.toml"]

        [plugins]
        [plugins."io.containerd.grpc.v1.cri"]
            sandbox_image = "{sandbox_image}"
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc]
            runtime_type = "io.containerd.runc.v2"
        [plugins."io.containerd.grpc.v1.cri".containerd.runtimes.runc.options]
            SystemdCgroup = true
        """
    ).format(sandbox_image=sandbox_image)


def generate_systemd_proxy_config(cluster: magnum_objects.Cluster):
    if (
        cluster.cluster_template.http_proxy is not None
        or cluster.cluster_template.https_proxy is not None
    ):
        return textwrap.dedent(
            """\
            [Service]
            Environment="http_proxy={http_proxy}"
            Environment="HTTP_PROXY={http_proxy}"
            Environment="https_proxy={https_proxy}"
            Environment="HTTPS_PROXY={https_proxy}"
            Environment="no_proxy={no_proxy}"
            Environment="NO_PROXY={no_proxy}"
            """
        ).format(
            http_proxy=cluster.cluster_template.http_proxy,
            https_proxy=cluster.cluster_template.https_proxy,
            no_proxy=cluster.cluster_template.no_proxy,
        )
    else:
        return ""


def generate_apt_proxy_config(cluster: magnum_objects.Cluster):
    if (
        cluster.cluster_template.http_proxy is not None
        or cluster.cluster_template.https_proxy is not None
    ):
        return textwrap.dedent(
            """\
            Acquire::http::Proxy "{http_proxy}";
            Acquire::https::Proxy "{https_proxy}";
            """
        ).format(
            http_proxy=cluster.cluster_template.http_proxy,
            https_proxy=cluster.cluster_template.https_proxy,
        )
    else:
        return ""


def get_node_group_max_node_count(
    node_group: magnum_objects.NodeGroup,
) -> int:
    if node_group.max_node_count is None:
        return get_node_group_label_as_int(
            node_group,
            "max_node_count",
            node_group.min_node_count + 1,
        )
    return node_group.max_node_count


def get_node_group_label_as_bool(
    node_group: magnum_objects.NodeGroup,
    key: str,
    default: bool,
) -> bool:
    value = node_group.labels.get(key, default)
    return strutils.bool_from_string(value, strict=True)


def get_node_group_label_as_int(
    node_group: magnum_objects.NodeGroup,
    key: str,
    default: int,
) -> int:
    value = node_group.labels.get(key, str(default))
    return strutils.validate_integer(value, key)


def get_cluster_label_as_int(
    cluster: magnum_objects.Cluster, key: str, default: int
) -> int:
    value = cluster.labels.get(key, default)
    return strutils.validate_integer(value, key)


def get_default_boot_volume_size(cluster: magnum_objects.Cluster, default: int) -> int:
    """Return the boot_volume_size default appropriate for the cluster.

    Baremetal nodes (server_type=bm) boot from the local disk via Ironic
    and cannot use a Cinder root volume; defaulting to a non-zero size
    causes the OpenStackMachineTemplate to request a Cinder volume that
    Ironic refuses to attach. Default to 0 in that case so the chart
    omits ``rootVolume`` and the machine boots from local disk.

    Operators can still override explicitly by setting
    ``boot_volume_size`` on the cluster_template/cluster/node_group.
    """
    server_type = "vm"
    if hasattr(cluster, "obj_attr_is_set") and cluster.obj_attr_is_set(
        "cluster_template"
    ):
        server_type = getattr(cluster.cluster_template, "server_type", "vm")
    elif not hasattr(cluster, "obj_attr_is_set"):
        server_type = getattr(
            getattr(cluster, "cluster_template", None), "server_type", "vm"
        )
    if server_type == "bm":
        return 0
    return default


def get_cluster_label_as_bool(
    cluster: magnum_objects.Cluster, key: str, default: bool
) -> bool:
    value = cluster.labels.get(key, default)
    return strutils.bool_from_string(value, strict=True)


def delete_loadbalancers(ctx, cluster):
    # NOTE(mnaser): This code is duplicated from magnum.common.octavia
    #               since the original code is very Heat-specific.
    pattern = r"Kubernetes .+ from cluster %s" % cluster.uuid

    admin_ctx = context.get_admin_context()
    admin_clients = clients.get_openstack_api(admin_ctx)
    user_clients = clients.get_openstack_api(ctx)

    candidates = set()

    try:
        octavia_admin_client = admin_clients.octavia()
        octavia_client = user_clients.octavia()

        # Get load balancers created for service/ingress
        lbs = [
            lb
            for lb in user_clients.list_load_balancers()
            if re.match(pattern, _get_loadbalancer_description(lb))
        ]
        if hasattr(octavia_client, "load_balancer_list"):
            deleted = octavia._delete_loadbalancers(
                ctx, lbs, cluster, octavia_admin_client, remove_fip=True
            )
        else:
            deleted = _delete_sdk_loadbalancers(ctx, lbs, cluster, octavia_client)
        candidates.update(deleted)

        if not candidates:
            return

        if hasattr(octavia_client, "load_balancer_list"):
            octavia.wait_for_lb_deleted(octavia_client, candidates)
        else:
            _wait_for_sdk_loadbalancers_deleted(octavia_client, candidates)
    except Exception as e:
        raise exception.PreDeletionFailed(cluster_uuid=cluster.uuid, msg=str(e))


def _get_loadbalancer_attr(lb, name):
    if isinstance(lb, dict):
        return lb.get(name)
    return getattr(lb, name, None)


def _get_loadbalancer_description(lb):
    return _get_loadbalancer_attr(lb, "description") or ""


def _delete_sdk_loadbalancers(ctx, lbs, cluster, octavia_client):
    candidates = set()

    for lb in lbs:
        status = _get_loadbalancer_attr(lb, "provisioning_status")
        if status in ("PENDING_DELETE", "DELETED"):
            continue

        lb_id = _get_loadbalancer_attr(lb, "id")
        if hasattr(octavia_client, "delete_load_balancer"):
            octavia_client.delete_load_balancer(
                lb,
                ignore_missing=True,
                cascade=True,
            )
        else:
            lb.cascade = True
            octavia_client._delete(
                sdk_load_balancer.LoadBalancer,
                lb,
                ignore_missing=True,
            )
        candidates.add(lb_id)

        vip_port_id = _get_loadbalancer_attr(lb, "vip_port_id")
        if vip_port_id:
            neutron.delete_floatingip(ctx, vip_port_id, cluster)

    return candidates


def _sdk_loadbalancers(octavia_client):
    if hasattr(octavia_client, "load_balancers"):
        return octavia_client.load_balancers()

    return octavia_client._list(sdk_load_balancer.LoadBalancer)


def _wait_for_sdk_loadbalancers_deleted(octavia_client, deleted_lbs):
    timeout = CONF.cluster.pre_delete_lb_timeout
    start_time = time.time()

    while True:
        lb_ids = {
            _get_loadbalancer_attr(lb, "id")
            for lb in _sdk_loadbalancers(octavia_client)
            if _get_loadbalancer_attr(lb, "provisioning_status") != "DELETED"
        }
        if not (deleted_lbs & lb_ids):
            break

        if time.time() - start_time > timeout:
            raise Exception(
                "Timeout waiting for the load balancers %s to be deleted." % deleted_lbs
            )

        time.sleep(1)


def format_event_message(event: pykube.Event):
    return "%s: %s" % (
        event.obj["reason"],
        event.obj["message"],
    )


def lookup_flavor(
    cli: clients.OpenStackClients, flavor: str | None
) -> sdk_flavor.Flavor | None:
    """Lookup a flavor either by name or id."""

    if flavor is None:
        return
    flavor_list = cli.list_flavors()
    for f in flavor_list:
        if f.name == flavor or f.id == flavor:
            return f
    raise exception.FlavorNotFound(flavor=flavor)


def _is_baremetal_flavor(flavor: sdk_flavor.Flavor) -> bool:
    """Return True if ``flavor`` satisfies Nova's Ironic flavor contract.

    Ironic flavors must request exactly one unit of a custom Placement
    resource class and suppress the standard VCPU, memory, and disk
    inventories.  Without the zero-valued standard resources, Placement
    can reject the request or incorrectly consider non-Ironic providers.
    """
    extra_specs = flavor.extra_specs or {}
    has_custom_resource = any(
        key.startswith("resources:CUSTOM_") and str(value) == "1"
        for key, value in extra_specs.items()
    )
    standard_resources_disabled = all(
        str(extra_specs.get(key)) == "0"
        for key in (
            "resources:VCPU",
            "resources:MEMORY_MB",
            "resources:DISK_GB",
        )
    )
    return has_custom_resource and standard_resources_disabled


def validate_baremetal_flavor(
    cli: clients.OpenStackClients,
    cluster: magnum_objects.Cluster,
    role: str,
    flavor_ref: str,
) -> None:
    """Validate one flavor used by a bare-metal cluster or node group."""
    server_type = getattr(cluster.cluster_template, "server_type", "vm")
    if server_type != "bm" or not flavor_ref:
        return

    flavor = lookup_flavor(cli, flavor_ref)
    if flavor is not None and not flavor.extra_specs:
        # Nova before microversion 2.61 omits extra_specs from flavor lists.
        flavor = cli.compute().fetch_flavor_extra_specs(flavor)
    if flavor is None or not _is_baremetal_flavor(flavor):
        raise exception.InvalidParameterValue(
            err=(
                f"server_type=bm requires {role}={flavor_ref!r} to be "
                "backed by Ironic (Nova flavor extra-specs must contain "
                "resources:CUSTOM_<RESOURCE_CLASS>=1 and set "
                "resources:VCPU=0, resources:MEMORY_MB=0, and "
                "resources:DISK_GB=0)."
            )
        )


def validate_baremetal_flavors(
    cli: clients.OpenStackClients,
    cluster: magnum_objects.Cluster,
) -> None:
    """Reject ``server_type=bm`` clusters whose flavors are not Ironic-backed.

    When the cluster_template advertises ``server_type=bm`` (PR #1014), the
    operator's intent is to provision both the master and worker nodes on
    Ironic.  However, Magnum does not enforce that ``master_flavor_id`` /
    ``flavor_id`` actually resolve to an Ironic-backed Nova flavor, so a
    user that forgets ``--master-flavor`` (or overrides it with a virtual
    flavor) silently gets a Nova KVM master.  The cluster reaches
    ``CREATE_COMPLETE`` and looks healthy, but the ``server_type=bm``
    code paths (boot_volume_size auto-zero, network-interface=flat, etc.)
    are bypassed and operators believe they are testing the BM control
    plane when they are not.

    This validator looks up both flavors and raises
    ``InvalidParameterValue`` when either one is missing the
    complete Nova/Ironic Placement contract.  It is a no-op for
    ``server_type=vm`` templates.
    """
    server_type = getattr(cluster.cluster_template, "server_type", "vm")
    if server_type != "bm":
        return

    for role, flavor_ref in (
        ("master_flavor_id", cluster.master_flavor_id),
        ("flavor_id", cluster.flavor_id),
    ):
        validate_baremetal_flavor(cli, cluster, role, flavor_ref)


def lookup_image(cli: clients.OpenStackClients, image_ref: str) -> dict:
    """
    Get image object from image ref

    :param image_ref: Image id or name
    """
    return attr_validator.validate_image(cli, image_ref)


def validate_network_driver(network_driver: str | None):
    if network_driver not in ["cilium", "calico"]:
        raise mcapi_exceptions.UnsupportedCNI(network_driver=network_driver)


def validate_kube_tag(labels: dict | None, required: bool = True) -> str | None:
    kube_tag = (labels or {}).get("kube_tag")
    if kube_tag is None or kube_tag == "":
        if required:
            raise mcapi_exceptions.KubeTagRequired()
        return None
    if (
        not isinstance(kube_tag, str)
        or kube_tag != kube_tag.strip()
        or not kube_tag.startswith("v")
    ):
        raise mcapi_exceptions.InvalidKubeTag(kube_tag=kube_tag)
    try:
        semver.VersionInfo.parse(kube_tag[1:])
    except ValueError:
        raise mcapi_exceptions.InvalidKubeTag(kube_tag=kube_tag)
    return kube_tag


def validate_cluster(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    master_count: int | None = None,
):
    # Check network driver
    validate_network_driver(cluster.cluster_template.network_driver)

    # Check required kube_tag label
    validate_kube_tag(cluster.labels)

    # Check master count
    effective_master_count = (
        cluster.master_count if master_count is None else master_count
    )
    if (effective_master_count % 2) == 0 or effective_master_count < 1:
        raise mcapi_exceptions.ClusterMasterCountEven()

    # Reject server_type=bm clusters whose flavors are not Ironic-backed.
    validate_baremetal_flavors(clients.get_openstack_api(ctx), cluster)

    # Check if fixed_network exists
    if cluster.fixed_network:
        if uuidutils.is_uuid_like(cluster.fixed_network):
            neutron.get_network(
                ctx,
                cluster.fixed_network,
                source="id",
                target="name",
                external=False,
            )
        else:
            neutron.get_network(
                ctx,
                cluster.fixed_network,
                source="name",
                target="id",
                external=False,
            )

    # Check if fixed_subnet exists
    if cluster.fixed_subnet:
        if uuidutils.is_uuid_like(cluster.fixed_subnet):
            neutron.get_subnet(ctx, cluster.fixed_subnet, source="id", target="name")
        else:
            neutron.get_subnet(ctx, cluster.fixed_subnet, source="name", target="id")


def validate_nodegroup_name(nodegroup: magnum_objects.NodeGroup):
    # Machine requires a lowercase RFC 1123 subdomain name.
    rgx = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?(\.[a-z0-9]([-a-z0-9]*[a-z0-9])?)*"
    if re.fullmatch(rgx, nodegroup.name) is None:
        raise mcapi_exceptions.MachineInvalidName(name=nodegroup.name)


def validate_nodegroup(
    nodegroup: magnum_objects.NodeGroup,
    ctx: context.RequestContext | None = None,
    cluster: magnum_objects.Cluster | None = None,
):
    validate_nodegroup_name(nodegroup)

    if (
        ctx is not None
        and cluster is not None
        and getattr(cluster.cluster_template, "server_type", "vm") == "bm"
    ):
        validate_baremetal_flavor(
            clients.get_openstack_api(ctx),
            cluster,
            f"nodegroup {nodegroup.name!r} flavor_id",
            nodegroup.flavor_id,
        )


def get_operating_system(cluster: magnum_objects.Cluster):
    cluster_distro = cluster.cluster_template.cluster_distro
    for ops in AVAILABLE_OPERATING_SYSTEMS:
        if cluster_distro.startswith(ops):
            return ops
    return None


def convert_to_rfc1123(input: str) -> str:
    """
    Convert a given string to RFC1123 format.

    :param input: The string to be converted.
    :type input: str

    :return: The converted string in RFC1123 format.
    :rtype: str
    """
    return re.sub(r"[^a-zA-Z0-9]+", "-", input).lower()


def get_keystone_auth_default_policy(cluster: magnum_objects.Cluster):
    default_policy = [
        {
            "resource": {
                "verbs": ["list"],
                "resources": ["pods", "services", "deployments", "pvc"],
                "version": "*",
                "namespace": "default",
            },
            "match": [
                {"type": "role", "values": ["member"]},
                {"type": "project", "values": [cluster.project_id]},
            ],
        }
    ]

    try:
        with open(CONF.kubernetes.keystone_auth_default_policy) as f:
            return json.loads(f.read().replace("$PROJECT_ID", cluster.project_id))
    except Exception:
        return default_policy


def kube_apply_patch(resource):
    if "metadata" in resource.obj:
        resource.obj["metadata"]["managedFields"] = None

    resp = resource.api.patch(
        **resource.api_kwargs(
            headers={
                "Content-Type": "application/apply-patch+yaml",
            },
            params={
                "fieldManager": "atmosphere-operator",
                "force": True,
            },
            data=json.dumps(resource.obj),
        )
    )

    resource.api.raise_for_status(resp)
    resource.set_obj(resp.json())


def generate_api_cert_san_list(cluster: magnum_objects.Cluster):
    cert_sans = cluster.labels.get("api_server_cert_sans", "")
    additional_cert_sans_list = cert_sans.split(",")

    # Add the additional cert SANs to the template
    return "\n".join(f"- {san}" for san in additional_cert_sans_list if san)


def get_server_group_id(
    ctx: context.RequestContext,
    name: str,
    project_id: typing.Optional[str] = None,
):
    if g_server_group_cache.get(project_id, name):
        return g_server_group_cache.get(project_id, name)

    # Check if the server group exists already
    osc = clients.get_openstack_api(ctx)
    server_groups = osc.list_server_groups(all_projects=ctx.is_admin)
    server_group_id_list = []
    for sg in server_groups:
        if sg.name == name:
            server_group_id_list.append(sg.id)

    if len(server_group_id_list) == 1:
        g_server_group_cache.set(project_id, name, server_group_id_list[0])
        return server_group_id_list[0]

    if len(server_group_id_list) > 1:
        raise exception.Conflict(f"too many server groups with name {name} were found")

    return None


def _get_node_group_server_group_policies(
    node_group: magnum_objects.NodeGroup,
    cluster: magnum_objects.Cluster,
):
    policies = node_group.labels.get("server_group_policies", "")
    policies = [s for s in policies.split(",") if s in AVAILABLE_SERVER_GROUP_POLICIES]
    if policies:
        return policies
    else:
        return _get_controlplane_server_group_policies(cluster)


def _get_controlplane_server_group_policies(
    cluster: magnum_objects.Cluster,
):
    policies = cluster.labels.get("server_group_policies", "")
    policies = [s for s in policies.split(",") if s in AVAILABLE_SERVER_GROUP_POLICIES]
    if policies:
        return policies
    else:
        return DEFAULT_SERVER_GROUP_POLICIES


def is_node_group_different_failure_domain(
    node_group: magnum_objects.NodeGroup,
    cluster: magnum_objects.Cluster,
) -> bool:
    res = get_node_group_label_as_bool(node_group, "different_failure_domain", False)
    if not res:
        res = is_controlplane_different_failure_domain(cluster)
    return res


def is_controlplane_different_failure_domain(
    cluster: magnum_objects.Cluster,
) -> bool:
    return get_cluster_label_as_bool(cluster, "different_failure_domain", False)


def ensure_controlplane_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
):
    return _ensure_server_group(
        name=cluster.stack_id,
        ctx=ctx,
        policies=_get_controlplane_server_group_policies(cluster),
        project_id=cluster.project_id,
    )


def ensure_worker_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    node_group: magnum_objects.NodeGroup,
):
    return _ensure_server_group(
        name=f"{cluster.stack_id}-{node_group.name}",
        ctx=ctx,
        policies=_get_node_group_server_group_policies(node_group, cluster),
        project_id=cluster.project_id,
    )


def delete_controlplane_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
):
    _delete_server_group(
        name=cluster.stack_id,
        ctx=ctx,
        project_id=cluster.project_id,
    )


def delete_worker_server_group(
    ctx: context.RequestContext,
    cluster: magnum_objects.Cluster,
    node_group: magnum_objects.NodeGroup,
):
    _delete_server_group(
        name=f"{cluster.stack_id}-{node_group.name}",
        ctx=ctx,
        project_id=cluster.project_id,
    )


def _ensure_server_group(
    name: str,
    ctx: context.RequestContext,
    policies: typing.List[str] = None,
    project_id: typing.Optional[str] = None,
):
    # Retrieve existing server group id
    server_group_id = get_server_group_id(ctx, name, project_id)
    if server_group_id:
        return server_group_id

    # Create a new server group
    osc = clients.get_openstack_api(ctx)
    if not policies:
        policies = DEFAULT_SERVER_GROUP_POLICIES

    # NOTE(oleks): Requires API microversion 2.15 or later for soft-affinity and soft-anti-affinity policy rules.
    server_group = osc.create_server_group(name=name, policies=policies)
    g_server_group_cache.set(project_id, name, server_group.id)
    return server_group.id


def _delete_server_group(
    name: str,
    ctx: context.RequestContext,
    project_id: typing.Optional[str] = None,
):
    server_group_id = get_server_group_id(ctx, name, project_id)
    if server_group_id is None:
        return

    osc = clients.get_openstack_api(ctx)
    osc.delete_server_group(server_group_id)


def get_fixed_network_id(context, network):
    if network and not uuidutils.is_uuid_like(network):
        return neutron.get_network(
            context, network, source="name", target="id", external=False
        )
    else:
        return network
