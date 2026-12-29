import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from qq_v2_sdk.transport.http import HTTPTransport
from qq_v2_sdk.transport.shards import GatewayGroup, IdentifyBudget
from transport_assembly import HELLO, MappedSession, gateway_document, upstream

from v2.models import InstanceKey
from v2.transport.inbox import Ingress, RawInbox


@pytest.fixture
async def group_env(config, tmp_path):
    handshakes, beats = asyncio.Queue(), asyncio.Queue()
    sockets, requests = {}, []
    messages = []
    message_errors = []
    slow_close, close_release = set(), asyncio.Event()
    suggestion = [3]
    info = {"url": ""}
    async def handle(request):
        requests.append((request.method, request.path))
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "fixture-group-token", "expires_in": 7200})
        if request.path == "/gateway/bot":
            assert request.headers["Authorization"] == "QQBot fixture-group-token"
            return web.json_response(gateway_document(info["url"], shards=suggestion[0]))
        if request.path == "/check":
            assert request.headers["Authorization"] == "QQBot fixture-group-token"
            return web.json_response({"alive": True})
        if request.path in {"/v2/groups/group-one/messages", "/channels/channel-one/messages"}:
            assert request.method == "POST" and request.headers["Authorization"] == "QQBot fixture-group-token"
            messages.append((request.path, await request.json()))
            if message_errors:
                return web.json_response({"code": message_errors.pop(0)}, status=400)
            return web.json_response({"id": f"reply-{len(messages)}", "timestamp": "2027-01-15T08:00:00+00:00"})
        assert request.path == "/ws" and "Authorization" not in request.headers and "Cookie" not in request.headers
        ws = web.WebSocketResponse(autoclose=False)
        await ws.prepare(request)
        await ws.send_json(HELLO)
        login = await ws.receive_json()
        shard = login["d"]["shard"][0] if login["op"] == 2 else int(login["d"]["session_id"].split("-")[-1])
        sockets[shard] = ws
        handshakes.put_nowait(login)
        seq = 100 if shard == 0 else shard
        await ws.send_json({"op": 0, "s": seq, "t": "READY" if login["op"] == 2 else "RESUMED",
            "d": {"session_id": f"session-{shard}", "user": {"id": "real-bot"}}})
        await ws.send_json({"op": 1})
        async for msg in ws:
            value = msg.json()
            if value["op"] == 1:
                beats.put_nowait((shard, value["d"]))
                await ws.send_json({"op": 11})
        if shard in slow_close:
            await close_release.wait()
        return ws
    inbox = RawInbox(tmp_path / "raw")
    ingress = Ingress(inbox, "original-owner")
    ingress.start()
    async with upstream(handle) as base:
        info["url"] = base.replace("http:", "ws:") + "/ws"
        http = HTTPTransport(InstanceKey.from_config({**config, "shard_mode": "auto"}), config["secret"], session_factory=lambda: MappedSession(base))
        from astrbot.core.utils.http_ssl import build_ssl_context_with_certifi
        group = GatewayGroup(http, ingress, IdentifyBudget(), ssl_context=build_ssl_context_with_certifi())
        try:
            yield SimpleNamespace(group=group, http=http, inbox=inbox, ingress=ingress, sockets=sockets,
                handshakes=handshakes, beats=beats, suggestion=suggestion, requests=requests, messages=messages, config=config,
                slow_close=slow_close, close_release=close_release, message_errors=message_errors)
        finally:
            close_release.set()
            await group.close()
            await http.close()
            await ingress.close()
            inbox.close()
