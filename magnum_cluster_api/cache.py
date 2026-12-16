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

import json
import threading
import typing

from dogpile.cache import proxy
from oslo_cache import core as oslo_cache
from oslo_config import cfg
from oslo_log import log as logging

CONF = cfg.CONF
LOG = logging.getLogger(__name__)

_CACHE_KEY_PREFIX = "magnum_cluster_api:server_group:"


class _ThreadSafeProxy(proxy.ProxyBackend):
    """Serialize access to the in-process dict backend across native threads."""

    def __init__(self):
        super().__init__()
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            return self.proxied.get(key)

    def get_multi(self, keys):
        with self._lock:
            return self.proxied.get_multi(keys)

    def set(self, key, value):
        with self._lock:
            return self.proxied.set(key, value)

    def set_multi(self, mapping):
        with self._lock:
            return self.proxied.set_multi(mapping)

    def delete(self, key):
        with self._lock:
            return self.proxied.delete(key)

    def delete_multi(self, keys):
        with self._lock:
            return self.proxied.delete_multi(keys)


class ServerGroupCache(object):
    """Cache server group IDs by project ID and server group name.

    Uses ``oslo.cache`` backed by the process's ``[cache]`` configuration when
    ``[cache] enabled`` is ``True``, and falls back to an in-process
    ``oslo_cache.dict`` backend with TTL expiration when disabled.
    """

    def __init__(
        self,
        ttl: int = 300,
        conf: typing.Optional[cfg.ConfigOpts] = None,
    ):
        self._ttl = ttl
        self._conf = conf if conf is not None else CONF
        self._region = None
        self._lock = threading.Lock()

    def _get_region(self):
        if self._region is None:
            with self._lock:
                if self._region is None:
                    oslo_cache.configure(self._conf)
                    region = oslo_cache.create_region()
                    if self._conf.cache.enabled:
                        if self._conf.cache.backend == "dogpile.cache.null":
                            LOG.warning(
                                "Cache enabled with backend dogpile.cache.null."
                            )
                        oslo_cache.configure_cache_region(self._conf, region)
                    else:
                        region.configure(
                            "oslo_cache.dict",
                            expiration_time=self._ttl,
                            arguments={"expiration_time": self._ttl},
                            wrap=[_ThreadSafeProxy],
                        )
                    self._region = region
        return self._region

    @staticmethod
    def _make_key(project_id: typing.Optional[str], server_group_name: str) -> str:
        return _CACHE_KEY_PREFIX + json.dumps([project_id, server_group_name])

    def get(
        self, project_id: typing.Optional[str], server_group_name: str
    ) -> typing.Optional[str]:
        key = self._make_key(project_id, server_group_name)
        value = self._get_region().get(key, expiration_time=self._ttl)
        if value is oslo_cache.NO_VALUE:
            return None
        return value

    def set(
        self,
        project_id: typing.Optional[str],
        server_group_name: str,
        server_group_id: str,
    ) -> None:
        key = self._make_key(project_id, server_group_name)
        self._get_region().set(key, server_group_id)
