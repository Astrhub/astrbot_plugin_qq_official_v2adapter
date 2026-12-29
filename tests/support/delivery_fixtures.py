import asyncio
import copy
from types import SimpleNamespace

import pytest
from aiohttp import web
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk import RawEnvelope, V2Error
from qq_v2_sdk.transport.http import HTTPTransport
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from support.payloads import NOW, chat_payload
from transport_assembly import MappedSession, upstream

from v2.client import V2Client
from v2.extensions.state import ExtensionStore
from v2.messaging.convert import convert_chat
from v2.messaging.outbound import SendingCore
from v2.messaging.store import IdentityView, MessageStore
from v2.messaging.streaming import StreamingCore
from v2.models import InstanceKey


@pytest.fixture
async def streaming(config, tmp_path):
    clock, modes, calls = [NOW], [], []
    identity = InstanceKey.from_config(config)
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    state = ExtensionStore(store)
    entered, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        data = await request.json()
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "stream-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot stream-fixture"
        calls.append((request.path, data))
        mode = modes.pop(0) if modes else "ok"
        if isinstance(mode, tuple):
            return web.json_response({"code": mode[1]}, status=mode[0])
        if mode == "wait":
            entered.set()
            await release.wait()
        if mode in {"401", "429"}:
            return web.json_response({"code": 50002 if mode == "429" else 40011027}, status=int(mode), headers={"Retry-After": "0"})
        if mode == "missing":
            return web.json_response({"remain_msg_len": 0})
        if mode == "no-ref":
            return web.json_response({"id": "real-stream-id", "remain_msg_len": 0})
        if mode == "ambiguous":
            return web.json_response({"code": 50055001})
        if mode == "event_expired":
            return web.json_response({"code": 40034026})
        if mode == "500":
            return web.json_response({"code": 50001}, status=500)
        return web.json_response({"id": "real-stream-id", "remain_msg_len": 0, "ext_info": {"ref_idx": "REFIDX_stream"}})
    async def sleep(seconds):
        clock[0] += seconds
    async with upstream(handler) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        sender = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True)
        core = StreamingCore(sender, state, sleep=sleep)
        def observe(event="C2C_MESSAGE_CREATE"):
            chat = convert_chat(identity, RawEnvelope(chat_payload(event), clock[0]))
            store.observe(chat)
            return chat
        try:
            yield SimpleNamespace(core=core, sender=sender, state=state, store=store, http=http, observe=observe,
                                  clock=clock, calls=calls, modes=modes, entered=entered, release=release)
        finally:
            release.set()
            await core.close()
            await sender.close()
            await state.close()
            await http.close()
            store.close()


async def chains(*values, markdown=False):
    for value in values:
        yield MessageChain([Plain(value)]).use_markdown(markdown)

@pytest.fixture
async def sending(config, tmp_path, monkeypatch):
    from astrbot.core.utils.metrics import Metric
    async def metric_upload(**kwargs):
        return None
    monkeypatch.setattr(Metric, "upload", metric_upload)
    clock = [NOW]
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    identity = InstanceKey.from_config(config)
    calls, modes = [], []
    entered, release = asyncio.Event(), asyncio.Event()
    async def handle(request):
        assert request.method == "POST"
        data = await request.json()
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "send-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot send-fixture"
        calls.append((request.path, data))
        mode = modes.pop(0) if modes else "ok"
        if mode == "wait":
            entered.set()
            await release.wait()
        elif mode == "401":
            return web.json_response({"code": 40011027}, status=401)
        elif mode == "legacy_401":
            return web.json_response({"code": 11244}, status=401)
        elif mode == "ambiguous_429":
            return web.json_response({"code": 50055001}, status=429, headers={"Retry-After": "7"})
        elif mode == "429":
            return web.Response(status=429, headers={"Retry-After": "7", "X-Tps-Trace-Id": "wire-rate-trace"})
        elif mode == "no-id":
            return web.json_response({"code": 0})
        elif mode == "500":
            return web.json_response({"code": 50055001}, status=500)
        elif isinstance(mode, tuple):
            return web.json_response({"code": mode[1]}, status=mode[0])
        elif isinstance(mode, int):
            return web.json_response({"code": mode}, headers={"X-Tps-Trace-Id": "fixture-trace", "Retry-After": "7"})
        return web.json_response({"id": f"real-format-{len(calls)}", "timestamp": "2027-01-15T08:00:00+08:00", "ext_info": {"ref_idx": f"REFIDX_sent{len(calls)}"}})
    async with upstream(handle) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        core = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True)
        client = V2Client(identity)
        client._state.http, client._state.sender, client._state.cache = http, core, IdentityView(store, identity.robot)
        def observe(event="GROUP_AT_MESSAGE_CREATE", **kwargs):
            chat = convert_chat(identity, RawEnvelope(chat_payload(event, **kwargs), clock[0]))
            store.observe(chat)
            return chat, client.bind(chat.route, source=chat.source)
        try:
            yield SimpleNamespace(clock=clock, store=store, core=core, client=client, http=http, calls=calls, modes=modes, observe=observe, entered=entered, release=release)
        finally:
            release.set()
            await core.close()
            await http.close()
            store.close()

@pytest.fixture
async def receiver(plugin_module, config, monkeypatch, tmp_path):
    monkeypatch.setattr(plugin_module.StarTools, "get_data_dir", lambda *args: tmp_path)
    ctx = context()
    ctx.get_config()["platform"].append(copy.deepcopy(config))
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    owner.messages.clock = lambda: NOW
    instance = owner.adapter_class(ctx.get_config()["platform"][0], {"unique_session": True}, asyncio.Queue())
    try:
        yield owner, instance
    finally:
        await plugin_module.terminate_owner(owner)


def accept(owner, instance, **kwargs):
    payload = chat_payload(**kwargs)
    owner.inbox.accept(instance.identity.settings_key, RawEnvelope(payload, NOW))
    return payload
