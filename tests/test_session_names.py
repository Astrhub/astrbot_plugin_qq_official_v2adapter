"""Bounded display-name warming and AstrBot 4.30 session auto-naming / override gates."""

import asyncio
import copy
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from astrbot.core.umo_alias import get_event_auto_name
from test_lifecycle import context
from test_lifecycle import plugin_module as plugin_module
from test_messaging_state import NOW, chat_payload

from v2.errors import V2Error
from v2.group_tools import GroupTools
from v2.messaging.convert import convert_chat
from v2.models import InstanceKey
from v2.profiles.session_names import SessionDisplayNames
from v2.protocol import RawEnvelope


@pytest.fixture
async def named_receiver(plugin_module, config, monkeypatch, tmp_path):
    monkeypatch.setattr(plugin_module.StarTools, "get_data_dir", lambda *args: tmp_path)
    ctx = context()
    ctx.get_config()["platform"].append(copy.deepcopy(config))
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    owner.messages.clock = lambda: NOW
    instance = owner.adapter_class(ctx.get_config()["platform"][0], {"unique_session": False}, asyncio.Queue())
    try:
        yield owner, instance
    finally:
        await owner.terminate()


async def test_session_display_names_cache_coalesce_cooldown_and_eviction(config):
    identity = InstanceKey.from_config(config)
    now = [100.0]
    calls = []
    release = asyncio.Event()
    entered = asyncio.Event()
    mode = ["ok"]

    async def request(spec, *, before_send=None):
        if before_send:
            before_send()
        path = urlsplit(spec.url).path
        calls.append((spec.method, path))
        if mode[0] == "slow":
            entered.set()
            await release.wait()
        if mode[0] == "timeout":
            await asyncio.sleep(0.2)
        if mode[0] == "deny":
            raise V2Error("qq_forbidden", "fixture", status=403, phase="rejected")
        if path == "/v2/groups/g1/info":
            return SimpleNamespace(data={"group_openid": "g1", "group_name": "测试群", "group_member_num": 42})
        if path == "/v2/groups/g2/info":
            return SimpleNamespace(data={"group_openid": "g2", "group_name": "二号群", "group_member_num": 5})
        if path == "/v2/groups/g3/info":
            return SimpleNamespace(data={"group_openid": "g3", "group_name": "三号群", "group_member_num": 8})
        if path == "/channels/c1":
            return SimpleNamespace(data={"id": "c1", "name": "公告子频道"})
        if path == "/v2/users/u1/info":
            return SimpleNamespace(data={"username": "私聊昵称", "avatar": "https://q.qlogo.cn/u", "allow_proactive_msg": True})
        return SimpleNamespace(data={"group_openid": "other", "group_name": "wrong"})

    cache = SessionDisplayNames(
        identity,
        SimpleNamespace(request=request),
        clock=lambda: now[0],
        cache_ttl=3600,
        failure_ttl=300,
        max_size=2,
        timeout=0.05,
    )
    try:
        # Concurrent misses coalesce to one upstream call and cache for cache_ttl.
        mode[0] = "slow"
        first = asyncio.create_task(cache.warm("group", "g1"))
        second = asyncio.create_task(cache.warm("group", "g1"))
        await asyncio.wait_for(entered.wait(), 1)
        release.set()
        r1, r2 = await asyncio.gather(first, second)
        assert r1 == r2 == {"name": "测试群", "member_count": 42}
        assert calls == [("GET", "/v2/groups/g1/info")]
        mode[0] = "ok"
        assert await cache.warm("group", "g1") == {"name": "测试群", "member_count": 42}
        assert len(calls) == 1

        # Channel and C2C lookups work and bounded LRU evicts the oldest entry.
        assert await cache.warm("channel", "c1") == {"name": "公告子频道"}
        assert await cache.warm("c2c", "u1") == {"name": "私聊昵称"}
        assert cache.lookup("group", "g1") is None
        assert cache.lookup("channel", "c1") == {"name": "公告子频道"}
        assert cache.lookup("c2c", "u1") == {"name": "私聊昵称"}

        # Failures and timeouts cache negatively for failure_ttl without raising.
        mode[0] = "deny"
        assert await cache.warm("group", "g2") == {}
        assert await cache.warm("group", "g2") == {}
        assert calls.count(("GET", "/v2/groups/g2/info")) == 1
        now[0] += 301
        mode[0] = "ok"
        assert await cache.warm("group", "g2") == {"name": "二号群", "member_count": 5}
        assert calls.count(("GET", "/v2/groups/g2/info")) == 2

        mode[0] = "timeout"
        assert await cache.warm("group", "g3") == {}
        assert calls.count(("GET", "/v2/groups/g3/info")) == 1

        # Mismatched group_openid is rejected.
        mode[0] = "ok"
        assert await cache.warm("group", "wrong-id") == {}
    finally:
        await cache.close()


async def test_consumer_warms_group_channel_and_c2c_auto_names(named_receiver):
    owner, instance = named_receiver
    calls = []

    async def request(spec, *, before_send=None):
        if before_send:
            before_send()
        path = urlsplit(spec.url).path
        calls.append((spec.method, path))
        if path == "/v2/groups/group-one/info":
            return SimpleNamespace(data={"group_openid": "group-one", "group_name": "Elin交流群", "group_member_num": 18})
        if path == "/channels/chan-one":
            return SimpleNamespace(data={"id": "chan-one", "name": "闲聊频道"})
        if path == "/v2/users/c2c-user/info":
            return SimpleNamespace(data={"username": "小明", "avatar": "https://q.qlogo.cn/u", "allow_proactive_msg": True})
        raise AssertionError(path)

    instance.http.request = request
    key = instance.identity.settings_key

    # 1. Group without inbound group_name -> background warm populates cache for auto-naming.
    group_payload = chat_payload("GROUP_AT_MESSAGE_CREATE", message_id="m-group", target="group-one")
    owner.inbox.accept(key, RawEnvelope(group_payload, NOW))
    task = instance.consumer._schedule_warm_next()
    assert task is not None
    await task
    assert instance.consumer.step()
    group_event = instance._event_queue.get_nowait()
    assert group_event.message_obj.group.group_name == "Elin交流群"
    assert group_event.message_obj.group.member_count == 18
    assert group_event.raw_data == group_payload
    assert get_event_auto_name(group_event, fallback_to_id=False) == "Elin交流群"
    group_event.cleanup_temporary_local_files()

    # 2. Channel without inbound channel_name -> fetched via /channels/{id}.
    chan_payload = chat_payload("AT_MESSAGE_CREATE", message_id="m-chan", target="chan-one")
    owner.inbox.accept(key, RawEnvelope(chan_payload, NOW))
    task = instance.consumer._schedule_warm_next()
    assert task is not None
    await task
    assert instance.consumer.step()
    chan_event = instance._event_queue.get_nowait()
    assert chan_event.message_obj.group.group_name == "闲聊频道"
    assert get_event_auto_name(chan_event, fallback_to_id=False) == "闲聊频道"
    chan_event.cleanup_temporary_local_files()

    # 3. C2C without author.username -> fetched via /v2/users/{openid}/info.
    c2c_payload = chat_payload("C2C_MESSAGE_CREATE", message_id="m-c2c", sender="c2c-user")
    c2c_payload["d"]["author"].pop("username", None)
    owner.inbox.accept(key, RawEnvelope(c2c_payload, NOW))
    task = instance.consumer._schedule_warm_next()
    assert task is not None
    await task
    assert instance.consumer.step()
    c2c_event = instance._event_queue.get_nowait()
    assert c2c_event.get_sender_name() == "小明"
    assert c2c_event.raw_data == c2c_payload
    assert get_event_auto_name(c2c_event, fallback_to_id=False) == "小明"
    c2c_event.cleanup_temporary_local_files()

    # 4. C2C with author.username already present -> skips lookup.
    c2c_named = chat_payload("C2C_MESSAGE_CREATE", message_id="m-c2c-named", sender="c2c-other")
    owner.inbox.accept(key, RawEnvelope(c2c_named, NOW))
    assert instance.consumer._schedule_warm_next() is None
    assert instance.consumer.step()
    c2c_named_event = instance._event_queue.get_nowait()
    assert c2c_named_event.get_sender_name() == "same-name"
    c2c_named_event.cleanup_temporary_local_files()

    assert calls == [
        ("GET", "/v2/groups/group-one/info"),
        ("GET", "/channels/chan-one"),
        ("GET", "/v2/users/c2c-user/info"),
    ]


async def test_session_names_merge_race_and_non_blocking_delivery(named_receiver):
    owner, instance = named_receiver
    now = [NOW]
    owner.profiles.clock = lambda: now[0]
    instance.session_names.clock = lambda: now[0]
    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = []

    async def request(spec, *, before_send=None):
        if before_send:
            before_send()
        path = urlsplit(spec.url).path
        calls.append(path)
        if path == "/v2/groups/g-slow/info":
            entered.set()
            await gate.wait()
            return SimpleNamespace(data={"group_openid": "g-slow", "group_name": "慢响应群", "group_member_num": 15})
        if path == "/v2/groups/g-race/info":
            entered.set()
            await gate.wait()
            return SimpleNamespace(data={"group_openid": "g-race", "group_name": "旧群名", "group_member_num": 9})
        if path == "/v2/groups/g-count/info":
            return SimpleNamespace(data={"group_openid": "g-count", "group_name": "补齐群名", "group_member_num": 30})
        if path == "/v2/groups/g-nameless/info":
            return SimpleNamespace(data={"group_openid": "g-nameless", "group_name": "   ", "group_member_num": 7})
        if path == "/v2/users/u-stale/info":
            return SimpleNamespace(data={"username": "最新昵称", "avatar": "https://q.qlogo.cn/u", "allow_proactive_msg": True})
        if path == "/v2/users/u-blank/info":
            return SimpleNamespace(data={"username": "有效昵称", "avatar": "https://q.qlogo.cn/u", "allow_proactive_msg": True})
        raise AssertionError(path)

    instance.http.request = request
    key = instance.identity.settings_key

    # 1. Remember merges fields so cached member_count survives a name-only remember.
    instance.session_names.remember("group", "g-merge", name="初始群", member_count=42)
    instance.session_names.remember("group", "g-merge", name="更新群")
    assert instance.session_names.lookup("group", "g-merge") == {"name": "更新群", "member_count": 42}

    # Member-count-only remember does not suppress the initial name warm; nameless fetch still cools down.
    instance.session_names.remember("group", "g-count", member_count=12)
    assert await instance.session_names.warm("group", "g-count") == {"name": "补齐群名", "member_count": 30}
    assert await instance.session_names.warm("group", "g-nameless") == {"member_count": 7}
    assert await instance.session_names.warm("group", "g-nameless") == {"member_count": 7}
    assert calls.count("/v2/groups/g-nameless/info") == 1

    # 2. An in-flight lookup never overwrites a newer remember() entry.
    in_flight = asyncio.create_task(instance.session_names.warm("group", "g-race"))
    await asyncio.wait_for(entered.wait(), 1)
    instance.session_names.remember("group", "g-race", name="最新群名")
    gate.set()
    assert await in_flight == {"name": "最新群名"}
    assert instance.session_names.lookup("group", "g-race") == {"name": "最新群名"}

    # 3. ChatConsumer.run() delivers queued messages without waiting for a slow lookup.
    entered.clear()
    gate.clear()
    instance.runtime_status = lambda: {"message_ready": True}
    owner.inbox.accept(key, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE", message_id="m-slow-1", target="g-slow"), NOW))
    owner.inbox.accept(key, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE", message_id="m-fast-2", target="g-merge"), NOW))
    instance.consumer.start()
    try:
        first_event = await asyncio.wait_for(instance._event_queue.get(), 1)
        second_event = await asyncio.wait_for(instance._event_queue.get(), 1)
        assert not gate.is_set()  # Both queued messages were delivered while the slow lookup was still blocked.
        assert first_event.message_obj.message_id == "m-slow-1"
        assert second_event.message_obj.message_id == "m-fast-2"
        assert second_event.message_obj.group.group_name == "更新群"
        assert second_event.message_obj.group.member_count == 42
        first_event.cleanup_temporary_local_files()
        second_event.cleanup_temporary_local_files()
        await asyncio.wait_for(entered.wait(), 1)
        gate.set()
        for _ in range(40):
            if instance.session_names.lookup("group", "g-slow"):
                break
            await asyncio.sleep(0.01)
        assert instance.session_names.lookup("group", "g-slow") == {"name": "慢响应群", "member_count": 15}
    finally:
        await instance.consumer.close()

    # 4. Whitespace-only inbound names trigger warming and are replaced by apply().
    blank_group = chat_payload("GROUP_AT_MESSAGE_CREATE", message_id="m-blank-g", target="g-merge")
    blank_group["d"]["group_name"] = "   "
    owner.inbox.accept(key, RawEnvelope(blank_group, NOW))
    assert instance.consumer.step()
    blank_group_event = instance._event_queue.get_nowait()
    assert blank_group_event.message_obj.group.group_name == "更新群"
    blank_group_event.cleanup_temporary_local_files()

    blank_c2c = chat_payload("C2C_MESSAGE_CREATE", message_id="m-blank-u", sender="u-blank")
    blank_c2c["d"]["author"]["username"] = "   "
    owner.inbox.accept(key, RawEnvelope(blank_c2c, NOW))
    task = instance.consumer._schedule_warm_next()
    assert task is not None
    await task
    assert instance.consumer.step()
    blank_c2c_event = instance._event_queue.get_nowait()
    assert blank_c2c_event.get_sender_name() == "有效昵称"
    blank_c2c_event.cleanup_temporary_local_files()

    # 5. Fresh C2C profile cache skips lookup; stale C2C profile triggers refresh and yields to fresh fetch.
    owner.profiles.merge(
        instance.identity.robot, "c2c", "u-fresh", "u-fresh",
        {"nickname": "缓存新昵称"}, source="current_chat", as_of=now[0], received=now[0], kind="user_openid",
    )
    fresh_c2c = chat_payload("C2C_MESSAGE_CREATE", message_id="m-fresh-u", sender="u-fresh")
    fresh_c2c["d"]["author"].pop("username", None)
    owner.inbox.accept(key, RawEnvelope(fresh_c2c, NOW))
    assert instance.consumer._schedule_warm_next() is None
    assert instance.consumer.step()
    fresh_c2c_event = instance._event_queue.get_nowait()
    assert fresh_c2c_event.get_sender_name() == "缓存新昵称"
    fresh_c2c_event.cleanup_temporary_local_files()

    owner.profiles.merge(
        instance.identity.robot, "c2c", "u-stale", "u-stale",
        {"nickname": "过期旧昵称"}, source="current_chat", as_of=now[0] - 600, received=now[0] - 600, kind="user_openid",
    )
    stale_c2c = chat_payload("C2C_MESSAGE_CREATE", message_id="m-stale-u", sender="u-stale")
    stale_c2c["d"]["author"].pop("username", None)
    owner.inbox.accept(key, RawEnvelope(stale_c2c, NOW))
    task = instance.consumer._schedule_warm_next()
    assert task is not None
    await task
    assert instance.consumer.step()
    stale_c2c_event = instance._event_queue.get_nowait()
    assert stale_c2c_event.get_sender_name() == "最新昵称"
    stale_c2c_event.cleanup_temporary_local_files()


def test_channel_name_conversion_validation(config):
    payload = chat_payload("AT_MESSAGE_CREATE", target="chan-1")
    payload["d"]["channel_name"] = "公告频道"
    chat = convert_chat(InstanceKey.from_config(config), RawEnvelope(payload, NOW))
    assert chat.message.group.group_name == "公告频道"

    bad = chat_payload("AT_MESSAGE_CREATE", target="chan-1")
    bad["d"]["channel_name"] = "bad\nname"
    bad_chat = convert_chat(InstanceKey.from_config(config), RawEnvelope(bad, NOW))
    assert bad_chat.message.group.group_name is None


async def test_group_tools_default_session_gate_follows_430_config():
    target_umo = "p:GroupMessage:g"
    other_umo = "p:GroupMessage:other"
    session_cfg = {"plugin_set": ["*"], "disabled_plugins": []}
    default_cfg = {"plugin_set": ["*"], "disabled_plugins": []}
    seen_umos = []
    reserved = [False]

    def get_config(umo=None):
        seen_umos.append(umo)
        return session_cfg if umo == target_umo else default_cfg

    ctx = SimpleNamespace(
        get_config=get_config,
        get_registered_star=lambda name: SimpleNamespace(name=name, reserved=reserved[0]),
    )
    tools = GroupTools(SimpleNamespace(context=ctx))
    assert await tools._session_plugin_enabled(target_umo, "astrbot_plugin_qq_official_v2adapter") is True

    session_cfg["disabled_plugins"] = ["astrbot_plugin_qq_official_v2adapter"]
    assert await tools._session_plugin_enabled(target_umo, "astrbot_plugin_qq_official_v2adapter") is False
    assert await tools._session_plugin_enabled(other_umo, "astrbot_plugin_qq_official_v2adapter") is True

    reserved[0] = True
    assert await tools._session_plugin_enabled(target_umo, "astrbot_plugin_qq_official_v2adapter") is True

    reserved[0] = False
    session_cfg["disabled_plugins"] = []
    session_cfg["plugin_set"] = ["other-plugin"]
    assert await tools._session_plugin_enabled(target_umo, "astrbot_plugin_qq_official_v2adapter") is False
    assert await tools._session_plugin_enabled(other_umo, "astrbot_plugin_qq_official_v2adapter") is True

    session_cfg["plugin_set"] = ["astrbot_plugin_qq_official_v2adapter"]
    assert await tools._session_plugin_enabled(target_umo, "astrbot_plugin_qq_official_v2adapter") is True
    assert seen_umos == [target_umo, target_umo, other_umo, target_umo, target_umo, other_umo, target_umo]
