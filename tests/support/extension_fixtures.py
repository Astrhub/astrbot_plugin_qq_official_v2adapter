import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from support.delivery_fixtures import receiver as receiver
from transport_assembly import MappedSession, upstream


@pytest.fixture
async def dispatch(receiver, config, monkeypatch):
    owner, instance = receiver
    from astrbot.core.utils.metrics import Metric
    async def metric_upload(**kwargs):
        return None
    monkeypatch.setattr(Metric, "upload", metric_upload)
    calls, modes = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "ack-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot ack-fixture"
        assert request.headers["X-Union-Appid"] == config["appid"]
        body = await request.json()
        calls.append((request.method, request.path, body))
        mode = modes.pop(0) if modes else "ok"
        if mode == "auth_rejected":
            return web.json_response({"code": 40011027}, status=401)
        if mode == "wait":
            entered.set()
            await release.wait()
        if request.path.startswith("/interactions/"):
            assert request.method == "PUT" and body == {"code": 0}
            if mode == "missing_contract":
                return web.json_response({"unexpected": True})
            if mode == "server_429":
                return web.json_response({"code": 50002}, status=429,
                                         headers={"Retry-After": "3", "X-Tps-Trace-Id": "ack-rate-trace"})
            return web.Response(status=204)
        assert request.path == "/v2/groups/group-one/messages"
        return web.json_response({"id": "actual-event-reply", "ext_info": {"ref_idx": "REFIDX_callback"}})
    async with upstream(handler) as base:
        instance.http._factory = lambda: MappedSession(base)
        instance.ack_http._factory = lambda: MappedSession(base)
        monkeypatch.setattr(instance.sender, "is_online", lambda: True)
        try:
            yield SimpleNamespace(owner=owner, instance=instance, service=instance.extensions, config=config,
                                  calls=calls, modes=modes, entered=entered, release=release)
        finally:
            release.set()
            owner.extension_state.tasks.clear()  # Any deliberately occupied fixture slots are not real jobs.
            await instance.extensions.close()


async def settle(s):
    await asyncio.wait_for(asyncio.gather(*tuple(s.service.tasks)), 3)
