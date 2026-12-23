"""Host Webhook bridge, capacity, generation isolation, restart and transport wiring."""

import asyncio
import json
import ssl
import time
import uuid
from types import SimpleNamespace

import pytest
from astrbot.core.utils import http_ssl as host_tls
from qq_v2_sdk.transport.http import HTTPTransport
from test_lifecycle import context
from test_lifecycle import plugin_module as plugin_module
from test_transport_receive import event, signed, wait_until

from v2 import PLATFORM_TYPE, WEBHOOK_TYPE
from v2.connection_config import MAX_AUTO_SHARDS
from v2.errors import V2Error
from v2.protocol import RawEnvelope
from v2.transport.inbox import Ingress, RawInbox


class HostWrapped:
    """Expose a real request only through _request, like host dashboard wrappers."""

    def __init__(self, inner):
        self._request = inner


@pytest.fixture
async def plugin_owner(plugin_module):
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    try:
        yield owner, ctx
    finally:
        await owner.terminate()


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


async def test_webhook_callback_unwraps_host_request_and_persists_generation(plugin_owner, config):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    adapter = make_webhook(owner, ctx, config, "bridge-wh-gen", "bridge-app-gen", secret)
    now = int(time.time())
    request = HostWrapped(signed(event(id="wh-gen", seq=10), appid=adapter.identity.robot.appid, secret=secret, now=now))
    assert await adapter.webhook_callback(request) == ({"op": 12}, 200)
    rows = owner.inbox.core_pending(adapter.identity.settings_key)
    row = next(item for item in rows if item["payload"]["id"] == "wh-gen")
    assert row["received_generation"] == adapter.identity.generation
    assert row["transport"] == "webhook"
    assert [item["payload"]["id"] for item in owner.inbox.pending(adapter.identity.settings_key)] == ["wh-gen"]
    assert owner.inbox.callback_active == 0 and adapter.webhook.active == 0
    assert adapter.webhook.online


async def test_webhook_callback_cross_instance_32_limit_and_single_16_limit(plugin_owner, config, monkeypatch):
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
    assert await a.webhook_callback(HostWrapped(signed(event("cap-a", 1), appid="bridge-app-cap-a", secret=secret, now=now))) == ({"code": "callback_capacity"}, 503)
    assert await b.webhook_callback(HostWrapped(signed(event("cap-b", 1), appid="bridge-app-cap-b", secret=secret, now=now))) == ({"code": "callback_capacity"}, 503)
    assert handle_calls == 0
    owner.inbox.callback_active = 0
    assert await a.webhook_callback(HostWrapped(signed(event("cap-a", 2), appid="bridge-app-cap-a", secret=secret, now=now))) == ({"op": 12}, 200)
    assert handle_calls == 1

    gate = asyncio.Event()
    original_accept = a.ingress.accept

    async def blocking_accept(envelope):
        if str(envelope.payload.get("id", "")).startswith("block-a-"):
            await gate.wait()
        return await original_accept(envelope)

    monkeypatch.setattr(a.ingress, "accept", blocking_accept)
    before = owner.inbox.count(a.identity.settings_key)
    tasks = [asyncio.create_task(a.webhook_callback(HostWrapped(signed(event(f"block-a-{index}", index + 1),
                 appid="bridge-app-cap-a", secret=secret, now=now)))) for index in range(16)]
    try:
        await wait_until(lambda: a.webhook.active == 16 and owner.inbox.callback_active == 16, seconds=3)
        rejected = await a.webhook_callback(HostWrapped(signed(event("block-a-16", 17), appid="bridge-app-cap-a", secret=secret, now=now)))
        assert rejected == ({"code": "callback_capacity"}, 503)
        assert owner.inbox.callback_active == 16 and a.webhook.active == 16
        other = await b.webhook_callback(HostWrapped(signed(event("b-ok", 1), appid="bridge-app-cap-b", secret=secret, now=now)))
        assert other == ({"op": 12}, 200)
        assert owner.inbox.callback_active == 16 and b.webhook.active == 0
    finally:
        gate.set()
        results = await asyncio.gather(*tasks)
    assert all(result == ({"op": 12}, 200) for result in results)
    assert owner.inbox.callback_active == 0 and a.webhook.active == 0 and b.webhook.active == 0
    assert not a.webhook.in_flight and not b.webhook.in_flight
    assert owner.inbox.count(a.identity.settings_key) == before + 16


async def test_webhook_concurrent_same_signature_coalesces_waiter_cancel_and_redelivers_after_failure(plugin_owner, config, monkeypatch):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    a = make_webhook(owner, ctx, config, "bridge-wh-coal", "bridge-app-coal", secret)
    now = int(time.time())
    base_accept = a.ingress.accept
    entered, release = asyncio.Event(), asyncio.Event()
    accept_calls = 0

    async def gated_accept(envelope):
        nonlocal accept_calls
        accept_calls += 1
        entered.set()
        await release.wait()
        return await base_accept(envelope)

    monkeypatch.setattr(a.ingress, "accept", gated_accept)
    payload = event(id="coalesce", seq=3)
    requests = [signed(payload, appid="bridge-app-coal", secret=secret, now=now) for _ in range(3)]
    tasks = [asyncio.create_task(a.webhook_callback(HostWrapped(request))) for request in requests]
    try:
        await wait_until(lambda: entered.is_set() and len(a.webhook.in_flight) == 1, seconds=3)
        assert accept_calls == 1
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[0]
        assert not tasks[1].done() and not tasks[2].done()
        release.set()
        results = await asyncio.gather(tasks[1], tasks[2])
        assert results == [({"op": 12}, 200), ({"op": 12}, 200)]
        assert [row["payload"]["id"] for row in owner.inbox.pending(a.identity.settings_key)] == ["coalesce"]
        assert accept_calls == 1
        assert not a.webhook.in_flight and a.webhook.active == 0 and owner.inbox.callback_active == 0
        assert a.webhook.online
    finally:
        release.set()
        if any(not task.done() for task in tasks):
            await asyncio.gather(*tasks, return_exceptions=True)

    fail_once = True

    async def failing_accept(envelope):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise V2Error("inbox_unavailable", "temporary fixture failure", status=503)
        return await base_accept(envelope)

    monkeypatch.setattr(a.ingress, "accept", failing_accept)
    a.webhook.last_authenticated = None
    before_replays = len(a.webhook.replays.items)
    retry_payload = event(id="retry-after-fail", seq=4)
    now2 = int(time.time())
    first = await a.webhook_callback(HostWrapped(signed(retry_payload, appid="bridge-app-coal", secret=secret, now=now2)))
    assert first == ({"code": "inbox_unavailable"}, 503)
    assert len(a.webhook.replays.items) == before_replays
    assert not a.webhook.online
    assert not a.webhook.in_flight and a.webhook.active == 0 and owner.inbox.callback_active == 0
    second = await a.webhook_callback(HostWrapped(signed(retry_payload, appid="bridge-app-coal", secret=secret, now=now2)))
    assert second == ({"op": 12}, 200)
    assert a.webhook.online
    assert len(a.webhook.replays.items) == before_replays + 1
    assert "retry-after-fail" in [row["payload"]["id"] for row in owner.inbox.pending(a.identity.settings_key)]

    never = asyncio.Event()

    async def hanging_accept(envelope):
        await never.wait()

    monkeypatch.setattr(a.ingress, "accept", hanging_accept)
    hanging = asyncio.create_task(a.webhook_callback(HostWrapped(signed(event("hang", 5), appid="bridge-app-coal", secret=secret, now=int(time.time())))))
    await wait_until(lambda: a.webhook.active == 1 and owner.inbox.callback_active == 1, seconds=3)
    await a.webhook.aclose()
    assert await hanging == ({"code": "service_stopped"}, 503)
    assert a.webhook.active == 0 and owner.inbox.callback_active == 0
    assert not a.webhook.tasks and not a.webhook.in_flight and a.webhook.stopped


async def test_webhook_not_ready_terminated_revoked_and_host_mismatch(plugin_owner, config):
    owner, ctx = plugin_owner
    secret = "fixture-secret"
    cfg = webhook_config(config, "bridge-wh-state", "bridge-app-state", secret)
    ctx.get_config()["platform"].append(cfg)
    adapter = owner.adapter_classes[WEBHOOK_TYPE](cfg, {}, asyncio.Queue())
    now = int(time.time())
    assert await adapter.webhook_callback(HostWrapped(signed(event("not-ready", 1), appid="bridge-app-state", secret=secret, now=now))) == ({"code": "webhook_not_ready"}, 503)
    adapter.state = "webhook_ready"
    adapter.ingress.start()
    assert await adapter.webhook_callback(SimpleNamespace(headers={}, method="POST")) == ({"code": "host_contract_mismatch"}, 503)
    assert owner.inbox.callback_active == 0
    adapter.revoke()
    assert await adapter.webhook_callback(HostWrapped(signed(event("revoked", 1), appid="bridge-app-state", secret=secret, now=now))) == ({"code": "webhook_not_ready"}, 503)
    await adapter.terminate()
    assert await adapter.webhook_callback(HostWrapped(signed(event("terminated", 1), appid="bridge-app-state", secret=secret, now=now))) == ({"code": "webhook_not_ready"}, 503)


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
