"""Signed chat reply refs send one menu keyboard without exposing tickets."""

import asyncio
import hashlib
import inspect
import json
import sys
from types import SimpleNamespace

import pytest
from aiohttp import web
from astrbot.core.star.star_handler import star_handlers_registry
from test_interactions import interaction
from test_lifecycle import plugin_module as plugin_module
from test_messaging_delivery import accept
from test_messaging_delivery import receiver as receiver
from test_messaging_state import NOW
from test_service_runtime import bind, publish
from test_transport_http import MappedSession, upstream

from v2.client import V2Client
from v2.errors import V2Error
from v2.extensions.events import EventReplySource
from v2.messaging.store import robot_key
from v2.services.extension import ExtensionService, QQExtension


def split_source(ref):
    signature, separator, payload = ref["source"].partition(".")
    assert separator
    return signature, payload, json.loads(payload)


def ticket_count(owner):
    return owner.messages.db.execute("SELECT count(*) FROM keyboard_tickets").fetchone()[0]


def enable_keyboard(owner, instance, enabled=True):
    key = instance.identity.settings_key
    current = owner.store.get(key)
    saved = owner.store.mutate(
        key, current["revision"], "fixture", operation="save",
        patch={"extensions": {"keyboard_enabled": enabled, "keyboard_execute": False, "ticket_ttl": 120}})
    owner.store.mutate(key, saved["revision"], "fixture", operation="apply")


def assert_public(result, *, fallback, markdown, keyboard):
    assert set(result) == {"sent", "fallback", "markdown", "keyboard", "operation_id", "result"}
    assert result["sent"] is True and result["fallback"] is fallback
    assert result["markdown"] is markdown and result["keyboard"] is keyboard
    assert result["operation_id"] == result["result"]["operation_id"]
    assert result["result"]["state"] == "sent" and type(result["result"]["message_id"]) is str
    dumped = json.dumps(result)
    assert "qv2." not in dumped and "owner_token" not in dumped


@pytest.fixture
async def keyboard_api(receiver):
    owner, instance = receiver
    calls, modes = [], []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "keyboard-fixture", "expires_in": 7200})
        body = await request.json()
        calls.append((request.method, request.path, body))
        if request.method == "PUT" and request.path.startswith("/interactions/"):
            return web.Response(status=204)
        mode = modes.pop(0) if modes else "ok"
        if mode == "timeout":
            await asyncio.sleep(2)
        elif mode == "500":
            return web.json_response({"code": 50055001}, status=500)
        elif isinstance(mode, tuple):
            return web.json_response({"code": mode[1]}, status=mode[0])
        elif isinstance(mode, int):
            return web.json_response({"code": mode})
        return web.json_response({"id": f"menu-keyboard-{len(calls)}", "timestamp": "2027-01-15T08:00:00+08:00"})

    async with upstream(handler) as base:
        instance.http._factory = lambda: MappedSession(base)
        instance.ack_http._factory = lambda: MappedSession(base)
        instance.sender.is_online = lambda: True
        instance.sender.ws_online = lambda: True
        enable_keyboard(owner, instance)
        accept(owner, instance)
        assert instance.consumer.step()
        event = instance._event_queue.get_nowait()
        runtime = owner.plugin_services.runtime
        pkg = runtime.__class__.__module__.rsplit(".", 2)[0]
        modules = sys.modules
        service_cls = modules[pkg + ".services.extension"].ExtensionService
        error_cls = modules[pkg + ".errors"].V2Error
        event_source_cls = modules[pkg + ".extensions.events"].EventReplySource
        client_cls = modules[pkg + ".client"].V2Client
        help_mod = modules[pkg + ".help"]
        meta, consumer = publish(runtime, "keyboard-consumer")
        token = await bind(runtime, meta, consumer, "keyboard")
        ref = {**event.get_extra("qq_v2_reply_ref"), "owner_token": token}
        api = SimpleNamespace(
            owner=owner, instance=instance, service=service_cls(runtime), error=error_cls, event_source=event_source_cls,
            client_cls=client_cls, help=help_mod, runtime=runtime,
            ref=ref, calls=calls, modes=modes, token=token, route=event.route, source=event.bot._source,
            actor=event.get_sender_id(), origin=event.unified_msg_origin,
        )

        def chat(event_name="GROUP_AT_MESSAGE_CREATE", **kwargs):
            accept(owner, instance, event=event_name, **kwargs)
            assert instance.consumer.step()
            item = instance._event_queue.get_nowait()
            signed = {**item.get_extra("qq_v2_reply_ref"), "owner_token": token}
            item.cleanup_temporary_local_files()
            return signed

        api.chat = chat
        event.cleanup_temporary_local_files()
        owner_meta = owner.fixture_metadata
        if owner_meta.module_path is None:
            owner_meta.module_path = type(owner).__module__
        stars = owner.context.get_all_stars()
        if owner_meta not in stars:
            stars.append(owner_meta)
        try:
            yield api
        finally:
            stars = owner.context.get_all_stars()
            if owner_meta in stars:
                stars.remove(owner_meta)
            if meta in stars:
                stars.remove(meta)


def test_send_menu_keyboard_matches_the_contract():
    declaration = vars(QQExtension)["send_menu_keyboard"]
    assert inspect.iscoroutinefunction(declaration) and declaration.__doc__
    assert inspect.signature(ExtensionService.send_menu_keyboard) == inspect.signature(declaration)
    assert "event" not in inspect.signature(declaration).parameters


async def test_group_and_c2c_reply_refs_send_one_owned_keyboard(keyboard_api):
    api = keyboard_api
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=False, markdown=True, keyboard=True)
    assert api.token not in json.dumps(result)
    assert api.calls[0][:2] == ("POST", "/v2/groups/group-one/messages")
    body = api.calls[0][2]
    assert body["msg_type"] == 2 and body["msg_id"] == "msg-one" and "event_id" not in body
    assert "keyboard" in body and "qv2." not in json.dumps(body) and api.token not in json.dumps(body)
    assert ticket_count(api.owner) > 0
    row = api.owner.messages.db.execute("SELECT used, body FROM keyboard_tickets").fetchone()
    assert row["used"] == 0
    assert api.instance.extensions.tickets.check_contract(json.loads(row["body"])) == api.route
    robot = api.instance.identity.robot
    assert api.owner.messages.operation(robot, result["operation_id"])["state"] == "sent"

    c2c = api.chat("C2C_MESSAGE_CREATE", message_id="c2c-menu", target="user-one")
    second = await api.service.send_menu_keyboard(c2c, "c2c", "kb home 0")
    assert_public(second, fallback=False, markdown=True, keyboard=True)
    assert api.calls[1][1] == "/v2/users/user-one/messages"
    assert api.calls[1][2]["msg_id"] == "c2c-menu" and "keyboard" in api.calls[1][2]
    assert second["operation_id"] != result["operation_id"]

    key = api.instance.identity.settings_key
    current = api.owner.store.get(key)
    saved = api.owner.store.mutate(
        key, current["revision"], "fixture", operation="save",
        patch={"extensions": {"keyboard_enabled": True, "keyboard_execute": False, "ticket_ttl": 121}})
    api.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    with pytest.raises(api.error) as stale:
        api.instance.extensions.tickets.check_contract(json.loads(row["body"]))
    assert stale.value.code == "ticket_stale"


async def test_send_menu_keyboard_rejects_unsigned_interaction_and_tampered_refs(keyboard_api):
    api = keyboard_api
    service, ref = api.service, api.ref
    plain = {key: value for key, value in ref.items() if key != "source"}
    with pytest.raises(api.error) as missing:
        await service.send_menu_keyboard(plain, "group", "kb")
    assert missing.value.code == "reply_source_required"
    with pytest.raises(api.error) as replaced:
        await service.send_menu_keyboard(plain, "group", "kb", {"unified_msg_origin": api.origin})
    assert replaced.value.code == "reply_source_required"

    interaction = api.event_source(
        api.route, api.instance.identity.generation, "dispatch", "click", api.source.sent_at, api.source.received_at)
    signed = api.runtime.reference(
        api.instance.identity, api.route, interaction, api.actor,
        binding=api.runtime.binding({"owner_token": api.token}))
    with pytest.raises(api.error) as event_source:
        await service.send_menu_keyboard(signed, api.route.scene, "kb")
    assert event_source.value.code == "reply_source_required"

    signature, payload, claims = split_source(ref)
    for key, value in (("actor", "other-user"), ("message_id", "other-message"), ("route", ["c2c", "other", None])):
        forged = json.dumps({**claims, key: value}, separators=(",", ":"))
        with pytest.raises(api.error) as tampered:
            await service.send_menu_keyboard({**ref, "source": signature + "." + forged}, "group", "kb")
        assert tampered.value.code == "stale_source"
    with pytest.raises(api.error) as scene:
        await service.send_menu_keyboard(ref, "c2c", "kb")
    assert scene.value.code == "stale_source"
    wrong_origin = api.origin.replace("group-one", "other-group")
    with pytest.raises(api.error) as origin:
        await service.send_menu_keyboard(ref, "group", "kb", {"unified_msg_origin": wrong_origin})
    assert origin.value.code == "identity_mismatch"
    with pytest.raises(api.error) as old:
        await service.send_menu_keyboard({**ref, "generation": "old-generation"}, "group", "kb")
    assert old.value.code == "stale_generation"
    with pytest.raises(api.error) as stranger:
        await service.send_menu_keyboard({**ref, "owner_token": "not-a-binding"}, "group", "kb")
    assert stranger.value.code == "stale_owner"
    unbound = {key: value for key, value in ref.items() if key != "owner_token"}
    with pytest.raises(api.error) as owner:
        await service.send_menu_keyboard(unbound, "group", "kb")
    assert owner.value.code == "stale_owner"

    for query in ("system", "md home", "kbhome", ""):
        with pytest.raises(api.error) as bad:
            await service.send_menu_keyboard(ref, "group", query)
        assert bad.value.code == "invalid_params"
    with pytest.raises(api.error) as empty:
        await service.send_menu_keyboard(ref, "group", None)
    assert empty.value.code == "invalid_params"
    with pytest.raises(api.error) as claimed:
        await service.send_menu_keyboard(ref, "group", "kb", {"admin": True})
    assert claimed.value.code == "invalid_params"
    with pytest.raises(api.error) as nope:
        await service.send_menu_keyboard(ref, "group", "kb nope")
    assert nope.value.code == "invalid_menu_query"
    assert api.calls == [] and ticket_count(api.owner) == 0


async def test_disabled_or_non_chat_scene_sends_markdown_without_tickets(keyboard_api):
    api = keyboard_api
    enable_keyboard(api.owner, api.instance, enabled=False)
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=False, markdown=True, keyboard=False)
    body = api.calls[0][2]
    assert "当前场景或开关未启用回调键盘" in body["markdown"]["content"]
    assert body["msg_id"] == "msg-one" and "keyboard" not in body and ticket_count(api.owner) == 0

    enable_keyboard(api.owner, api.instance, enabled=True)
    channel = api.chat("AT_MESSAGE_CREATE", message_id="channel-menu", target="channel-one")
    result = await api.service.send_menu_keyboard(channel, "channel", "kb")
    assert_public(result, fallback=False, markdown=True, keyboard=False)
    assert api.calls[1][1] == "/channels/channel-one/messages"
    assert "keyboard" not in api.calls[1][2] and "当前场景或开关未启用回调键盘" in api.calls[1][2]["markdown"]["content"]
    assert ticket_count(api.owner) == 0


@pytest.mark.parametrize("mode", [304036, 40034127, 305007, 40034029])
async def test_definite_markdown_or_keyboard_rejection_falls_back_once(keyboard_api, mode):
    api = keyboard_api
    api.modes.append(mode)
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=True, markdown=False, keyboard=False)
    assert len(api.calls) == 2
    assert "keyboard" in api.calls[0][2] and api.calls[0][2]["msg_id"] == "msg-one"
    plain = api.calls[1][2]
    assert plain["msg_id"] == "msg-one" and "keyboard" not in plain and plain.get("msg_type", 0) == 0
    assert plain["content"].startswith("键盘/Markdown被明确拒绝或不可用，改用纯文本帮助。")
    assert ticket_count(api.owner) == 0
    assert "qv2." not in json.dumps(result) and api.token not in json.dumps(plain)
    robot = api.instance.identity.robot
    assert api.owner.messages.operation(robot, result["operation_id"])["state"] == "sent"


async def test_ticket_capacity_falls_back_without_new_tickets(keyboard_api):
    api = keyboard_api
    expires = NOW + 10000
    key = robot_key(api.instance.identity.robot)
    rows = [(hashlib.sha256(f"seed-{index}".encode()).hexdigest(), key, expires, 0, "{}") for index in range(4096)]
    with api.owner.messages.transaction():
        api.owner.messages.db.executemany("INSERT INTO keyboard_tickets VALUES(?,?,?,?,?)", rows)
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=True, markdown=False, keyboard=False)
    assert len(api.calls) == 1 and "keyboard" not in api.calls[0][2]
    assert api.calls[0][2]["content"].startswith("键盘/Markdown被明确拒绝或不可用，改用纯文本帮助。")
    assert api.calls[0][2]["msg_id"] == "msg-one"
    assert ticket_count(api.owner) == 4096


async def test_keyboard_limit_revokes_new_tickets_and_sends_plain_text(keyboard_api, monkeypatch):
    api = keyboard_api
    help_mod = api.help
    real = help_mod.render_help

    def crowded(*args, **kwargs):
        page = real(*args, **kwargs)
        command = page["navigation"][0][1]
        page["navigation"] = [(f"n{index}", command) for index in range(12)]
        return page

    monkeypatch.setattr(help_mod, "render_help", crowded)
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=True, markdown=False, keyboard=False)
    assert len(api.calls) == 1 and "keyboard" not in api.calls[0][2]
    assert ticket_count(api.owner) == 0


async def test_keyboard_disabled_during_build_falls_back_without_tickets(keyboard_api, monkeypatch):
    api = keyboard_api

    def off():
        raise api.error("keyboard_disabled", "Keyboard cards require the explicit advanced switch.", status=403)

    monkeypatch.setattr(api.instance.extensions.tickets, "settings", off)
    result = await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert_public(result, fallback=True, markdown=False, keyboard=False)
    assert "键盘/Markdown被明确拒绝或不可用" in api.calls[0][2]["content"]
    assert "keyboard" not in api.calls[0][2] and ticket_count(api.owner) == 0


async def test_unknown_timeout_permission_and_content_do_not_fallback(keyboard_api):
    api = keyboard_api
    robot = api.instance.identity.robot
    api.modes.append("500")
    with pytest.raises(api.error) as unknown:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert unknown.value.phase == "result_unknown"
    assert len(api.calls) == 1 and "keyboard" in api.calls[0][2]
    held = ticket_count(api.owner)
    assert held > 0
    assert api.owner.messages.operation(robot, unknown.value.operation_id)["state"] == "unknown"

    api.modes.append((500, 304036))
    with pytest.raises(api.error) as denied_unknown:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert denied_unknown.value.phase == "result_unknown" and len(api.calls) == 2
    assert ticket_count(api.owner) > held

    saved = api.instance.http.timeout
    api.instance.http.timeout = 0.2
    api.modes.append("timeout")
    before = ticket_count(api.owner)
    with pytest.raises(api.error) as timed:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    api.instance.http.timeout = saved
    assert timed.value.phase == "result_unknown"
    assert ticket_count(api.owner) > before and len(api.calls) == 3

    before = ticket_count(api.owner)
    api.modes.append(304037)
    with pytest.raises(api.error) as permission:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert permission.value.phase == "rejected" and permission.value.business_code == 304037
    assert len(api.calls) == 4 and ticket_count(api.owner) == before

    before = ticket_count(api.owner)
    api.modes.append(304040)
    with pytest.raises(api.error) as content:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert content.value.phase == "rejected" and content.value.business_code == 304040
    assert len(api.calls) == 5 and ticket_count(api.owner) == before


async def test_partial_does_not_revoke_or_resend(keyboard_api, monkeypatch):
    api = keyboard_api
    original = api.client_cls.send

    async def send(self, route, message, **options):
        if options.get("keyboard") is not None:
            raise api.error("partial_failure", "partial", phase="partial", operation_id="kept-op")
        return await original(self, route, message, **options)

    monkeypatch.setattr(api.client_cls, "send", send)
    before = ticket_count(api.owner)
    with pytest.raises(api.error) as partial:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert partial.value.phase == "partial" and partial.value.operation_id == "kept-op"
    assert ticket_count(api.owner) > before and api.calls == []


async def test_fallback_failure_is_not_reported_as_sent(keyboard_api):
    api = keyboard_api
    api.modes.extend([304036, "500"])
    with pytest.raises(api.error) as exc:
        await api.service.send_menu_keyboard(api.ref, "group", "kb")
    assert exc.value.phase == "result_unknown"
    assert len(api.calls) == 2 and "keyboard" in api.calls[0][2] and "keyboard" not in api.calls[1][2]
    assert ticket_count(api.owner) == 0


async def test_navigation_click_works_without_provider_menu_handler_and_handles_fallback_or_unknown(keyboard_api, config):
    api = keyboard_api
    assert not any(
        h.handler_name == "menu" and h.handler_module_path == api.owner.__module__
        for h in star_handlers_registry
    )
    await api.service.send_menu_keyboard(api.ref, "group", "kb")
    buttons = [
        btn for row in api.calls[0][2]["keyboard"]["content"]["rows"] for btn in row["buttons"]
    ]
    system_btn = next(btn for btn in buttons if btn["render_data"]["label"] == "系统指令")

    async def click(token, *, interaction_id, event_id):
        payload = interaction(config, token=token, interaction_id=interaction_id, event_id=event_id)
        assert api.instance.extensions.accept(payload, NOW)
        await asyncio.wait_for(asyncio.gather(*tuple(api.instance.extensions.tasks)), 3)
        event = api.instance._event_queue.get_nowait()
        await api.instance.extensions.handle_owned_click(event)
        event.cleanup_temporary_local_files()

    await click(system_btn["action"]["data"], interaction_id="nav-1", event_id="nav-event-1")
    nav_reply = api.calls[-1][2]
    assert nav_reply["event_id"] == "nav-event-1" and "msg_id" not in nav_reply
    assert nav_reply["msg_type"] == 2 and "keyboard" in nav_reply
    assert "系统指令" in nav_reply["markdown"]["content"]
    assert api.instance.extensions.records()[0]["business"] == "navigation_sent"

    home_btn = next(
        btn for row in nav_reply["keyboard"]["content"]["rows"] for btn in row["buttons"]
        if btn["render_data"]["label"] == "首页"
    )
    api.modes.append(304036)
    await click(home_btn["action"]["data"], interaction_id="nav-2", event_id="nav-event-2")
    fallback_reply = api.calls[-1][2]
    assert fallback_reply["event_id"] == "nav-event-2" and "keyboard" not in fallback_reply
    assert fallback_reply["content"].startswith("键盘/Markdown被明确拒绝或不可用，改用纯文本帮助。")
    assert api.instance.extensions.records()[0]["business"] == "navigation_sent"

    await api.service.send_menu_keyboard(api.ref, "group", "kb")
    fresh_buttons = [
        btn for row in api.calls[-1][2]["keyboard"]["content"]["rows"] for btn in row["buttons"]
    ]
    fresh_system = next(btn for btn in fresh_buttons if btn["render_data"]["label"] == "系统指令")
    before_tickets = ticket_count(api.owner)
    before_calls = len(api.calls)
    api.modes.append("500")
    await click(fresh_system["action"]["data"], interaction_id="nav-3", event_id="nav-event-3")
    assert api.instance.extensions.records()[0]["business"] == "unknown"
    assert ticket_count(api.owner) >= before_tickets
    # Unknown navigation sends stay quiet instead of emitting a bogus rejection notice.
    assert [c[1] for c in api.calls[before_calls:]] == [
        "/interactions/nav-3",
        "/v2/groups/group-one/messages",
    ]
