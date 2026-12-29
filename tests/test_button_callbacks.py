"""Consumer service registrations, isolated ACKs and single-use callback execution."""
import asyncio
import copy
import functools
import importlib
import json
import secrets
from types import SimpleNamespace
from dataclasses import replace
from datetime import UTC, datetime
from typing import Protocol

import pytest
from aiohttp import web
from astrbot.api.event import filter
from astrbot.api.star import service_contract
from astrbot.core.message.components import Json
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
from astrbot.core.star.base import Star
from astrbot.core.star.star import star_map, star_registry
from astrbot.core.star.filter.button_action import ButtonActionFilter
from astrbot.core.star.star_handler import star_handlers_registry
from astrbot.core.utils.plugin_scope import plugin_scope
from qq_v2_sdk import V2Error
from support.extension_fixtures import dispatch as dispatch
from support.interaction_fixtures import interaction
from support.host_harness import plugin_module as plugin_module
from support.media_fixtures import PNG
from support.media_fixtures import media as media
from support.delivery_fixtures import accept
from support.delivery_fixtures import receiver as receiver
from support.payloads import NOW
from v2.commands import binding_fingerprint
from transport_assembly import MappedSession, upstream


@service_contract("test-buttons")
class ButtonConsumer(Protocol):
    """Expose the test consumer's private button endpoint to the provider."""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """Accept the token for this plugin's pending challenge."""
        ...

    async def on_button(self, notice: dict) -> None:
        """Handle one admitted click from the bound provider."""
        ...


@pytest.fixture
async def callback_case(dispatch):
    s = dispatch
    registry = s.owner.context.service
    provider_id = s.owner.fixture_metadata.plugin_id
    events = await registry.require(provider_id, "qq-events", timeout=0)
    native = await registry.require(provider_id, "qq-native", timeout=0)
    seen, notices = [], []

    class ConfirmedData(filter.CustomFilter):
        def filter(self, event, cfg):
            return (event.get_extra("qq_source_kind") == "interaction_callback"
                    and event.get_extra("qq_button_data") == "approved")

    class ThirdParty(Star):
        challenge = secrets.token_urlsafe(24)
        failure = None

        async def accept_binding(self, challenge, token):
            if challenge != self.challenge or not challenge:
                return False
            self.challenge = None
            self.token = token
            return True

        async def on_button(self, notice):
            assert self.token and notice["ref"]["owner_token"] == self.token
            assert json.loads(json.dumps(notice)) == notice
            notices.append(notice)
            seen.append(notice["data"])
            if self.failure is not None:
                raise self.failure
            click = notice["interaction"]
            await native.send(notice["ref"], click["scene"], click["target"], "callback accepted")

        @filter.custom_filter(ConfirmedData)
        async def button_policy(self, event):
            raise AssertionError("Only this handler's filters should be evaluated")

        async def button(self, event, **options):
            return await events.callback_button({**event.get_extra("qq_v2_ref"), "owner_token": self.token}, **options)

    plugin = star_map[ThirdParty.__module__]
    plugin.name, plugin.author = "third-party-buttons", "fixture"
    star = ThirdParty(s.owner.context)
    star.notices = notices
    plugin.star_cls = star
    plugin.activated = plugin.initialized = True
    policy = star_handlers_registry.get_handler_by_full_name(f"{ThirdParty.__module__}_button_policy")
    policy.handler = functools.partial(policy.handler, star)
    plugin.star_handler_full_names.append(policy.handler_full_name)
    with plugin_scope(plugin.plugin_id), registry._lifecycle(plugin):
        registry.provide((ButtonConsumer, star))
    assert await events.bind(plugin.plugin_id, "test-buttons", star.challenge)

    key = s.instance.identity.settings_key
    current = s.owner.store.get(key)
    saved = s.owner.store.mutate(key, current["revision"], "fixture", operation="save", patch={"extensions": {"keyboard_enabled": True}})
    s.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    accept(s.owner, s.instance)
    assert s.instance.consumer.step()
    event = s.instance._event_queue.get_nowait()
    try:
        yield s, event, star, seen
    finally:
        event.cleanup_temporary_local_files()
        registry._remove(plugin)
        star_handlers_registry.remove(policy)
        star_map.pop(ThirdParty.__module__, None)
        star_registry[:] = [item for item in star_registry if item is not plugin]


def card(button, *others):
    return {"msg_type": 2, "markdown": {"content": "Choose"},
            "keyboard": {"content": {"rows": [{"buttons": [button, *others]}]}}}


async def settle(s):
    await asyncio.wait_for(asyncio.gather(*tuple(s.service.tasks)), 3)


async def test_callback_ack_precedes_handler_and_response_uses_outer_event(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="确认", data={"item_id": "42"})
    assert button["render_data"]["visited_label"] == "确认"
    assert button["action"]["permission"] == {"type": 0, "specify_user_ids": ["user-one"]}
    await event.send(MessageChain([Json(card(button))]))
    token = button["action"]["data"]
    assert token.startswith("qv2cb.") and star.token not in token
    frame = interaction(s.config, token=token)
    assert s.service.accept(frame, NOW)
    await settle(s)
    assert seen == [{"item_id": "42"}]
    assert star.notices[0]["interaction"]["interaction_id"] == "inner-interaction"
    assert s.service.records()[0]["ack"] == "succeeded"
    assert s.service.records()[0]["business"] == "finished_unconfirmed"
    assert [(m, path) for m, path, _ in s.calls] == [
        ("POST", "/v2/groups/group-one/messages"), ("PUT", "/interactions/inner-interaction"),
        ("POST", "/v2/groups/group-one/messages")]
    assert s.calls[-1][2]["event_id"] == "outer-event" and "msg_id" not in s.calls[-1][2]
    assert [(method, url) for method, url, _ in s.instance.http.session.calls if "/messages" in url] == [
        ("POST", "https://api.bot.qq.com/v2/groups/group-one/messages"),
        ("POST", "https://api.bot.qq.com/v2/groups/group-one/messages")]
    assert [(method, url) for method, url, _ in s.instance.ack_http.session.calls] == [
        ("PUT", "https://api.bot.qq.com/interactions/inner-interaction")]
    assert s.service.accept(frame, NOW)
    await settle(s)
    assert len(seen) == 1 and len(s.calls) == 3


async def test_callback_group_is_exclusive_only_within_one_card(callback_case):
    s, event, star, seen = callback_case
    buttons = [await star.button(event, label=label, data=label) for label in "ABCDE"]
    for index in (0, 1, 4):
        buttons[index]["group_id"] = "choice"
    buttons[2]["group_id"] = "other"
    first = card(buttons[0])
    first["keyboard"]["content"]["rows"].append({"buttons": buttons[1:4]})
    await event.send(MessageChain([Json(first)]))
    await event.send(MessageChain([Json(card(buttons[4]))]))

    for index, button in enumerate(buttons):
        frame = interaction(s.config, token=button["action"]["data"],
                            interaction_id=f"click-{index}", event_id=f"event-{index}")
        assert s.service.accept(frame, NOW)
        await settle(s)
        if index == 0:
            s.service.callbacks = type(s.service.callbacks)(s.instance)
        if index == 1:
            assert s.service.records()[0]["business"] == "rejected"
    assert seen == ["A", "C", "D", "E"]


async def test_grouped_clicks_recheck_tickets_after_concurrent_admission(callback_case, monkeypatch):
    s, event, star, seen = callback_case
    buttons = [await star.button(event, label=label, data=label) for label in "AB"]
    for button in buttons:
        button["group_id"] = "choice"
    await event.send(MessageChain([Json(card(*buttons))]))

    # Both clicks have read a valid ticket before either can consume the group.
    barrier = asyncio.Barrier(2)
    process = WhitelistCheckStage.process

    async def admit_together(stage, projected):
        await process(stage, projected)
        await barrier.wait()

    monkeypatch.setattr(WhitelistCheckStage, "process", admit_together)
    for index, button in enumerate(buttons):
        assert s.service.accept(interaction(s.config, token=button["action"]["data"],
                                            interaction_id=f"race-{index}", event_id=f"outer-{index}"), NOW)
    await settle(s)
    assert len(seen) == 1
    assert sorted(row["business"] for row in s.service.records()) == ["finished_unconfirmed", "rejected"]


async def test_callback_rejects_actor_tampering_and_unpublished_ticket(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="确认", data="secret")
    frame = interaction(s.config, token=button["action"]["data"])
    s.service.accept(frame, NOW)
    await settle(s)
    assert s.service.records()[0]["business"] == "rejected" and not seen
    _, row, issued = s.service.callbacks._lookup(button["action"]["data"])
    assert "owner_token" not in issued and star.token not in json.dumps(dict(row))
    assert star.token not in json.dumps(s.service.records()) and star.token not in json.dumps(button)
    assert issued["plugin_id"] == "fixture/third-party-buttons" and issued["service_id"] == "test-buttons"
    runtime = s.owner.plugin_services.runtime
    assert issued["ticket_id"] == runtime.binding({"owner_token": star.token}).ticket_id
    with pytest.raises(RuntimeError) as not_a_credential:
        runtime.binding({"owner_token": issued["ticket_id"]})
    assert not_a_credential.value.code == "stale_owner"
    await event.send(MessageChain([Json(card(button))]))
    other = interaction(s.config, token=button["action"]["data"], actor="other", interaction_id="second", event_id="outer-second")
    s.service.accept(other, NOW)
    await settle(s)
    assert s.service.records()[0]["business"] == "rejected" and not seen
    legitimate = interaction(s.config, token=button["action"]["data"], interaction_id="third", event_id="outer-third")
    s.service.accept(legitimate, NOW)
    await settle(s)
    assert seen == ["secret"]


async def test_callback_rejects_credential_in_consumer_data_without_persisting_it(callback_case):
    s, event, star, _ = callback_case
    with pytest.raises(RuntimeError) as denied:
        await star.button(event, label="确认", data={"ref": {"owner_token": star.token}})
    assert denied.value.code == "invalid_callback" and star.token not in json.dumps(denied.value.as_dict())
    assert not s.owner.messages.db.execute("SELECT 1 FROM callback_tickets").fetchone()


async def test_consumer_failure_does_not_leak_its_token_to_the_click_ledger(callback_case, plugin_module):
    s, event, star, seen = callback_case
    v2_error = V2Error
    star.failure = v2_error("consumer_error", star.token, details={"ref": star.token})
    button = await star.button(event, label="确认", data="once")
    await event.send(MessageChain([Json(card(button))]))
    s.service.accept(interaction(s.config, token=button["action"]["data"]), NOW)
    await settle(s)
    record = s.service.records()[0]
    assert seen == ["once"] and record["business"] == "unknown" and record["ack"] == "succeeded"
    assert record["error"]["code"] == "callback_failed" and star.token not in json.dumps(record)


async def test_callback_disabled_plugin_and_wire_permission_mismatch(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="确认", audience="all")
    altered = copy.deepcopy(button)
    altered["action"]["permission"] = {"type": 0, "specify_user_ids": ["user-one"]}
    with pytest.raises(RuntimeError) as mismatch:
        await event.send(MessageChain([Json(card(altered))]))
    assert mismatch.value.code == "ticket_scope_mismatch"
    assert s.owner.messages.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
    assert s.owner.messages.db.execute("SELECT used,published FROM callback_tickets").fetchone()[:] == (0, 0)
    await event.send(MessageChain([Json(card(button))]))
    plugin = star_map[star.__class__.__module__]
    plugin.activated = False
    frame = interaction(s.config, token=button["action"]["data"])
    s.service.accept(frame, NOW)
    await settle(s)
    assert not seen and s.service.records()[0]["business"] == "rejected"

async def test_all_audience_is_explicit_and_uses_the_actual_click_actor(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="共同执行", data={"scope": "all"}, audience="all")
    await event.send(MessageChain([Json(card(button))]))
    frame = interaction(s.config, token=button["action"]["data"], actor="another-user")
    s.service.accept(frame, NOW)
    await settle(s)
    assert seen == [{"scope": "all"}]
    click_ref = star.notices[0]["ref"]
    client = s.owner.plugin_services.runtime.client(click_ref)
    assert client.qq._actor == "another-user" and client._route.user == "another-user"
    assert client._source.event_id == "outer-event"
    with pytest.raises(RuntimeError) as stripped:
        s.owner.plugin_services.runtime.client({k: v for k, v in click_ref.items() if k != "owner_token"})
    assert stripped.value.code == "stale_source"
    assert s.service.records()[0]["business"] == "finished_unconfirmed"
    assert s.calls[-1][2]["event_id"] == "outer-event" and "msg_id" not in s.calls[-1][2]
    assert s.owner.messages.db.execute("SELECT count(*) FROM identities").fetchone()[0] == 1

async def test_callback_token_is_namespaced_by_robot(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    cfg = {**s.config, "id": "other-platform", "appid": "other-robot"}
    s.owner.context.get_config()["platform"].append(cfg)
    other = s.owner.adapter_class(cfg, {}, asyncio.Queue())
    with pytest.raises(RuntimeError) as error:
        other.extensions.callbacks.validate(other.client.route_for("group", "group-one"), button["action"]["data"])
    assert error.value.code == "ticket_unavailable" and not seen




async def test_service_callback_and_stale_hot_reload(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行", data={"id": 1})
    await event.send(MessageChain([Json(card(button))]))
    frame = interaction(s.config, token=button["action"]["data"])
    s.service.accept(frame, NOW)
    await settle(s)
    assert seen == [{"id": 1}] and s.calls[-1][2]["event_id"] == "outer-event"
    another = await star.button(event, label="确认")
    await event.send(MessageChain([Json(card(another))]))
    plugin = star_map[star.__class__.__module__]
    registry = s.owner.context.service
    registry._remove(plugin)
    replacement = star.__class__(s.owner.context)
    plugin.star_cls = replacement
    with plugin_scope(plugin.plugin_id), registry._lifecycle(plugin):
        registry.provide((ButtonConsumer, replacement))
    assert await s.owner.plugin_services.events.bind(plugin.plugin_id, "test-buttons", replacement.challenge)
    fresh = interaction(s.config, token=another["action"]["data"], interaction_id="reloaded", event_id="outer-reloaded")
    s.service.accept(fresh, NOW)
    await settle(s)
    assert s.service.records()[0]["business"] == "rejected" and len(seen) == 1

async def test_published_ticket_cannot_be_reused_in_parallel_message(callback_case):
    s, event, star, _ = callback_case
    button = await star.button(event, label="执行")
    item = MessageChain([Json(card(button))])
    s.modes[:] = ["wait"]
    task = asyncio.create_task(event.send(item))
    try:
        await asyncio.wait_for(s.entered.wait(), 2)
        with pytest.raises(RuntimeError) as error:
            await event.bot.send(event.route, item, operation_id="different-message")
        assert error.value.code == "ticket_already_published"
    finally:
        s.release.set()
        await task
    assert [path for _, path, _ in s.calls] == ["/v2/groups/group-one/messages"]

@pytest.mark.parametrize("auth_retry", [False, True])
async def test_callback_publication_failure_is_not_sent_and_releases_reply_charge(callback_case, monkeypatch, auth_retry):
    s, event, star, seen = callback_case
    store = s.owner.messages
    button = await star.button(event, label="执行")
    item = MessageChain([Json(card(button))])

    def fail_publication():
        store.db.execute("CREATE TEMP TRIGGER fail_callback_publication BEFORE UPDATE OF published ON callback_tickets "
                         "BEGIN SELECT RAISE(ABORT, 'publication fixture failure'); END")

    if auth_retry:
        original_exchange = s.instance.http._exchange

        async def exchange(*args, **kwargs):
            response = await original_exchange(*args, **kwargs)
            if response[0] == 401:
                fail_publication()
            return response

        monkeypatch.setattr(s.instance.http, "_exchange", exchange)
        s.modes[:] = ["auth_rejected"]
    else:
        fail_publication()

    with pytest.raises(RuntimeError) as error:
        await event.bot.send(event.route, item, operation_id="publication-failure")
    assert len(s.calls) == int(auth_retry)
    assert error.value.phase == "not_sent"
    operation = event.bot.qq.send_status("publication-failure")
    assert operation["state"] == "not_sent"
    assert operation["error"]["details"]["delivery"]["attempts"][-1]["wire_attempts"] == int(auth_retry)
    assert store.db.execute("SELECT used FROM sources").fetchone()[0] == 0
    assert store.db.execute("SELECT count(*) FROM callback_tickets").fetchone()[0] == 0
    assert not seen

    store.db.execute("DROP TRIGGER fail_callback_publication")
    fresh = await star.button(event, label="执行")
    result = await event.bot.send(event.route, MessageChain([Json(card(fresh))]), operation_id="publication-recovered")
    assert result["state"] == "sent" and len(s.calls) == int(auth_retry) + 1


async def test_same_operation_reuses_sent_callback_card_receipt_without_second_wire(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    item = MessageChain([Json(card(button))])
    first = await event.bot.send(event.route, item, operation_id="same-card")
    second = await event.bot.send(event.route, item, operation_id="same-card")
    assert first == second and first["message_id"] == "actual-event-reply"
    assert [path for _, path, _ in s.calls] == ["/v2/groups/group-one/messages"]
    with pytest.raises(RuntimeError) as error:
        await event.bot.send(event.route, item, operation_id="other-card")
    assert error.value.code == "ticket_already_published" and len(s.calls) == 1




@pytest.mark.parametrize("lifecycle", ["clicked", "expired", "pruned"])
async def test_sent_card_receipt_survives_callback_ticket_lifecycle(callback_case, lifecycle):
    s, event, star, seen = callback_case
    clock = [NOW]
    s.owner.messages.clock = lambda: clock[0]
    button = await star.button(event, label="执行", data="once")
    chain = MessageChain([Json(card(button))])
    first = await event.bot.send(event.route, chain, operation_id="retained-card")
    assert first["state"] == "sent"
    token = button["action"]["data"]
    if lifecycle == "clicked":
        assert s.service.accept(interaction(s.config, token=token), NOW)
        await settle(s)
        assert seen == ["once"]
    else:
        clock[0] += 121
        if lifecycle == "pruned":
            await star.button(event, label="other")
            with pytest.raises(RuntimeError) as missing:
                s.service.callbacks._lookup(token)
            assert missing.value.code == "ticket_unavailable"
    before = list(s.calls)
    assert await event.bot.send(event.route, chain, operation_id="retained-card") == first
    assert s.calls == before and seen == (["once"] if lifecycle == "clicked" else [])
    with pytest.raises(RuntimeError) as fresh:
        await event.bot.send(event.route, chain, operation_id="fresh-card")
    assert fresh.value.code == "ticket_unavailable" and s.calls == before
    assert s.owner.messages.db.execute("SELECT 1 FROM operations WHERE op_id='fresh-card'").fetchone() is None


async def test_consumed_card_receipt_rejects_changed_content_target_source_and_other_robot(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行", data="once")
    chain = MessageChain([Json(card(button))])
    result = await event.bot.send(event.route, chain, operation_id="bound-card")
    assert s.service.accept(interaction(s.config, token=button["action"]["data"]), NOW)
    await settle(s)
    assert seen == ["once"]
    before = list(s.calls)
    for change in ("markdown", "button"):
        payload = copy.deepcopy(card(button))
        if change == "markdown":
            payload["markdown"]["content"] = "Another message"
        else:
            payload["keyboard"]["content"]["rows"][0]["buttons"][0]["render_data"]["label"] = "别的按钮"
        with pytest.raises(RuntimeError) as conflict:
            await event.bot.send(event.route, MessageChain([Json(payload)]), operation_id="bound-card")
        assert conflict.value.code == "operation_conflict"
    other_route = event.bot.route_for("group", "another-group")
    malformed = copy.deepcopy(card(button))
    malformed["msg_id"] = "forged"
    with pytest.raises(RuntimeError) as invalid:
        await event.bot.send(event.route, MessageChain([Json(malformed)]), operation_id="bound-card")
    assert invalid.value.code == "invalid_message"
    with pytest.raises(RuntimeError) as wrong_target:
        await event.bot.send(other_route, chain, operation_id="bound-card")
    assert wrong_target.value.code == "operation_conflict"
    other_source = replace(event.bot._source, message_id="different-source")
    with pytest.raises(RuntimeError) as wrong_source:
        await s.instance.sender.send(event.route, chain, source=other_source, operation_id="bound-card")
    assert wrong_source.value.code == "operation_conflict"
    assert s.calls == before and event.bot.qq.send_status("bound-card")["result"] == result

    config = {**s.config, "id": "receipt-other-platform", "appid": "receipt-other-robot"}
    s.owner.context.get_config()["platform"].append(config)
    other = s.owner.adapter_class(config, {}, asyncio.Queue())
    other_route = other.client.route_for("group", "group-one")
    with pytest.raises(RuntimeError) as cross_robot:
        await other.client.send(other_route, chain, operation_id="bound-card")
    assert cross_robot.value.code == "ticket_unavailable"
    assert other.http.session is None and s.calls == before
    assert s.owner.messages.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 2

async def test_unknown_or_evicted_card_operation_cannot_replay_after_ticket_lifecycle(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    chain = MessageChain([Json(card(button))])
    s.modes[:] = ["wait"]
    sending = asyncio.create_task(event.bot.send(event.route, chain, operation_id="unknown-receipt"))
    try:
        await asyncio.wait_for(s.entered.wait(), 2)
        sending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await sending
    finally:
        s.release.set()
    assert event.bot.qq.send_status("unknown-receipt")["state"] == "unknown"
    before = list(s.calls)
    with pytest.raises(RuntimeError) as unknown:
        await event.bot.send(event.route, chain, operation_id="unknown-receipt")
    assert unknown.value.code == "send_result_unknown" and s.calls == before and not seen

    new_button = await star.button(event, label="执行")
    new_chain = MessageChain([Json(card(new_button))])
    await event.bot.send(event.route, new_chain, operation_id="evicted-receipt")
    assert s.service.accept(interaction(s.config, token=new_button["action"]["data"]), NOW)
    await settle(s)
    with s.owner.messages.transaction():
        s.owner.messages.db.execute(
            "UPDATE operations SET state='history_evicted',result=NULL WHERE op_id='evicted-receipt'")
    before = list(s.calls)
    with pytest.raises(RuntimeError) as evicted:
        await event.bot.send(event.route, new_chain, operation_id="evicted-receipt")
    assert evicted.value.code == "operation_history_evicted" and s.calls == before


async def test_in_flight_card_operation_is_not_replayed(callback_case):
    s, event, star, _ = callback_case
    button = await star.button(event, label="执行")
    chain = MessageChain([Json(card(button))])
    s.modes[:] = ["wait"]
    sending = asyncio.create_task(event.bot.send(event.route, chain, operation_id="in-flight-receipt"))
    try:
        await asyncio.wait_for(s.entered.wait(), 2)
        before = list(s.calls)
        with pytest.raises(RuntimeError) as in_flight:
            await event.bot.send(event.route, chain, operation_id="in-flight-receipt")
        assert in_flight.value.code == "operation_already_attempted" and s.calls == before
    finally:
        s.release.set()
        await sending
    assert event.bot.qq.send_status("in-flight-receipt")["state"] == "sent"
    assert len(s.calls) == 1


async def test_media_callback_receipt_rechecks_owned_local_file_hash_before_reuse(callback_case, plugin_module, media, tmp_path):
    s, event, star, _ = callback_case
    api = importlib.import_module(plugin_module.__package__ + ".api")
    s.instance.http._factory = media.http._factory
    s.instance.media.transfer = type(s.instance.media.transfer)(
        s.owner.media_pool, session_factory=media.service.transfer.session_factory)
    file_path = tmp_path / "card-image.png"
    file_path.write_bytes(PNG)
    button = await star.button(event, label="执行")
    item = api.media_card(api.MediaInput("image", file_path.as_uri()),
                          {"content": {"rows": [{"buttons": [button]}]}})
    chain = MessageChain([item])
    first = await event.bot.send(event.route, chain, operation_id="file-card-receipt")
    assert first["state"] == "sent" and first["media"]["source"] == "bytes"
    before_calls, before_puts = list(media.calls), list(media.puts)
    clock = [NOW + 121]
    s.owner.messages.clock = lambda: clock[0]
    retained = await event.bot.send(event.route, chain, operation_id="file-card-receipt")
    assert retained["message_id"] == first["message_id"] and retained["operation_id"] == first["operation_id"]
    assert retained["media"] == {key: value for key, value in first["media"].items() if key != "raw_url"}
    assert "raw_url" not in retained["media"]
    assert media.calls == before_calls and media.puts == before_puts
    file_path.write_bytes(PNG + b"changed")
    with pytest.raises(RuntimeError) as conflict:
        await event.bot.send(event.route, chain, operation_id="file-card-receipt")
    assert conflict.value.code == "operation_conflict"
    assert media.calls == before_calls and media.puts == before_puts
    with pytest.raises(RuntimeError) as fresh:
        await event.bot.send(event.route, chain, operation_id="new-file-card")
    assert fresh.value.code == "ticket_unavailable"
    assert media.calls == before_calls and media.puts == before_puts


@pytest.mark.parametrize("admin,data,allowed", [(False, "approved", False), (True, "denied", False),
                                                (True, "approved", True)])
async def test_button_rechecks_host_permission_and_custom_filter(callback_case, admin, data, allowed):
    s, event, star, seen = callback_case
    button = await star.button(event, label="审批", audience="all", data=data, permission="admin",
                               filter_handler=f"{type(star).__module__}_button_policy")
    other = await star.button(event, label="取消", audience="all", data="cancel")
    button["group_id"] = other["group_id"] = "approval"
    await event.send(MessageChain([Json(card(button, other))]))
    s.owner.context.get_config()["admins_id"] = ["reviewer"] if admin else ["user-one"]
    s.service.accept(interaction(s.config, token=button["action"]["data"], actor="reviewer"), NOW)
    await settle(s)
    record = s.service.records()[0]
    assert record["ack"] == "succeeded"
    if allowed:
        assert seen == [data] and record["business"] == "finished_unconfirmed"
    else:
        assert not seen and record["error"]["code"] == "callback_filtered"
    assert s.service.accept(interaction(s.config, token=other["action"]["data"], actor="reviewer",
                                        interaction_id="cancel", event_id="cancel-envelope"), NOW)
    await settle(s)
    assert seen == ([data] if allowed else ["cancel"])


async def test_button_does_not_drop_a_missing_host_filter(callback_case):
    s, event, star, seen = callback_case
    policy = f"{type(star).__module__}_button_policy"
    button = await star.button(event, label="确认", data="denied", filter_handler=policy)
    await event.send(MessageChain([Json(card(button))]))
    star_handlers_registry.get_handler_by_full_name(policy).event_filters.clear()
    s.service.accept(interaction(s.config, token=button["action"]["data"]), NOW)
    await settle(s)
    assert not seen and s.service.records()[0]["error"]["code"] == "ticket_stale"


async def test_legacy_handler_ticket_is_not_dispatched_to_consumer_service(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    await event.send(MessageChain([Json(card(button))]))
    token = button["action"]["data"]
    key, _, body = s.service.callbacks._lookup(token)
    for field in ("ticket_id", "plugin_id", "service_id"):
        del body[field]
    body.update(plugin="third-party-buttons", handler="confirm", name="confirm", binding="old", instance="old")
    with s.owner.messages.transaction():
        s.owner.messages.db.execute("UPDATE callback_tickets SET body=? WHERE token=?", (json.dumps(body), key))
    s.service.accept(interaction(s.config, token=token), NOW)
    await settle(s)
    record = s.service.records()[0]
    assert not seen and record["ack"] == "succeeded" and record["error"]["code"] == "ticket_stale"


async def test_callback_different_target_and_aged_event_never_execute(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    await event.send(MessageChain([Json(card(button))]))
    s.service.accept(interaction(s.config, token=button["action"]["data"], target="other-group"), NOW)
    await settle(s)
    assert not seen and s.service.records()[0]["business"] == "rejected"
    s.owner.messages.clock = lambda: NOW + 4
    with pytest.raises(RuntimeError) as error:
        s.service.accept(interaction(s.config, token=button["action"]["data"], interaction_id="late", event_id="late-outer"), NOW)
    assert error.value.code == "interaction_expired" and not seen


async def test_expired_ticket_rejects_fresh_event_and_never_executes(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    await event.send(MessageChain([Json(card(button))]))
    s.owner.messages.clock = lambda: NOW + 121
    frame = interaction(s.config, token=button["action"]["data"], interaction_id="fresh-event", event_id="fresh-envelope")
    frame["d"]["timestamp"] = datetime.fromtimestamp(NOW + 121, UTC).isoformat()
    s.service.accept(frame, NOW + 121)
    await settle(s)
    assert s.service.records()[0]["ack"] == "succeeded"
    assert s.service.records()[0]["business"] == "rejected" and not seen


async def test_reconstructed_ticket_store_cannot_replay_consumed_business(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行", data="once")
    await event.send(MessageChain([Json(card(button))]))
    token = button["action"]["data"]
    s.service.accept(interaction(s.config, token=token), NOW)
    await settle(s)
    assert seen == ["once"]
    s.service.callbacks = type(s.service.callbacks)(s.instance)
    s.service.accept(interaction(s.config, token=token, interaction_id="different-click", event_id="different-envelope"), NOW)
    await settle(s)
    assert seen == ["once"] and s.service.records()[0]["business"] == "rejected"


async def test_applied_settings_change_invalidates_issued_callback(callback_case):
    s, event, star, seen = callback_case
    button = await star.button(event, label="执行")
    await event.send(MessageChain([Json(card(button))]))
    key = s.instance.identity.settings_key
    value = s.owner.store.get(key)
    saved = s.owner.store.mutate(key, value["revision"], "fixture", operation="save", patch={"title": "changed"})
    s.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    s.service.accept(interaction(s.config, token=button["action"]["data"]), NOW)
    await settle(s)
    assert not seen and s.service.records()[0]["business"] == "rejected"

async def test_keyboard_switch_disables_owned_callbacks_but_not_native_prefill_cards(callback_case):
    s, event, star, _ = callback_case
    key = s.instance.identity.settings_key
    value = s.owner.store.get(key)
    saved = s.owner.store.mutate(key, value["revision"], "fixture", operation="save", patch={"extensions": {"keyboard_enabled": False}})
    s.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    with pytest.raises(RuntimeError) as error:
        await star.button(event, label="执行")
    assert error.value.code == "keyboard_disabled"
    payload = {"msg_type": 2, "markdown": {"content": "prefill"},
               "keyboard": {"content": {"rows": [{"buttons": [{
                   "id": "start", "render_data": {"label": "帮助", "style": 1},
                   "action": {"type": 2, "permission": {"type": 2}, "data": "/帮助", "enter": False},
               }]}]}}}
    await event.send(MessageChain([Json(payload)]))
    assert s.calls[-1][2]["keyboard"] == payload["keyboard"]



async def test_c2c_callback_uses_user_route_and_direct_result(callback_case):
    s, _, star, seen = callback_case
    accept(s.owner, s.instance, event="C2C_MESSAGE_CREATE", target="user-one", message_id="c2c-button")
    assert s.instance.consumer.step()
    event = s.instance._event_queue.get_nowait()
    calls = []
    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "c2c-fixture", "expires_in": 7200})
        calls.append((request.method, request.path, await request.json()))
        return web.Response(status=204) if request.method == "PUT" else web.json_response({"id": "c2c-card"})
    try:
        async with upstream(handler) as base:
            s.instance.http._factory = lambda: MappedSession(base)
            s.instance.ack_http._factory = lambda: MappedSession(base)
            button = await star.button(event, label="执行", data="c2c")
            await event.send(MessageChain([Json(card(button))]))
            frame = interaction(s.config, token=button["action"]["data"])
            frame["d"].update(scene="c2c", chat_type=2, user_openid="user-one")
            frame["d"].pop("group_openid")
            frame["d"].pop("group_member_openid")
            s.service.accept(frame, NOW)
            await settle(s)
        assert seen == ["c2c"]
        assert [(method, path) for method, path, _ in calls] == [
            ("POST", "/v2/users/user-one/messages"), ("PUT", "/interactions/inner-interaction"),
            ("POST", "/v2/users/user-one/messages")]
        assert calls[-1][2]["event_id"] == "outer-event"
    finally:
        event.cleanup_temporary_local_files()


@pytest.mark.parametrize("response_mode", ["files_rejected", "send_unknown"])
async def test_media_callback_ticket_lifecycle_tracks_message_outcome(callback_case, plugin_module, response_mode):
    s, event, star, seen = callback_case
    api = importlib.import_module(plugin_module.__package__ + ".api")
    types = importlib.import_module(plugin_module.__package__ + ".v2.media.types")
    calls = []
    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "media-fixture", "expires_in": 7200})
        calls.append((request.method, request.path, await request.json()))
        if request.path.endswith("/files"):
            if response_mode == "files_rejected":
                return web.json_response({"code": 850026}, status=400)
            return web.json_response({"file_info": "qq-owned", "ttl": 60})
        assert request.path == "/v2/groups/group-one/messages"
        return web.json_response({})
    async with upstream(handler) as base:
        s.instance.http._factory = lambda: MappedSession(base)
        button = await star.button(event, label="执行")
        image = types.MediaInput("image", "https://assets.test/photo.png")
        item = api.media_card(image, {"content": {"rows": [{"buttons": [button]}]}})
        with pytest.raises(RuntimeError) as error:
            await event.bot.send(event.route, MessageChain([item]), operation_id="media-card-op")
        if response_mode == "files_rejected":
            assert error.value.phase == "not_sent"
            assert [path for _, path, _ in calls] == ["/v2/groups/group-one/files"]
            assert s.owner.messages.db.execute("SELECT count(*) FROM callback_tickets").fetchone()[0] == 0
        else:
            assert error.value.phase == "result_unknown"
            assert [path for _, path, _ in calls] == ["/v2/groups/group-one/files", "/v2/groups/group-one/messages"]
            assert s.owner.messages.db.execute("SELECT published FROM callback_tickets").fetchone()[0] == 1
            with pytest.raises(RuntimeError) as unknown:
                await event.bot.send(event.route, MessageChain([item]), operation_id="media-card-op")
            assert unknown.value.code == "send_result_unknown"
            assert len(calls) == 2 and not seen



async def test_slow_callback_business_does_not_occupy_ack_intake(dispatch, monkeypatch):
    s = dispatch
    all_started, release, fresh_acked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = 0
    original_acknowledge = s.service.acknowledge

    async def track_ack(key, event, code=0):
        result = await original_acknowledge(key, event, code)
        if event.interaction_id == "fresh-menu" and result:
            fresh_acked.set()
        return result

    async def slow_business(event, token):
        nonlocal started
        started += 1
        if started == 8:
            all_started.set()
        await release.wait()
        return "finished_unconfirmed"

    monkeypatch.setattr(s.service.callbacks, "dispatch", slow_business)
    monkeypatch.setattr(s.service, "acknowledge", track_ack)
    try:
        for index in range(8):
            assert s.service.accept(interaction(
                s.config, token="qv2cb.slow-fixture", interaction_id=f"slow-{index}",
                event_id=f"slow-envelope-{index}",
            ), NOW)
        await asyncio.wait_for(all_started.wait(), 2)
        assert len([path for method, path, _ in s.calls if method == "PUT"]) == 8
        assert s.service.accept(interaction(
            s.config, kind=12, interaction_id="fresh-menu", event_id="fresh-menu-envelope",
        ), NOW)
        await asyncio.wait_for(fresh_acked.wait(), 2)
        assert ("PUT", "/interactions/fresh-menu", {"code": 0}) in s.calls
    finally:
        release.set()
        await settle(s)


async def test_group_callback_obeys_profile_allowlist_admin_exemption_and_session_gates(callback_case, monkeypatch):
    s, event, star, seen = callback_case
    config = s.owner.context.get_config()
    umo = event.unified_msg_origin
    profile = {**config, "admins_id": [], "platform_settings": {
        "enable_id_white_list": True, "id_whitelist": ["another-group"],
        "wl_ignore_admin_on_group": False, "wl_ignore_admin_on_friend": False, "id_whitelist_log": False,
    }}
    monkeypatch.setattr(s.owner.context, "get_config", lambda target=None: profile if target == umo else config)

    button = await star.button(event, label="确认", data="denied")
    other = await star.button(event, label="管理员确认", data="admin-allowed")
    button["group_id"] = other["group_id"] = "session"
    await event.send(MessageChain([Json(card(button, other))]))
    s.service.accept(interaction(s.config, token=button["action"]["data"]), NOW)
    await settle(s)
    assert seen == [] and s.service.records()[0]["error"]["code"] == "callback_session_denied"

    profile["admins_id"] = ["user-one"]
    profile["platform_settings"]["wl_ignore_admin_on_group"] = True
    s.service.accept(interaction(s.config, token=other["action"]["data"], interaction_id="host-admin", event_id="admin-envelope"), NOW)
    await settle(s)
    assert seen == ["admin-allowed"] and s.service.records()[0]["business"] == "finished_unconfirmed"

    profile["admins_id"] = []
    profile["platform_settings"]["id_whitelist"] = [umo]
    config["platform_settings"]["id_whitelist"] = ["unrelated-global"]
    button = await star.button(event, label="确认", data="profile-allowed")
    await event.send(MessageChain([Json(card(button))]))
    s.service.accept(interaction(s.config, token=button["action"]["data"], interaction_id="profile", event_id="profile-envelope"), NOW)
    await settle(s)
    assert seen == ["admin-allowed", "profile-allowed"]

    seen.clear()
    for index, blocked in enumerate((umo, "group-one")):
        button = await star.button(event, label="确认", data=f"session-off-{index}")
        await event.send(MessageChain([Json(card(button))]))
        profile["platform_settings"]["id_blacklist"] = [blocked]
        try:
            s.service.accept(interaction(s.config, token=button["action"]["data"], interaction_id=f"sess-off-{index}", event_id=f"sess-off-env-{index}"), NOW)
            await settle(s)
            assert not seen and s.service.records()[0]["error"]["code"] == "callback_session_disabled"
        finally:
            profile["platform_settings"].pop("id_blacklist", None)

    button = await star.button(event, label="确认", data="plugin-off")
    await event.send(MessageChain([Json(card(button))]))
    profile["disabled_plugins"] = ["third-party-buttons"]
    try:
        s.service.accept(interaction(s.config, token=button["action"]["data"], interaction_id="session-plugin", event_id="session-plugin-envelope"), NOW)
        await settle(s)
        assert not seen and s.service.records()[0]["business"] == "rejected"
        assert s.service.records()[0]["error"]["code"] == "callback_unavailable"
    finally:
        profile.pop("disabled_plugins", None)


async def test_c2c_callback_obeys_friend_allowlist_and_host_admin_exemption(callback_case):
    s, _, star, seen = callback_case
    accept(s.owner, s.instance, event="C2C_MESSAGE_CREATE", target="user-one", message_id="friend-gate")
    assert s.instance.consumer.step()
    event = s.instance._event_queue.get_nowait()
    calls = []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "friend-gate-fixture", "expires_in": 7200})
        calls.append((request.method, request.path, await request.json()))
        return web.Response(status=204) if request.method == "PUT" else web.json_response({"id": "friend-gate-message"})

    def click(token, interaction_id):
        frame = interaction(s.config, token=token, interaction_id=interaction_id, event_id=f"{interaction_id}-envelope")
        frame["d"].update(scene="c2c", chat_type=2, user_openid="user-one")
        frame["d"].pop("group_openid")
        frame["d"].pop("group_member_openid")
        return frame

    try:
        async with upstream(handler) as base:
            s.instance.http._factory = lambda: MappedSession(base)
            s.instance.ack_http._factory = lambda: MappedSession(base)
            button = await star.button(event, label="执行", data="denied-friend")
            await event.send(MessageChain([Json(card(button))]))
            config = s.owner.context.get_config()
            config["platform_settings"] = {
                "enable_id_white_list": True, "id_whitelist": ["another-user"],
                "wl_ignore_admin_on_group": False, "wl_ignore_admin_on_friend": False, "id_whitelist_log": False,
            }
            s.service.accept(click(button["action"]["data"], "friend-denied"), NOW)
            await settle(s)
            assert not seen and s.service.records()[0]["error"]["code"] == "callback_session_denied"
            config["admins_id"] = ["user-one"]
            config["platform_settings"]["wl_ignore_admin_on_friend"] = True
            button = await star.button(event, label="执行", data="allowed-friend")
            await event.send(MessageChain([Json(card(button))]))
            s.service.accept(click(button["action"]["data"], "friend-admin"), NOW)
            await settle(s)
            assert seen == ["allowed-friend"] and s.service.records()[0]["business"] == "finished_unconfirmed"
    finally:
        event.cleanup_temporary_local_files()


async def test_callback_ticket_capacity_isolated_by_appid_and_environment(callback_case, monkeypatch):
    import hashlib

    from v2.messaging.store import robot_key
    s, event, star, _ = callback_case
    owner, instance = s.owner, s.instance
    callbacks_module = importlib.import_module(type(instance.extensions.callbacks).__module__)
    assert callbacks_module.CALLBACK_TICKET_CAPACITY == 4096
    monkeypatch.setattr(callbacks_module, "CALLBACK_TICKET_CAPACITY", 3)
    clock = [NOW]
    owner.messages.clock = lambda: clock[0]
    route = event.route
    first = await star.button(event, label="执行")
    key = robot_key(route.robot)
    stored = owner.messages.db.execute(
        "SELECT expires,body FROM callback_tickets WHERE token=? AND robot=?",
        (hashlib.sha256(first["action"]["data"].encode()).hexdigest(), key),
    ).fetchone()
    assert stored is not None and stored["expires"] == NOW + 120

    with owner.messages.transaction():
        owner.messages.db.executemany(
            "INSERT INTO callback_tickets VALUES(?,?,?,?,?,?,?)",
            ((hashlib.sha256(f"qv2cb.fixture-{i:04d}".encode()).hexdigest(), key,
              stored["expires"], 0, 0, None, stored["body"]) for i in range(3)),
        )
    with pytest.raises(RuntimeError) as full:
        await star.button(event, label="满额")
    assert full.value.code == "ticket_capacity"

    sibling_cfg = {**s.config, "id": "second-platform", "appid": "second-app"}
    owner.context.get_config()["platform"].append(sibling_cfg)
    sibling = owner.adapter_class(sibling_cfg, {}, asyncio.Queue())
    s_key = sibling.identity.settings_key
    cur = owner.store.get(s_key)
    saved = owner.store.mutate(s_key, cur["revision"], "fixture", operation="save", patch={"extensions": {"keyboard_enabled": True}})
    owner.store.mutate(s_key, saved["revision"], "fixture", operation="apply")

    clock[0] = NOW + 119
    sibling_route = sibling.client.route_for("group", "group-one")
    button = sibling.extensions.callbacks.issue(sibling_route, "user-one", star.token, label="独立")
    ticket = button["action"]["data"]
    sibling.extensions.callbacks.validate(sibling_route, ticket, button["action"]["permission"])
    with pytest.raises(RuntimeError) as mismatch:
        instance.extensions.callbacks._lookup(ticket)
    assert mismatch.value.code == "ticket_unavailable"

    clock[0] = NOW + 121
    renewed = await star.button(event, label="已回收")
    instance.extensions.callbacks.validate(route, renewed["action"]["data"], renewed["action"]["permission"])


def test_command_handler_fingerprint_stability_and_const_change():
    import types
    from types import SimpleNamespace

    from v2.commands import binding_fingerprint

    nested_source = (
        'async def callback(self, event):\n'
        '    values = ("alpha", "beta", (7, 11))\n'
        '    async def nested(value):\n'
        '        return ("nested constant", values, value in {"plum", "oak", "pear", "melon", "fig", "apple", "mango"})\n'
        '    yield await nested(event)\n'
    )
    ns2 = {}
    exec(compile(nested_source, "<nested-fingerprint-fixture>", "exec"), ns2)
    fn2 = ns2["callback"]
    inst_obj = object()
    plugin = SimpleNamespace(name="nested-fixture", star_cls=inst_obj)
    handler = SimpleNamespace(handler=functools.partial(fn2, inst_obj),
                              handler_module_path="fixture.nested", handler_full_name="fixture.nested_callback")
    before = binding_fingerprint(plugin, handler, [], [])
    nested = next(value for value in fn2.__code__.co_consts if isinstance(value, types.CodeType))
    c_idx = next(index for index, value in enumerate(nested.co_consts)
                 if isinstance(value, str) and value == "nested constant")
    _ = (fn2.__code__.co_consts, nested.co_consts, nested.co_consts[c_idx])
    assert binding_fingerprint(plugin, handler, [], []) == before

    changed = nested.replace(co_consts=tuple("changed nested result" if value == "nested constant" else value
                                             for value in nested.co_consts))
    fn2.__code__ = fn2.__code__.replace(co_consts=tuple(changed if value is nested else value
                                                        for value in fn2.__code__.co_consts))
    handler.handler = functools.partial(fn2, inst_obj)
    assert binding_fingerprint(plugin, handler, [], []) != before
def test_real_host_partial_binding_and_unknown_callables_do_not_execute():
    class Owner:
        def __repr__(self):
            raise AssertionError("private state must not be represented")
    owner = Owner()
    plugin = SimpleNamespace(name="fixture", star_cls=owner)
    def function(self, event):
        raise AssertionError("not executable during collection")
    handler = SimpleNamespace(handler=function, handler_module_path="fixture", handler_full_name="fixture.command")
    original = binding_fingerprint(plugin, handler, [], [])
    handler.handler = functools.partial(function, owner)
    assert binding_fingerprint(plugin, handler, [], []) == original
    for unsafe in [functools.partial(function, object()), functools.partial(function, owner, token="private"), lambda: None]:
        handler.handler = unsafe
        if isinstance(unsafe, functools.partial):
            assert binding_fingerprint(plugin, handler, [], []) is None
        else:
            assert binding_fingerprint(plugin, handler, [], []) != original
def test_owned_button_uses_button_action_filter(plugin_module):
    assert any(
        handler.handler_module_path == plugin_module.__name__
        and handler.handler_name == "owned_button"
        and any(isinstance(item, ButtonActionFilter) for item in handler.event_filters)
        for handler in star_handlers_registry
    )
