"""Retrying shards stay local and preserve host delivery and status."""
import asyncio
import time

import qq_v2_sdk.transport.http as http_module
import qq_v2_sdk.transport.websocket as ws_module
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.manager import PlatformManager
from astrbot.core.utils.metrics import Metric
from support.gateway_fixtures import group_env as group_env
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from support.payloads import chat_payload
from support.host_harness import HostConfig


class FaultSocket:
    def __init__(self, session, gate, broken):
        self.session, self.gate, self.broken = session, gate, broken
        self.calls = 0

    async def ws_connect(self, *args, **kwargs):
        await self.gate.wait()
        self.calls += 1
        if self.broken():
            raise OSError("synthetic shard connect failure")
        return await self.session.ws_connect(*args, **kwargs)


async def test_retrying_shard_preserves_host_delivery_and_recovers_without_reload(group_env, plugin_module, tmp_path, monkeypatch):
    e = group_env
    e.suggestion[0] = 2
    host = HostConfig(tmp_path / "host.json", {**e.config, "shard_mode": "auto"})
    host["platform_settings"] = {}
    host.save_config()
    ctx, queue = context(), asyncio.Queue()
    ctx.get_config = lambda *args: host
    ctx.platform_manager = PlatformManager(host, queue)
    monkeypatch.setattr(http_module.HTTPTransport, "_make_session", lambda self: e.http._factory())
    async def no_metrics(**kwargs):
        pass
    monkeypatch.setattr(Metric, "upload", no_metrics)
    gate, parked, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    broken, faults = [True], []
    async def fault_sleep(delay):
        if release.is_set():
            await asyncio.sleep(delay)
        elif delay >= 16:
            parked.set()
            await release.wait()
        else:
            await asyncio.sleep(0)
    original_init = ws_module.Gateway.__init__
    def init(self, *args, **kwargs):
        original_init(self, *args, **kwargs, sleep=fault_sleep if kwargs["shard"][0] == 1 else asyncio.sleep, jitter=lambda: 0)
        if self.shard[0] == 1:
            socket = FaultSocket(self.ws_session, gate, lambda: broken[0])
            faults.append(socket)
            self.ws_session = socket
    monkeypatch.setattr(ws_module.Gateway, "__init__", init)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        await ctx.platform_manager.reload(host["platform"][0])
        instance = next(iter(owner.instances))
        assert (await asyncio.wait_for(e.handshakes.get(), 2))["d"]["shard"] == [0, 2]
        await asyncio.wait_for(e.beats.get(), 2)
        gate.set()
        await asyncio.wait_for(parked.wait(), 2)
        assert faults[0].calls == 5 and not instance._run_task.done()
        await e.sockets[0].send_json(chat_payload(message_id="healthy-while-peer-retrying", timestamp=time.time(), text="hello"))
        event = await asyncio.wait_for(queue.get(), 1)
        assert event.message_obj.message_id == "healthy-while-peer-retrying"
        await event.send(MessageChain([Plain("still receiving")]))
        event.cleanup_temporary_local_files()
        assert e.messages == [("/v2/groups/group-one/messages", {"markdown": {"content": "still receiving"}, "msg_type": 2,
            "msg_id": "healthy-while-peer-retrying", "msg_seq": 1})]
        assert instance.http.session.calls[-1][1] == "https://api.bot.qq.com/v2/groups/group-one/messages"
        status = instance.runtime_status()
        assert status["state"] == "degraded" and not status["online"]
        assert status["message_ready"] and status["ws_available"]
        group = status["gateway_group"]
        assert group["planned"] == 2 and group["connected"] == 1 and len(group["shards"]) == 2
        node = group["shards"][1]
        assert node["state"] == "backoff" and node["recovery"] is None
        assert node["failure"]["code"] == "gateway_io_failure"
        assert node["consecutive_failures"] == 5 and node["next_retry_at"] is not None
        assert not instance.gateway.session.closed and sum(not t.done() for t in instance.gateway.tasks) == 2
        broken[0] = False
        release.set()
        login = await asyncio.wait_for(e.handshakes.get(), 2)
        await asyncio.wait_for(e.beats.get(), 2)
        assert login["op"] == 2 and login["d"]["shard"] == [1, 2]
        assert instance.runtime_status()["online"] and faults[0].calls == 6
        assert instance.gateway.budget.remaining == 93
    finally:
        gate.set()
        release.set()
        await plugin_module.terminate_owner(owner)
    assert not owner.instances and not ctx.platform_manager.get_insts() and not owner.delivery_slots.events
    assert instance._run_task.done() and instance.gateway.session.closed and instance.ingress.worker.done()
    assert all(not g.tasks and g.ws is None for g in instance.gateway.gateways)
