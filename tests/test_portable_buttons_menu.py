"""Owned menu keyboards are portable callbacks whose clicks reach the host pipeline."""
import asyncio
import copy
from types import SimpleNamespace

import pytest
from astrbot.core.platform.button_interaction import (
    decode_button_callback,
    encode_button_callback,
)
from qq_v2_sdk import V2Error
from support.extension_fixtures import dispatch as dispatch
from support.interaction_fixtures import interaction
from support.host_harness import plugin_module as plugin_module
from support.delivery_fixtures import accept
from support.delivery_fixtures import receiver as receiver
from support.payloads import NOW

from v2.commands import panel_menu_identity
from v2.extensions.interactions import OWNED_CLICK_REJECTED
from v2.extensions.keyboard import OwnedKeyboard, make_keyboard

LEAF = {"id": "fixture.sid", "binding": "sid-v1", "command": "/sid", "usage": "/sid", "parameters": [],
        "group": False, "enabled": True, "permission": [], "menu_entry": False, "system": False, "parent": None,
        "name": "fixture sid", "plugin": "fixture", "description": ""}


@pytest.fixture
async def menu(dispatch):
    s = dispatch
    key = s.instance.identity.settings_key
    current = s.owner.store.get(key)
    saved = s.owner.store.mutate(key, current["revision"], "fixture", operation="save",
                                 patch={"extensions": {"keyboard_enabled": True, "keyboard_execute": True, "ticket_ttl": 120}})
    s.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    catalog = {"version": "catalog-v1", "scene": "group", "prefix": "/",
               "panel_menu": panel_menu_identity("group", "/"), "nodes": [LEAF]}
    s.service.tickets.catalog_provider = lambda route: catalog
    accept(s.owner, s.instance)
    assert s.instance.consumer.step()
    chat = s.instance._event_queue.get_nowait()
    page = {"text": "menu", "markdown": True, "layout": {"style": "heading", "columns": 2},
            "items": [{"id": LEAF["id"], "label": "sid 会话", "description": "", "command": LEAF["command"]}],
            "navigation": [("首页", "/v2menu md home 0")]}
    chat.cleanup_temporary_local_files()
    yield SimpleNamespace(service=s.service, instance=s.instance, owner=s.owner, calls=s.calls, modes=s.modes,
                          config=s.config, chat=chat, page=page, catalog=catalog)


async def settle(m):
    await asyncio.wait_for(asyncio.gather(*tuple(m.service.tasks)), 3)


def buttons(body):
    return [button for row in body["content"]["rows"] for button in row["buttons"]]


def labelled(body, label):
    return next(button for button in buttons(body) if button["render_data"]["label"] == label)


def rebuilt(keyboard, body):
    return OwnedKeyboard(keyboard.service, keyboard.route, keyboard.actor, keyboard.revision,
                         keyboard.generation, body, keyboard.tokens)


async def press(m, token, *, actor="user-one", interaction_id="menu-click", event_id="menu-outer"):
    """Run one click through the real portable lane, then through the owned handler."""
    payload = interaction(m.config, token=token, actor=actor, interaction_id=interaction_id, event_id=event_id)
    assert m.service.accept(payload, NOW)
    await settle(m)
    event = m.instance._event_queue.get_nowait()
    await m.service.handle_owned_click(event)
    return event


def test_menu_keyboard_mixes_portable_callbacks_with_native_prefill(menu):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    body = keyboard.validate(m.chat.route)
    assert [len(row["buttons"]) for row in body["content"]["rows"]] == [2, 1]
    prefill = labelled(body, "预填指令")
    assert prefill["action"] == {"type": 2, "permission": {"type": 0, "specify_user_ids": ["user-one"]},
                                 "data": "/sid", "enter": False, "unsupport_tips": "请使用文本帮助"}
    assert prefill["render_data"]["style"] == 1
    assert len(keyboard.tokens) == 2
    for button in (labelled(body, "请求执行"), labelled(body, "首页")):
        assert button["action"]["type"] == 1 and button["action"]["permission"] == {"type": 2}
        assert button["render_data"]["style"] == 1  # The portable SUCCESS style keeps the previous heading style.
        action_id, token = decode_button_callback(button["action"]["data"])
        assert action_id == button["id"] and token in keyboard.tokens


def test_menu_keyboard_truncates_labels_and_keeps_the_button_budget(menu):
    m = menu
    page = {**m.page, "items": [], "navigation": [("长" * 30, "/v2menu md home 0")]}
    body = make_keyboard(m.service.tickets, m.chat, m.catalog, page).validate(m.chat.route)
    assert labelled(body, "长" * 10)["action"]["type"] == 1
    crowded = {**m.page, "items": [], "navigation": [(f"n{index}", "/v2menu md home 0") for index in range(11)]}
    with pytest.raises(V2Error) as limit:
        make_keyboard(m.service.tickets, m.chat, m.catalog, crowded)
    assert limit.value.code == "keyboard_limit"
    empty = {**m.page, "items": [], "navigation": []}
    with pytest.raises(V2Error) as nothing:
        make_keyboard(m.service.tickets, m.chat, m.catalog, empty)
    assert nothing.value.code == "keyboard_limit"


def test_owned_keyboard_rejects_foreign_permissions_and_stale_tickets(menu):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    body = keyboard.validate(m.chat.route)
    tampered = copy.deepcopy(body)
    labelled(tampered, "请求执行")["action"]["permission"] = {"type": 0, "specify_user_ids": ["user-one"]}
    with pytest.raises(V2Error) as portable:
        rebuilt(keyboard, tampered).validate(m.chat.route)
    assert portable.value.code == "keyboard_scope_mismatch"
    tampered = copy.deepcopy(body)
    labelled(tampered, "预填指令")["action"]["permission"] = {"type": 0, "specify_user_ids": ["other"]}
    with pytest.raises(V2Error) as prefill:
        rebuilt(keyboard, tampered).validate(m.chat.route)
    assert prefill.value.code == "keyboard_scope_mismatch"
    tampered = copy.deepcopy(body)
    labelled(tampered, "首页")["action"]["data"] = keyboard.tokens[0]
    with pytest.raises(V2Error) as raw:
        rebuilt(keyboard, tampered).validate(m.chat.route)
    assert raw.value.code == "invalid_keyboard"
    with pytest.raises(V2Error) as route:
        keyboard.validate(m.instance.client.route_for("group", "other-group"))
    assert route.value.code == "keyboard_scope_mismatch"
    with m.owner.messages.transaction():
        m.owner.messages.db.execute("UPDATE keyboard_tickets SET expires=1")
    with pytest.raises(V2Error) as expired:
        keyboard.validate(m.chat.route)
    assert expired.value.code == "ticket_unavailable"


async def test_owned_click_navigates_directly_with_event_reply_source(menu):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    nav_data = labelled(keyboard.validate(m.chat.route), "首页")["action"]["data"]
    event = await press(m, nav_data)
    assert m.calls[0][:2] == ("PUT", "/interactions/menu-click") and m.calls[0][2] == {"code": 0}
    assert m.instance._event_queue.empty()
    sent = [call for call in m.calls if call[1].endswith("/messages")]
    assert len(sent) == 1 and sent[0][2]["event_id"] == "menu-outer" and "msg_id" not in sent[0][2]
    assert sent[0][2]["msg_type"] == 2 and "keyboard" in sent[0][2]
    assert "机器人菜单" in sent[0][2]["markdown"]["content"]
    assert "%E9%A6%96%E9%A1%B5" in sent[0][2]["markdown"]["content"]
    assert any(
        btn["render_data"]["label"] == "首页"
        for row in sent[0][2]["keyboard"]["content"]["rows"]
        for btn in row["buttons"]
    )
    assert m.service.records()[0]["business"] == "navigation_sent"
    second = await press(m, nav_data, interaction_id="nav-replay", event_id="nav-replay-outer")
    assert m.calls[-1][2]["content"] == OWNED_CLICK_REJECTED
    assert m.service.records()[0]["business"] == "rejected"
    assert second.ledger_owned
    event.cleanup_temporary_local_files()
    second.cleanup_temporary_local_files()
    assert not m.owner.delivery_slots.events


@pytest.mark.parametrize("failure", ["actor", "expired", "catalog", "disabled", "revision"])
async def test_navigate_click_failures_answer_once_without_leaking_tickets(menu, failure):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    nav = labelled(keyboard.validate(m.chat.route), "首页")["action"]["data"]
    key = m.instance.identity.settings_key
    actor = "other" if failure == "actor" else "user-one"
    if failure == "expired":
        with m.owner.messages.transaction():
            m.owner.messages.db.execute("UPDATE keyboard_tickets SET expires=1")
    elif failure == "catalog":
        m.catalog["version"] = "catalog-v2"
    elif failure in {"disabled", "revision"}:
        patch = {"extensions": {"keyboard_enabled": False}} if failure == "disabled" else {"title": "新版菜单"}
        current = m.owner.store.get(key)
        saved = m.owner.store.mutate(key, current["revision"], "fixture", operation="save", patch=patch)
        m.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    event = await press(m, nav, actor=actor, interaction_id="nav-rejected", event_id="nav-rejected-outer")
    notices = [call for call in m.calls if call[1].endswith("/messages")]
    assert event.ledger_owned and m.instance._event_queue.empty()
    assert len(notices) == 1 and notices[0][2]["content"] == OWNED_CLICK_REJECTED
    assert nav not in str(notices) and "qv2." not in str(notices)
    assert m.service.records()[0]["business"] == "rejected" and m.service.records()[0]["error"]["code"]
    event.cleanup_temporary_local_files()


async def test_owned_click_execute_sends_the_confirmation_card_and_consumes_the_ticket(menu):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    execute = labelled(keyboard.validate(m.chat.route), "请求执行")["action"]["data"]
    await press(m, execute, interaction_id="confirm-click", event_id="confirm-outer")
    sent = [call for call in m.calls if call[1].endswith("/messages")]
    assert len(sent) == 1 and sent[0][2]["msg_type"] == 2 and "keyboard" in sent[0][2]
    assert m.service.records()[0]["business"] == "confirmation_sent"
    assert m.instance._event_queue.empty()
    confirm = sent[0][2]["keyboard"]["content"]["rows"][0]["buttons"][0]
    back = sent[0][2]["keyboard"]["content"]["rows"][0]["buttons"][1]
    assert confirm["render_data"]["label"] == "确认执行" and confirm["action"]["permission"] == {"type": 2}
    assert back["render_data"]["label"] == "返回首页" and back["action"]["permission"] == {"type": 2}
    action_id, ticket = decode_button_callback(confirm["action"]["data"])
    assert action_id == confirm["id"]
    back_event = await press(m, back["action"]["data"], interaction_id="back-click", event_id="back-outer")
    assert m.service.records()[0]["business"] == "navigation_sent"
    assert m.calls[-1][2]["event_id"] == "back-outer" and m.instance._event_queue.empty()
    back_event.cleanup_temporary_local_files()
    second = await press(m, execute, interaction_id="replay-click", event_id="replay-outer")
    cards = [call for call in m.calls if call[1].endswith("/messages") and call[2].get("msg_type") == 2]
    assert len(cards) == 2
    assert m.calls[-1][2]["content"] == OWNED_CLICK_REJECTED
    assert m.instance._event_queue.empty()
    assert m.service.records()[0]["business"] == "rejected"
    assert second.ledger_owned
    before = len(m.calls)
    executed = await press(m, confirm["action"]["data"], interaction_id="execute-click", event_id="execute-outer")
    projected = m.instance._event_queue.get_nowait()
    assert projected.message_str == "/sid"
    projected.set_extra("activated_handlers", [SimpleNamespace(handler_full_name=LEAF["id"])])
    assert projected.command_admitted
    projected.delivery_finished()
    assert m.service.records()[0]["business"] == "finished_unconfirmed"
    # The consumed ticket travelled in its own confirmation card; the click that redeems it sends only the ACK.
    assert not [call for call in m.calls[before:] if call[1].endswith("/messages")]
    assert ticket not in str(m.calls[before:])
    executed.cleanup_temporary_local_files()
    projected.cleanup_temporary_local_files()


@pytest.mark.parametrize("failure", ["actor", "expired", "catalog", "binding", "disabled", "execute_off"])
async def test_owned_click_failures_answer_once_without_leaking_tickets(menu, failure):
    m = menu
    keyboard = make_keyboard(m.service.tickets, m.chat, m.catalog, m.page)
    execute = labelled(keyboard.validate(m.chat.route), "请求执行")["action"]["data"]
    key = m.instance.identity.settings_key
    actor = "other" if failure == "actor" else "user-one"
    if failure == "expired":
        # The host button token stays valid in this case; only the owned ticket has expired.
        with m.owner.messages.transaction():
            m.owner.messages.db.execute("UPDATE keyboard_tickets SET expires=1")
    elif failure == "catalog":
        m.catalog["version"] = "catalog-v2"
    elif failure == "binding":
        LEAF["binding"] = "sid-v2"
    elif failure in {"disabled", "execute_off"}:
        options = {"keyboard_enabled": failure != "disabled", "keyboard_execute": failure != "execute_off"}
        current = m.owner.store.get(key)
        saved = m.owner.store.mutate(key, current["revision"], "fixture", operation="save", patch={"extensions": options})
        m.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    try:
        event = await press(m, execute, actor=actor, interaction_id="rejected-click", event_id="rejected-outer")
    finally:
        if failure == "binding":
            LEAF["binding"] = "sid-v1"
    notices = [call for call in m.calls if call[1].endswith("/messages")]
    assert event.ledger_owned and m.instance._event_queue.empty()
    assert len(notices) == 1 and notices[0][2]["content"] == OWNED_CLICK_REJECTED
    assert execute not in str(notices) and "qv2." not in str(notices)
    assert m.service.records()[0]["business"] == "rejected" and m.service.records()[0]["error"]["code"]
    event.cleanup_temporary_local_files()


async def test_owned_handler_ignores_foreign_portable_buttons(menu):
    from v2.extensions.keyboard import handle_owned_button

    m = menu
    await handle_owned_button(m.chat)  # A chat event is not a portable click.
    assert not [call for call in m.calls if call[1].endswith("/messages")]
    payload = interaction(m.config, token=encode_button_callback("another-plugin", {"item": 1}),
                          interaction_id="foreign-click", event_id="foreign-outer")
    assert m.service.accept(payload, NOW)
    await settle(m)
    event = m.instance._event_queue.get_nowait()
    await m.service.handle_owned_click(event)
    assert event.ledger_owned is False and m.instance._event_queue.empty()
    assert not [call for call in m.calls if call[1].endswith("/messages")]
    assert m.service.records()[0]["business"] == "queued"
    event.set_extra("activated_handlers", [object()])
    event.cleanup_temporary_local_files()
    assert m.service.records()[0]["business"] == "finished_unconfirmed"


def test_owned_ticket_store_uses_the_shared_catalog_provider(menu):
    assert menu.service.tickets.catalog(menu.chat.route)["version"] == "catalog-v1"
