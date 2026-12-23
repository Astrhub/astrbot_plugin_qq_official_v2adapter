"""SDK transport edge behavior: backpressure, intake failures and shard budgets."""

import asyncio

import pytest
from aiohttp import web
from qq_v2_sdk.transport.config import TransportConfig
from qq_v2_sdk.transport.http import HTTPTransport
from qq_v2_sdk.transport.shards import GatewayGroup, IdentifyBudget, ShardIngress
from qq_v2_sdk.transport.websocket import Gateway
from test_transport_http import MappedSession, upstream
from test_transport_receive import (
    HELLO,
    READY,
    FakeGatewayHTTP,
    FakeWS,
    event,
    gateway_document,
    wait_until,
)

from v2.connection_config import receiver_conflict
from v2.errors import V2Error
from v2.models import InstanceKey, RobotKey
from v2.transport.inbox import Ingress, RawInbox


def _bind_ws_session(gateway_cls, http):
    """Point every group-created Gateway at the fake HTTP session."""
    original = gateway_cls.__init__

    def init(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.ws_session = http

    return init


def test_shared_robot_key_hits_one_identify_budget_and_separates_environments(config):
    left = InstanceKey("left", RobotKey(config["appid"], "production"), shard=(0, 2), shard_mode="manual")
    right = InstanceKey("right", RobotKey(config["appid"], "production"), shard=(1, 2), shard_mode="manual")
    sandbox = InstanceKey("sandbox", RobotKey(config["appid"], "sandbox"), shard=(0, 2), shard_mode="manual")
    other = InstanceKey("other", RobotKey("other-app", "production"), shard=(0, 2), shard_mode="manual")

    budgets = {}
    for key in (left, right, sandbox, other):
        budgets.setdefault(key.robot, IdentifyBudget())

    assert len(budgets) == 3
    assert budgets[left.robot] is budgets[right.robot]
    assert budgets[left.robot] is not budgets[sandbox.robot]
    assert budgets[left.robot] is not budgets[other.robot]
    assert not receiver_conflict(left, right)
    assert receiver_conflict(left, InstanceKey("overlap", left.robot, shard=(0, 2), shard_mode="manual"))
    assert not receiver_conflict(left, other)


async def test_gateway_queue_full_reconnects_without_advancing_uncommitted_seq(config, tmp_path):
    inbox = RawInbox(tmp_path / "inbox")
    ingress = Ingress(inbox, "app")
    ingress.start()
    gate = asyncio.Event()
    committed = []

    class BlockingIngress(ShardIngress):
        async def accept(self, envelope):
            if envelope.payload.get("op") == 0 and envelope.payload.get("t") not in ("READY", "RESUMED"):
                await gate.wait()
            result = await super().accept(envelope)
            if envelope.payload.get("op") == 0 and envelope.payload.get("t") not in ("READY", "RESUMED"):
                committed.append(envelope.payload.get("s"))
            return result

    cursor = BlockingIngress(ingress)
    first = FakeWS([HELLO, READY, event(id="ev-2", seq=2), event(id="ev-3", seq=3),
                    event(id="ev-4", seq=4), event(id="ev-5", seq=5)])
    second = FakeWS([HELLO, {"op": 0, "s": 1, "t": "RESUMED", "d": ""}])
    http = FakeGatewayHTTP(InstanceKey.from_config(config), [first, second])
    http.transport_config = TransportConfig(gateway_queue_size=1)
    failures = []

    async def sleep(delay):
        if gateway.last_failure is not None:
            failures.append(gateway.last_failure)
        await asyncio.sleep(0)

    gateway = Gateway(http, cursor, attempts=3, sleep=sleep, jitter=lambda: 0)
    task = asyncio.create_task(gateway.run())
    try:
        await wait_until(lambda: http.connects == 2, seconds=2)
        await wait_until(lambda: second.sent, seconds=2)
        assert first.closed and second.sent[0]["op"] == 6
        assert second.sent[0]["d"]["seq"] == 1
        assert failures and failures[0]["code"] == "gateway_queue_full"
        assert cursor.last_sequence == 1 and committed == []
        assert all(row["payload"].get("id") is None for row in inbox.pending("app"))
    finally:
        gate.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gateway.close()
        await ingress.close()
        inbox.close()


@pytest.mark.parametrize("code", ["queue_full", "inbox_full", "inbox_unavailable"])
async def test_single_shard_ingress_failure_exits_group_with_original_code(config, tmp_path, monkeypatch, code):
    inbox = RawInbox(tmp_path / "inbox")
    ingress = Ingress(inbox, "app")
    ingress.start()
    original = ingress.accept

    async def reject(envelope):
        if envelope.payload.get("op") == 0 and envelope.payload.get("t") not in ("READY", "RESUMED"):
            raise V2Error(code, "injected intake failure", status=503)
        return await original(envelope)

    monkeypatch.setattr(ingress, "accept", reject)
    http = FakeGatewayHTTP(InstanceKey.from_config(config), [FakeWS([HELLO, READY, event(id="ev-fail", seq=2)])])
    group = GatewayGroup(http, ingress, IdentifyBudget(), sleep=lambda delay: asyncio.sleep(0), jitter=lambda: 0)
    monkeypatch.setattr(Gateway, "__init__", _bind_ws_session(Gateway, http))
    try:
        with pytest.raises(V2Error) as exc:
            await asyncio.wait_for(group.run(), 2)
        assert exc.value.code == code and group.state == "failed" and group.planned == 1
        assert inbox.count("app") == 1
        assert group.gateways[0].ingress.last_sequence == 1
        assert all(row["payload"].get("id") != "ev-fail" for row in inbox.pending("app"))
    finally:
        await group.close()
        await ingress.close()
        inbox.close()


async def test_multi_shard_ingress_failure_stops_only_fault_shard_and_keeps_healthy_peer(config, tmp_path, monkeypatch):
    inbox = RawInbox(tmp_path / "inbox")
    ingress = Ingress(inbox, "app")
    ingress.start()
    original = ingress.accept
    failed_seq = [None]

    async def reject(envelope):
        if envelope.payload.get("op") == 0 and envelope.payload.get("t") not in ("READY", "RESUMED") and envelope.shard == (0, 2):
            failed_seq[0] = envelope.payload.get("s")
            raise V2Error("inbox_full", "injected intake failure", status=503)
        return await original(envelope)

    monkeypatch.setattr(ingress, "accept", reject)
    handshakes, sockets = asyncio.Queue(), {}
    info = {"url": ""}

    async def handle(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "fixture-group-token", "expires_in": 7200})
        if request.path == "/gateway/bot":
            return web.json_response(gateway_document(info["url"], shards=2))
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json(HELLO)
        login = await ws.receive_json()
        shard = login["d"]["shard"][0] if login["op"] == 2 else int(login["d"]["session_id"].split("-")[-1])
        sockets[shard] = ws
        handshakes.put_nowait(login)
        seq = 101 if shard == 0 else 201
        await ws.send_json({"op": 0, "s": seq, "t": "READY", "d": {"session_id": f"session-{shard}", "user": {"id": "real-bot"}}})
        async for msg in ws:
            value = msg.json()
            if value["op"] == 1:
                await ws.send_json({"op": 11})
        return ws

    async with upstream(handle) as base:
        info["url"] = base.replace("http:", "ws:") + "/ws"
        session = MappedSession(base)
        transport = HTTPTransport(InstanceKey.from_config({**config, "shard_mode": "auto"}), config["secret"], session_factory=lambda: session)
        group = GatewayGroup(transport, ingress, IdentifyBudget())
        task = asyncio.create_task(group.run())
        try:
            logins = [await asyncio.wait_for(handshakes.get(), 2) for _ in range(2)]
            assert sorted(login["d"]["shard"] for login in logins) == [[0, 2], [1, 2]]
            await wait_until(lambda: group.online, seconds=2)
            await sockets[0].send_json(event(id="ev-bad", seq=102))
            await wait_until(lambda: 0 in group.terminal_failures, seconds=2)
            assert group.state == "degraded" and group.available and not group.online and not task.done()
            assert group.status()["shards"][0]["state"] == "failed"
            assert group.status()["shards"][0]["recovery"] == "reload_required"
            assert group.status()["shards"][0]["failure"]["code"] == "handler_failed"
            await sockets[1].send_json(event(id="ev-good", seq=202))
            await wait_until(lambda: group.gateways[1].ingress.last_sequence == 202, seconds=2)
            assert inbox.count("app") == 3
            assert failed_seq[0] == 102
            assert all(row["payload"].get("id") != "ev-bad" for row in inbox.pending("app"))
            assert group.gateways[0].ingress.last_sequence == 101
            assert group.gateways[1].ingress.last_sequence == 202
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await group.close()
            await transport.close()
            await ingress.close()
            inbox.close()
        assert group.session.closed and all(ws.closed for ws in sockets.values())


async def test_resume_4009_and_reidentify_4006_budget_rules(config, tmp_path):
    inbox = RawInbox(tmp_path / "inbox")
    ingress = Ingress(inbox, "app")
    ingress.start()
    first = FakeWS([HELLO, READY])
    resumed = FakeWS([HELLO, {"op": 0, "s": 3, "t": "RESUMED", "d": ""}, 4006])
    fresh = FakeWS([HELLO, READY, 4014])
    http = FakeGatewayHTTP(InstanceKey.from_config(config), [first, resumed, fresh])
    budget = IdentifyBudget()
    cursor = ShardIngress(ingress)
    gateway = Gateway(http, cursor, attempts=3, budget=budget, jitter=lambda: 0,
                      sleep=lambda delay: asyncio.sleep(0) if delay <= 2 else asyncio.Event().wait())
    task = asyncio.create_task(gateway.run())
    try:
        with pytest.raises(V2Error) as exc:
            await wait_until(lambda: gateway.online and cursor.last_sequence == 1)
            first.frames.put_nowait(event(seq=2))
            await wait_until(lambda: cursor.last_sequence == 2)
            first.frames.put_nowait(4009)
            await asyncio.wait_for(task, 2)
        assert exc.value.business_code == 4014 and http.connects == 3
        assert [ws.sent[0]["op"] for ws in (first, resumed, fresh)] == [2, 6, 2]
        assert resumed.sent[0]["d"]["seq"] == 2 and budget.remaining == 98
        assert not gateway.online and not gateway.tasks
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await gateway.close()
        await ingress.close()
        inbox.close()


async def test_ingress_real_queue_full_stops_single_shard(config, tmp_path, monkeypatch):
    inbox = RawInbox(tmp_path / "inbox")
    ingress = Ingress(inbox, "app", capacity=1)
    ingress.start()
    http = FakeGatewayHTTP(InstanceKey.from_config(config), [FakeWS([HELLO, READY, event(seq=5)])])
    group = GatewayGroup(http, ingress, IdentifyBudget(), sleep=lambda delay: asyncio.sleep(0), jitter=lambda: 0)
    monkeypatch.setattr(Gateway, "__init__", _bind_ws_session(Gateway, http))
    original = ingress.accept
    calls = [0]

    async def fill(envelope):
        calls[0] += 1
        if calls[0] == 2:
            old_worker, ingress.worker = ingress.worker, None
            old_worker.cancel()
            await asyncio.gather(old_worker, return_exceptions=True)
            ingress.worker = asyncio.create_task(asyncio.Event().wait())
            future = asyncio.get_running_loop().create_future()
            future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
            ingress.queue.put_nowait((None, 0, future))
        return await original(envelope)

    monkeypatch.setattr(ingress, "accept", fill)
    try:
        with pytest.raises(V2Error) as exc:
            await asyncio.wait_for(group.run(), 2)
        assert exc.value.code == "queue_full" and group.state == "failed"
        assert group.gateways[0].ingress.last_sequence == 1
        assert inbox.count("app") == 1
        assert all(row["payload"].get("s") != 5 for row in inbox.pending("app"))
    finally:
        await group.close()
        await ingress.close()
        inbox.close()
