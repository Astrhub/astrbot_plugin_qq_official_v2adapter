"""Host Webhook bridge, capacity, generation isolation, restart and transport wiring."""

import asyncio
import json
import ssl
import time
import uuid
from types import SimpleNamespace

import pytest
from astrbot.api.web import PluginRequest
from astrbot.core.utils import http_ssl as host_tls
from fastapi import Request
from qq_v2_sdk import RawEnvelope, V2Error
from qq_v2_sdk.transport.http import HTTPTransport
from qq_v2_sdk.transport.webhook import signing_key
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from transport_assembly import event

from v2 import PLATFORM_TYPE, WEBHOOK_TYPE
from v2.connection_config import MAX_AUTO_SHARDS
from v2.transport.inbox import Ingress, RawInbox


@pytest.fixture
async def plugin_owner(plugin_module):
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        yield owner, ctx
    finally:
        await plugin_module.terminate_owner(owner)


def webhook_config(config, platform_id, appid, secret="fixture-secret"):
    return {**config, "id": platform_id, "type": WEBHOOK_TYPE, "transport": "webhook",
            "appid": appid, "secret": secret, "webhook_uuid": str(uuid.uuid4()), "shard": [0, 1]}


def make_webhook(owner, ctx, config, platform_id, appid, secret="fixture-secret"):
    cfg = webhook_config(config, platform_id, appid, secret)
    ctx.get_config()["platform"].append(cfg)
    adapter = owner.adapter_classes[WEBHOOK_TYPE](cfg, {}, asyncio.Queue())
    adapter.state = "webhook_ready"
    adapter.ingress.start()
    return adapter


def host_plugin_request(payload, *, appid, secret, now=None):
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()) if now is None else now)
    headers = {
        b"content-type": b"application/json",
        b"content-length": str(len(body)).encode(),
        b"x-bot-appid": appid.encode(),
        b"x-signature-timestamp": ts.encode(),
        b"x-signature-ed25519": signing_key(secret).sign(ts.encode() + body).hex().encode(),
    }
    scope = {
        "type": "http", "http_version": "1.1", "method": "POST", "scheme": "https",
        "path": "/api/platform/webhook/test", "raw_path": b"/api/platform/webhook/test",
        "query_string": b"", "headers": list(headers.items()),
        "client": ("127.0.0.1", 12345), "server": ("testserver", 443),
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return PluginRequest(Request(scope, receive))


async def test_webhook_callback_unwraps_host_request_and_persists_generation(plugin_owner, config):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    adapter = make_webhook(owner, ctx, config, "bridge-wh-gen", "bridge-app-gen", secret)
    now = int(time.time())
    payload = event(id="wh-gen", seq=10)
    assert await adapter.webhook_callback(host_plugin_request(payload, appid=adapter.identity.robot.appid, secret=secret, now=now)) == ({"op": 12}, 200)
    rows = owner.inbox.core_pending(adapter.identity.settings_key)
    row = next(item for item in rows if item["payload"]["id"] == "wh-gen")
    assert row["received_generation"] == adapter.identity.generation
    assert row["transport"] == "webhook"
    assert [item["payload"]["id"] for item in owner.inbox.pending(adapter.identity.settings_key)] == ["wh-gen"]
    assert owner.inbox.callback_active == 0 and adapter.webhook.active == 0
    assert adapter.webhook.online
    assert await adapter.webhook_callback(host_plugin_request(payload, appid=adapter.identity.robot.appid, secret=secret, now=now)) == ({"op": 12}, 200)
    assert owner.inbox.count(adapter.identity.settings_key) == 1 and owner.inbox.callback_active == 0


async def test_webhook_callback_cross_instance_32_limit(plugin_owner, config, monkeypatch):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    a = make_webhook(owner, ctx, config, "bridge-wh-cap-a", "bridge-app-cap-a", secret)
    b = make_webhook(owner, ctx, config, "bridge-wh-cap-b", "bridge-app-cap-b", secret)
    now = int(time.time())
    handle_calls = 0
    original_handle = a.webhook.handle

    async def spy_handle(raw):
        nonlocal handle_calls
        handle_calls += 1
        return await original_handle(raw)

    monkeypatch.setattr(a.webhook, "handle", spy_handle)
    owner.inbox.callback_active = 32
    assert await a.webhook_callback(host_plugin_request(event("cap-a", 1), appid="bridge-app-cap-a", secret=secret, now=now)) == ({"code": "callback_capacity"}, 503)
    assert await b.webhook_callback(host_plugin_request(event("cap-b", 1), appid="bridge-app-cap-b", secret=secret, now=now)) == ({"code": "callback_capacity"}, 503)
    assert handle_calls == 0
    owner.inbox.callback_active = 31
    assert await a.webhook_callback(host_plugin_request(event("cap-a-ok", 2), appid="bridge-app-cap-a", secret=secret, now=now)) == ({"op": 12}, 200)
    assert handle_calls == 1 and owner.inbox.callback_active == 31
    owner.inbox.callback_active = 0


async def test_webhook_callback_releases_callback_active_on_error_and_cancel(plugin_owner, config, monkeypatch):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    a = make_webhook(owner, ctx, config, "bridge-wh-rel", "bridge-app-rel", secret)
    now = int(time.time())
    original_handle = a.webhook.handle

    async def raising_handle(raw):
        raise V2Error("inbox_unavailable", "temporary fixture failure", status=503)

    monkeypatch.setattr(a.webhook, "handle", raising_handle)
    with pytest.raises(V2Error):
        await a.webhook_callback(host_plugin_request(event("raise", 1), appid="bridge-app-rel", secret=secret, now=now))
    assert owner.inbox.callback_active == 0

    entered, release = asyncio.Event(), asyncio.Event()

    async def blocking_handle(raw):
        entered.set()
        await release.wait()
        return {"op": 12}, 200

    monkeypatch.setattr(a.webhook, "handle", blocking_handle)
    task = asyncio.create_task(a.webhook_callback(host_plugin_request(event("cancel", 2), appid="bridge-app-rel", secret=secret, now=now)))
    await asyncio.wait_for(entered.wait(), 2)
    assert owner.inbox.callback_active == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert owner.inbox.callback_active == 0
    release.set()

    monkeypatch.setattr(a.webhook, "handle", original_handle)
    assert await a.webhook_callback(host_plugin_request(event("recover", 3), appid="bridge-app-rel", secret=secret, now=int(time.time()))) == ({"op": 12}, 200)
    assert owner.inbox.callback_active == 0


async def test_webhook_not_ready_terminated_revoked_and_host_mismatch(plugin_owner, config):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    cfg = webhook_config(config, "bridge-wh-state", "bridge-app-state", secret)
    ctx.get_config()["platform"].append(cfg)
    adapter = owner.adapter_classes[WEBHOOK_TYPE](cfg, {}, asyncio.Queue())
    now = int(time.time())
    assert await adapter.webhook_callback(host_plugin_request(event("not-ready", 1), appid="bridge-app-state", secret=secret, now=now)) == ({"code": "webhook_not_ready"}, 503)
    adapter.state = "webhook_ready"
    adapter.ingress.start()
    assert await adapter.webhook_callback(SimpleNamespace(headers={}, method="POST")) == ({"code": "host_contract_mismatch"}, 503)
    assert owner.inbox.callback_active == 0
    adapter.revoke()
    assert await adapter.webhook_callback(host_plugin_request(event("revoked", 1), appid="bridge-app-state", secret=secret, now=now)) == ({"code": "webhook_not_ready"}, 503)
    await adapter.terminate()
    assert await adapter.webhook_callback(host_plugin_request(event("terminated", 1), appid="bridge-app-state", secret=secret, now=now)) == ({"code": "webhook_not_ready"}, 503)


async def test_restart_recovers_durable_inbox_rows_without_reusing_memory_cursor(tmp_path):
    path = tmp_path / "bridge-inbox.sqlite3"
    store = RawInbox(path)
    ingress = Ingress(store, "bridge-restart")
    ingress.start()
    try:
        assert await ingress.accept(RawEnvelope.parse(json.dumps(event("restart-1", 5)).encode(), now=123))
        assert await ingress.accept(RawEnvelope.parse(json.dumps(event("restart-2", 9)).encode(), now=124))
        assert ingress.last_sequence == 9
    finally:
        await ingress.close()
        store.close()
    recovered = RawInbox(path)
    try:
        rows = recovered.pending("bridge-restart")
        assert [row["payload"]["id"] for row in rows] == ["restart-1", "restart-2"]
        fresh = Ingress(recovered, "bridge-restart")
        assert fresh.last_sequence is None
        fresh.start()
        try:
            assert not await fresh.accept(RawEnvelope.parse(json.dumps(event("restart-1", 5)).encode(), now=125))
            assert await fresh.accept(RawEnvelope.parse(json.dumps(event("restart-3", 11)).encode(), now=126))
            assert fresh.last_sequence == 11
            assert recovered.count("bridge-restart") == 3
            assert [row["payload"]["id"] for row in recovered.pending("bridge-restart")] == ["restart-1", "restart-2", "restart-3"]
        finally:
            await fresh.close()
    finally:
        recovered.close()


async def test_adapter_transport_tls_pool_and_budget_wiring(plugin_owner, config):
    owner, ctx = plugin_owner
    tls_context = host_tls.build_ssl_context_with_certifi()
    base = {**config, "type": PLATFORM_TYPE, "transport": "websocket", "shard_mode": "manual"}
    first_cfg = {**base, "id": "bridge-ws-1", "shard": [0, 2]}
    second_cfg = {**base, "id": "bridge-ws-2", "shard": [1, 2]}
    ctx.get_config()["platform"].extend([first_cfg, second_cfg])
    first = owner.adapter_class(first_cfg, {}, asyncio.Queue())
    second = owner.adapter_class(second_cfg, {}, asyncio.Queue())
    assert isinstance(first.http, HTTPTransport)
    assert first.http.ssl_context is tls_context
    assert first.http.ssl_context.verify_mode == ssl.CERT_REQUIRED and first.http.ssl_context.check_hostname
    assert first.ack_http is not first.http
    assert first.ack_http.ssl_context is tls_context
    assert first.ack_http.token_provider == first.http.token
    assert first.gateway.max_auto_shards == MAX_AUTO_SHARDS == 32
    assert first.gateway.ssl_context is tls_context
    assert first.gateway.budget is second.gateway.budget
    assert owner.identify_budgets[first.identity.robot] is first.gateway.budget
    policy = first.http.transport_config
    assert (policy.max_concurrency, policy.connector_limit, policy.max_pending,
            policy.gateway_queue_size, policy.webhook_max_concurrency) == (6, 8, 32, 64, 16)
    assert first.ingress.inbox is owner.inbox and first.ingress.queue.maxsize == 32
    sessions = [first.http._make_session(), first.ack_http._make_session(), first.gateway._make_session()]
    try:
        assert len({id(session) for session in sessions}) == 3
        assert [session.connector.limit for session in sessions] == [8, 8, MAX_AUTO_SHARDS]
        assert all(session.connector._ssl is tls_context for session in sessions)
        assert all(not session.trust_env for session in sessions)
    finally:
        for session in sessions:
            await session.close()
