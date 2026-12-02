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
        self._versions = {}
        self._write_seq = 0
        self.pending = {}
        self.closed = False

    def _get_record(self, key):
        cached = self._cache.get(key)
        if cached is None:
            return None
        if cached[0] <= self.clock():
            self._cache.pop(key, None)
            if key not in self.pending:
                self._versions.pop(key, None)
            return None
        return cached

    def _store(self, key, entry, expires_at, *, name_checked, bump_version=True):
        if self.closed:
            return
        self._cache[key] = (expires_at, entry, name_checked)
        self._cache.move_to_end(key)
        if bump_version:
            self._write_seq += 1
            self._versions[key] = self._write_seq
        while len(self._cache) > self.max_size:
            evicted_key, _ = self._cache.popitem(last=False)
            if evicted_key not in self.pending:
                self._versions.pop(evicted_key, None)

    def lookup(self, scene, target):
        key = (scene, target)
        cached = self._get_record(key)
        if cached is None:
            return None
        self._cache.move_to_end(key)
        return dict(cached[1])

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
        key = (scene, target)
        existing = self._get_record(key)
        entry = dict(existing[1]) if existing is not None else {}
        if clean_name is not None:
            entry["name"] = clean_name
        if count is not None:
            entry["member_count"] = count
        name_checked = bool(entry.get("name")) or bool(existing and existing[2])
        if clean_name is not None:
            expires_at = self.clock() + self.cache_ttl
        elif existing is not None and (entry.get("name") or existing[2]):
            expires_at = existing[0]
        else:
            expires_at = self.clock() + self.failure_ttl
        self._store(key, entry, expires_at, name_checked=name_checked)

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
        started_version = self._versions.get(key, 0)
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
        if self._versions.get(key, 0) != started_version:
            return self.lookup(scene, target) or {}
        existing = self._get_record(key)
        merged = {**(existing[1] if existing is not None else {}), **entry}
        ttl = self.cache_ttl if merged.get("name") else self.failure_ttl
        self._store(key, merged, self.clock() + ttl, name_checked=True)
        return dict(merged)

    def schedule_warm(self, scene, target):
        if self.closed or self.http is None or scene not in {"group", "channel", "c2c"}:
            return None
        try:
            target = text_id(target)
        except V2Error:
            return None
        key = (scene, target)
        record = self._get_record(key)
        if record is not None and record[2]:
            return None
        self.guard()
        task = self.pending.get(key)
        if task is not None and task.done():
            self.pending.pop(key, None)
            task = None
        if task is None:
            if len(self.pending) >= SESSION_NAME_MAX_PENDING:
                return None
            task = asyncio.create_task(self._fetch(scene, target), name="qq-v2-session-name")
            self.pending[key] = task

            def settled(completed):
                if self.pending.get(key) is completed:
                    self.pending.pop(key, None)
                if key not in self._cache:
                    self._versions.pop(key, None)
                if not completed.cancelled():
                    completed.exception()

            task.add_done_callback(settled)
        return task

    async def warm(self, scene, target):
        if self.closed or self.http is None or scene not in {"group", "channel", "c2c"}:
            return {}
        try:
            target = text_id(target)
        except V2Error:
            return {}
        task = self.schedule_warm(scene, target)
        if task is not None:
            await asyncio.shield(task)
        return self.lookup(scene, target) or {}

    def apply(self, route, message):
        entry = self.lookup(route.scene, route.target)
        if not entry:
            return
        if route.scene in {"group", "channel"} and message.group is not None:
            if not valid_display_name(message.group.group_name) and entry.get("name"):
                message.group.group_name = entry["name"]
            if message.group.member_count is None and entry.get("member_count") is not None:
                message.group.member_count = entry["member_count"]
        elif route.scene == "c2c" and message.sender is not None:
            if not valid_display_name(message.sender.nickname) and entry.get("name"):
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
        self._versions.clear()
