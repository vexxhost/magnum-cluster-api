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

import types

from dogpile.cache.backends import memory as dogpile_memory
from oslo_cache import core as oslo_cache
from oslo_config import cfg

from magnum_cluster_api import cache, utils


def test_fallback_dict_cache_hit_miss_and_key_isolation():
    conf = cfg.ConfigOpts()
    sg_cache = cache.ServerGroupCache(ttl=300, conf=conf)

    assert sg_cache.get("proj-1", "sg-a") is None

    sg_cache.set("proj-1", "sg-a", "id-1")
    sg_cache.set(None, "sg-a", "id-none")
    sg_cache.set("", "sg-a", "id-empty")
    sg_cache.set("proj:1", "sg", "id-colon-1")
    sg_cache.set("proj", "1:sg", "id-colon-2")

    assert sg_cache.get("proj-1", "sg-a") == "id-1"
    assert sg_cache.get(None, "sg-a") == "id-none"
    assert sg_cache.get("", "sg-a") == "id-empty"
    assert sg_cache.get("proj:1", "sg") == "id-colon-1"
    assert sg_cache.get("proj", "1:sg") == "id-colon-2"
    assert sg_cache.get("proj-2", "sg-a") is None


def test_fallback_dict_cache_respects_ttl(mocker):
    now = [1000.0]
    mocker.patch("time.time", side_effect=lambda: now[0])
    mocker.patch("oslo_utils.timeutils.utcnow_ts", side_effect=lambda: now[0])

    conf = cfg.ConfigOpts()
    sg_cache = cache.ServerGroupCache(ttl=60, conf=conf)

    sg_cache.set("proj-1", "sg-a", "id-1")
    assert sg_cache.get("proj-1", "sg-a") == "id-1"

    now[0] += 61.0
    assert sg_cache.get("proj-1", "sg-a") is None


def test_enabled_oslo_cache_uses_configured_backend(mocker):
    now = [2000.0]
    mocker.patch("time.time", side_effect=lambda: now[0])

    conf = cfg.ConfigOpts()
    oslo_cache.configure(conf)
    conf.set_override("enabled", True, group="cache")
    conf.set_override("backend", "dogpile.cache.memory", group="cache")

    sg_cache = cache.ServerGroupCache(ttl=120, conf=conf)
    sg_cache.set("proj-1", "sg-a", "id-1")

    assert isinstance(sg_cache._get_region().backend, dogpile_memory.MemoryBackend)
    assert sg_cache.get("proj-1", "sg-a") == "id-1"

    now[0] += 121.0
    assert sg_cache.get("proj-1", "sg-a") is None


def test_enabled_oslo_cache_null_backend_warns(mocker):
    conf = cfg.ConfigOpts()
    oslo_cache.configure(conf)
    conf.set_override("enabled", True, group="cache")

    warn = mocker.patch.object(cache.LOG, "warning")
    sg_cache = cache.ServerGroupCache(ttl=300, conf=conf)

    sg_cache.set("proj-1", "sg-a", "id-1")
    assert sg_cache.get("proj-1", "sg-a") is None
    warn.assert_called_once()


def test_region_initialized_lazily():
    conf = cfg.ConfigOpts()
    sg_cache = cache.ServerGroupCache(ttl=300, conf=conf)

    # Simulate configuration parsed after ServerGroupCache instantiation.
    oslo_cache.configure(conf)
    conf.set_override("enabled", True, group="cache")
    conf.set_override("backend", "dogpile.cache.memory", group="cache")

    sg_cache.set("proj-1", "sg-a", "id-1")
    assert isinstance(sg_cache._get_region().backend, dogpile_memory.MemoryBackend)
    assert sg_cache.get("proj-1", "sg-a") == "id-1"


def test_get_server_group_id_caches_with_single_lookup(mocker):
    conf = cfg.ConfigOpts()
    isolated_cache = cache.ServerGroupCache(ttl=300, conf=conf)
    get_spy = mocker.spy(isolated_cache, "get")
    mocker.patch.object(utils, "g_server_group_cache", isolated_cache)

    osc = mocker.Mock()
    osc.list_server_groups.return_value = [
        types.SimpleNamespace(id="sg-uuid-1", name="my-sg")
    ]
    mocker.patch("magnum_cluster_api.clients.get_openstack_api", return_value=osc)

    ctx = mocker.Mock(is_admin=False)
    assert utils.get_server_group_id(ctx, "my-sg", "proj-1") == "sg-uuid-1"
    assert osc.list_server_groups.call_count == 1

    get_spy.reset_mock()
    assert utils.get_server_group_id(ctx, "my-sg", "proj-1") == "sg-uuid-1"
    assert osc.list_server_groups.call_count == 1
    assert get_spy.call_count == 1
