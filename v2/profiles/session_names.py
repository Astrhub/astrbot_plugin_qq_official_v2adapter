"""Bounded session display-name lookup and caching for host auto-naming."""

import asyncio
import time
from collections import OrderedDict
from urllib.parse import quote

from astrbot.api import logger

from ..errors import V2Error
from ..models import text_id
from ..protocol import RequestSpec

SESSION_NAME_CACHE_TTL = 3600
SESSION_NAME_FAILURE_TTL = 300
SESSION_NAME_CACHE_MAX_SIZE = 1024
SESSION_NAME_REQUEST_TIMEOUT = 3
SESSION_NAME_MAX_PENDING = 64


def valid_display_name(value):
    return (
        isinstance(value, str)
        and 1 <= len(value) <= 256
        and bool(value.strip())
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
    )


class SessionDisplayNames:
    """Resolve and cache group, channel, and C2C display names per adapter."""

    def __init__(
        self,
        identity,
        http,
        *,
        guard=lambda: None,
        clock=time.monotonic,
        cache_ttl=SESSION_NAME_CACHE_TTL,
        failure_ttl=SESSION_NAME_FAILURE_TTL,
        max_size=SESSION_NAME_CACHE_MAX_SIZE,
        timeout=SESSION_NAME_REQUEST_TIMEOUT,
    ):
        self.identity = identity
        self.http = http
        self.guard = guard
        self.clock = clock
        self.cache_ttl = cache_ttl
        self.failure_ttl = failure_ttl
        self.max_size = max_size
        self.timeout = timeout
        self._cache = OrderedDict()
        self.pending = {}
        self.closed = False

    def _store(self, key, entry, ttl):
        if self.closed:
            return
        self._cache[key] = (self.clock() + ttl, entry)
        self._cache.move_to_end(key)
        while len(self._cache) > self.max_size:
            self._cache.popitem(last=False)

    def lookup(self, scene, target):
        key = (scene, target)
        cached = self._cache.get(key)
        if cached is None:
            return None
        if cached[0] <= self.clock():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return cached[1]

    def remember(self, scene, target, *, name=None, member_count=None):
        if self.closed or scene not in {"group", "channel", "c2c"}:
            return
        try:
            target = text_id(target)
        except V2Error:
            return
        clean_name = name if valid_display_name(name) else None
        count = member_count if type(member_count) is int and member_count >= 0 else None
        if clean_name is None and count is None:
            return
        entry = {}
        if clean_name is not None:
            entry["name"] = clean_name
        if count is not None:
            entry["member_count"] = count
        ttl = self.cache_ttl if clean_name is not None else self.failure_ttl
        self._store((scene, target), entry, ttl)

    def _request_spec(self, scene, target):
        segment = quote(target, safe="")
        env = self.identity.robot.environment
        if scene == "group":
            return RequestSpec(env, "GET", f"/v2/groups/{segment}/info")
        if scene == "channel":
            return RequestSpec(env, "GET", f"/channels/{segment}")
        if scene == "c2c":
            return RequestSpec(env, "GET", f"/v2/users/{segment}/info")
        return None

    def _parse(self, scene, target, data):
        if not isinstance(data, dict):
            return {}
        if scene == "group":
            if data.get("group_openid") != target:
                return {}
            entry = {}
            if valid_display_name(data.get("group_name")):
                entry["name"] = data["group_name"]
            count = data.get("group_member_num")
            if type(count) is int and count >= 0:
                entry["member_count"] = count
            return entry
        if scene == "channel":
            if data.get("id") != target:
                return {}
            return {"name": data["name"]} if valid_display_name(data.get("name")) else {}
        if scene == "c2c":
            return {"name": data["username"]} if valid_display_name(data.get("username")) else {}
        return {}

    async def _fetch(self, scene, target):
        key = (scene, target)
        spec = self._request_spec(scene, target)
        if spec is None or self.http is None:
            return {}
        entry = {}
        try:
            self.guard()
            response = await asyncio.wait_for(
                self.http.request(spec, before_send=self.guard),
                timeout=self.timeout,
            )
            self.guard()
            entry = self._parse(scene, target, getattr(response, "data", None))
        except asyncio.CancelledError:
            raise
        except V2Error as exc:
            if exc.code in {"stale_generation", "service_stopped"}:
                raise
            logger.warning(
                "QQ V2 session display lookup failed: scene=%s target=%s code=%s",
                scene,
                target,
                exc.code,
            )
        except TimeoutError:
            logger.warning(
                "QQ V2 session display lookup timed out: scene=%s target=%s",
                scene,
                target,
            )
        except Exception as exc:
            logger.warning(
                "QQ V2 session display lookup error: scene=%s target=%s error=%s",
                scene,
                target,
                exc,
            )
        ttl = self.cache_ttl if entry.get("name") else self.failure_ttl
        self._store(key, entry, ttl)
        return entry

    async def warm(self, scene, target):
        if self.closed or self.http is None or scene not in {"group", "channel", "c2c"}:
            return {}
        try:
            target = text_id(target)
        except V2Error:
            return {}
        cached = self.lookup(scene, target)
        if cached is not None:
            return cached
        self.guard()
        key = (scene, target)
        task = self.pending.get(key)
        if task is not None and task.done():
            self.pending.pop(key, None)
            task = None
        if task is None:
            if len(self.pending) >= SESSION_NAME_MAX_PENDING:
                return {}
            task = asyncio.create_task(self._fetch(scene, target), name="qq-v2-session-name")
            self.pending[key] = task

            def settled(completed):
                if self.pending.get(key) is completed:
                    self.pending.pop(key, None)
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(settled)
        await asyncio.shield(task)
        return self.lookup(scene, target) or {}

    def apply(self, route, message):
        entry = self.lookup(route.scene, route.target)
        if not entry:
            return
        if route.scene in {"group", "channel"} and message.group is not None:
            if not message.group.group_name and entry.get("name"):
                message.group.group_name = entry["name"]
            if message.group.member_count is None and entry.get("member_count") is not None:
                message.group.member_count = entry["member_count"]
        elif route.scene == "c2c" and message.sender is not None:
            if not message.sender.nickname and entry.get("name"):
                message.sender.nickname = entry["name"]

    async def close(self):
        self.closed = True
        tasks = list(self.pending.values())
        self.pending.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._cache.clear()
