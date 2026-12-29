"""Real loopback WS groups and deterministic robot-wide Session budgets."""
import asyncio
import copy
import sqlite3

import pytest
from qq_v2_sdk import RawEnvelope
from qq_v2_sdk.transport.shards import ShardIngress
from qq_v2_sdk.transport.websocket import Gateway
from support.gateway_fixtures import group_env as group_env
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from transport_assembly import (
    HELLO,
    READY,
    FakeGatewayHTTP,
    FakeWS,
    wait_until,
)

from v2.connection_config import saved_connection
from v2.models import InstanceKey


async def test_host_reload_group_retains_raw_owner_and_leaves_no_children(group_env, plugin_module, tmp_path, monkeypatch):
    import importlib
    import time

    from astrbot.core.platform.manager import PlatformManager
    from support.host_harness import context
    from support.payloads import chat_payload
    from support.host_harness import HostConfig

    e = group_env
    cfg = {**e.config, "shard_mode": "auto"}
    host = HostConfig(tmp_path / "host.json", cfg)
    host["platform_settings"] = {}
    host.save_config()
    ctx, queue = context(), asyncio.Queue()
    ctx.get_config = lambda *args: host
    ctx.platform_manager = PlatformManager(host, queue)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    module = importlib.import_module("qq_v2_sdk.transport.http")
    monkeypatch.setattr(module.HTTPTransport, "_make_session", lambda self: e.http._factory())
    instances = []
    try:
        key = InstanceKey.from_config(cfg).settings_key
        old = chat_payload(message_id="retained-before-shards", timestamp=time.time(), text="hello")
        owner.inbox.accept(key, RawEnvelope(old, time.time()))
        for _ in range(3):
            await ctx.platform_manager.reload(host["platform"][0])
            instance = next(iter(owner.instances))
            instances.append(instance)
            logins = [await asyncio.wait_for(e.handshakes.get(), 2) for _ in range(3)]
            for _ in range(3):
                await asyncio.wait_for(e.beats.get(), 2)
            assert all(login["op"] == 2 for login in logins), "reload must not restore Session/seq"
            assert instance.runtime_status()["online"] and instance.gateway.status()["planned"] == 3
            assert instance.identity.settings_key == key
            assert len({id(g.ingress) for g in instance.gateway.gateways}) == 3
            assert all(g.ingress.ingress is instance.ingress for g in instance.gateway.gateways)
            if len(instances) == 1:
                event = await asyncio.wait_for(queue.get(), 2)
                assert event.raw_data == old and event.session_id == "group-one"
                event.cleanup_temporary_local_files()
            else:
                assert queue.empty()
            assert all(i.gateway.session.closed and i.http.session.closed and i.consumer.task.done() for i in instances[:-1])
        assert e.requests.count(("GET", "/gateway/bot")) == 1
        assert instances[-1].gateway.budget.remaining == 91
    finally:
        await plugin_module.terminate_owner(owner)
    assert not owner.instances and not owner.delivery_slots.events and not ctx.platform_manager.get_insts()
    assert all(i.gateway.session.closed and not i.gateway.tasks and i.ingress.worker.done() for i in instances)


@pytest.mark.parametrize("failure", ["sqlite_readonly", "sqlite_full"])
async def test_fresh_identify_survives_optional_sqlite_write_failure_without_resurrecting_rosters(plugin_module, config, failure):
    ctx = context()
    configs = [saved_connection({**config, "id": f"v2-{name}", "appid": f"robot-{name}",
                                 "intents": config["intents"] | (1 << 24)}) for name in ("a", "b")]
    ctx.get_config()["platform"].extend(configs)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    task = None
    try:
        a, b = [owner.adapter_class(copy.deepcopy(cfg), {}, asyncio.Queue()) for cfg in configs]
        store = owner.profiles
        for instance, group in ((a, "g"), (a, "h"), (b, "g")):
            robot = instance.identity.robot
            store.set_continuity(robot, "group", group, True)
            revision = store.revision(robot, "group", group)
            assert store.record_roster(robot, "group", group,
                [{"member_openid": "member", "username": group}],
                started_revision=revision, started_at=store.clock())
        first, second = FakeWS([HELLO, READY, 4006]), FakeWS([HELLO, READY])
        http = FakeGatewayHTTP(a.identity, [first, second])
        a.ingress.start()
        gateway = Gateway(http, ShardIngress(a.ingress), guard=a.check_generation, on_fresh=a.gateway.on_fresh,
                          sleep=lambda delay: asyncio.sleep(0), jitter=lambda: 0)
        a.gateway.gateways = [gateway]
        other = Gateway(FakeGatewayHTTP(b.identity, []), ShardIngress(b.ingress), guard=b.check_generation)
        b.gateway.gateways = [other]
        other.connected, other.last_ack = True, other.clock()
        assert b.profiles.cached_roster("g") is not None
        original_gap = store.mark_gap
        if failure == "sqlite_readonly":
            store.db.execute("PRAGMA query_only=ON")
        else:
            def disk_full(*args, **kwargs):
                raise sqlite3.OperationalError("database or disk is full")
            store.mark_gap = disk_full
        task = asyncio.create_task(gateway.run())
        await asyncio.wait_for(second.idle.wait(), 2)
        await wait_until(lambda: gateway.online)
        assert [ws.sent[0]["op"] for ws in (first, second)] == [2, 2]
        assert owner.profiles.last_error == "profile_storage_unavailable"
        assert all(a.profiles.get_roster_status(group)["continuous"] is False for group in ("g", "h"))
        assert b.profiles.cached_roster("g") is not None
        assert b.profiles.get_roster_status("g")["complete"] is True
        assert gateway.online and a.runtime_status()["profiles"]["last_error"] == "profile_storage_unavailable"
        store.db.execute("PRAGMA query_only=OFF")
        store.mark_gap = original_gap
        rows = []
        async def refresh(group, cursor, *, guard=None):
            if guard is not None:
                guard()
            rows.append((group, cursor))
            return {"members": [{"member_openid": "member", "username": "now"}], "next_cursor": ""}
        a.profiles.reads.get_group_member_list = refresh
        assert (await a.profiles.refresh_roster("g"))["continuous"] is True
        assert rows == [("g", "")]
        assert a.profiles.cached_roster("g") is not None
        assert a.profiles.get_roster_status("h")["continuous"] is False
        assert b.profiles.cached_roster("g") is not None
        assert (await a.profiles.refresh_roster("h"))["continuous"] is True
        assert a.profiles.cached_roster("h") is not None and owner.profiles.last_error is None
        a._revoked = True
        with pytest.raises(RuntimeError) as stale:
            a.gateway.on_fresh()
        assert stale.value.code == "stale_generation"
        a._revoked = False
    finally:
        if "original_gap" in locals():
            store.mark_gap = original_gap
        owner.profiles.db.execute("PRAGMA query_only=OFF")
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await plugin_module.terminate_owner(owner)
