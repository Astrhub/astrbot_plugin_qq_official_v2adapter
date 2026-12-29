"""Portable host button clicks decode into ButtonInteraction events on the real ACK lane."""
import asyncio
import copy
import time
from types import SimpleNamespace

import pytest
from aiohttp import web
from astrbot.core.message.components import ButtonInteraction
from astrbot.core.platform.button_interaction import BUTTON_ACTION_EXPIRED_MESSAGE, encode_button_callback
from support.interaction_fixtures import interaction
from support.host_harness import plugin_module as plugin_module
from support.delivery_fixtures import receiver as receiver
from support.payloads import NOW
from transport_assembly import MappedSession, upstream


@pytest.fixture
def host_config():
    from astrbot.core.config.default import DEFAULT_CONFIG
    value = copy.deepcopy(DEFAULT_CONFIG)
    value["wake_prefix"] = ["#"]
    value["plugin_set"] = ["another-plugin"]
    value["platform_settings"].update(ignore_bot_self_message=False, ignore_at_all=True, empty_mention_waiting=True)
    return value


@pytest.fixture
async def clicks(receiver, config, monkeypatch):
    owner, instance = receiver
    from astrbot.core.utils.metrics import Metric
    async def metric_upload(**kwargs):
        return None
    monkeypatch.setattr(Metric, "upload", metric_upload)
    calls = []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "click-fixture", "expires_in": 7200})
        calls.append((request.method, request.path, await request.json()))
        if request.path.startswith("/interactions/"):
            return web.Response(status=204)
        assert request.path == "/v2/groups/group-one/messages"
        return web.json_response({"id": "portable-reply", "ext_info": {"ref_idx": "REFIDX_click"}})

    async with upstream(handler) as base:
        instance.http._factory = lambda: MappedSession(base)
        instance.ack_http._factory = lambda: MappedSession(base)
        monkeypatch.setattr(instance.sender, "is_online", lambda: True)
        try:
            yield SimpleNamespace(owner=owner, instance=instance, service=instance.extensions,
                                  config=config, calls=calls)
        finally:
            await instance.extensions.close()


async def settle(s):
    await asyncio.wait_for(asyncio.gather(*tuple(s.service.tasks)), 3)


@pytest.mark.asyncio
async def test_host_token_click_acks_zero_and_enters_the_host_queue(clicks):
    s = clicks
    token = encode_button_callback("portable-action", {"item": 7})
    payload = interaction(s.config, token=token, interaction_id="portable-click", event_id="outer-click")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.calls == [("PUT", "/interactions/portable-click", {"code": 0})]
    event = s.instance._event_queue.get_nowait()
    component = event.get_messages()[0]
    assert isinstance(component, ButtonInteraction)
    assert (component.action_id, component.data) == ("portable-action", {"item": 7})
    assert component.interaction_id == "portable-click" and component.source_message_id == "real-operated-message"
    assert component.callback_data == token
    assert event.message_str == "" and event.get_sender_id() == "user-one" and event.get_group_id() == "group-one"
    assert event.get_extra("qq_source_kind") == "interaction_button"
    assert event.raw_data["derived_from_interaction"] is True and event.raw_data["id"] == "outer-click"
    assert event.bot._source.interaction_id == "portable-click" and event.bot._source.message_id is None
    record = s.service.records()[0]
    assert record["ack"] == "succeeded" and record["business"] == "queued"
    event.set_extra("activated_handlers", [object()])
    event.delivery_finished()
    assert s.service.records()[0]["business"] == "finished_unconfirmed"
    event.cleanup_temporary_local_files()
    assert not s.owner.delivery_slots.events


@pytest.mark.asyncio
async def test_expired_host_token_is_admitted_and_the_host_pipeline_owns_the_notice(clicks, host_config):
    s = clicks
    token = encode_button_callback("portable-expired", None, expires_at=time.time() - 1)
    payload = interaction(s.config, token=token, interaction_id="expired-click", event_id="outer-expired")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.calls == [("PUT", "/interactions/expired-click", {"code": 0})]
    event = s.instance._event_queue.get_nowait()
    assert event.get_messages()[0].callback_data == token
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.waking_check import stage as waking
    # The adapter never blocks an expired token; the real host stage decides and answers.
    stage = waking.WakingCheckStage()
    await stage.initialize(PipelineContext(host_config, None, "selected-profile"))
    await stage.process(event)
    assert event.is_stopped()
    method, path, body = s.calls[-1]
    assert method == "POST" and path == "/v2/groups/group-one/messages"
    assert body["event_id"] == "outer-expired" and body["markdown"]["content"] == BUTTON_ACTION_EXPIRED_MESSAGE
    event.cleanup_temporary_local_files()


@pytest.mark.asyncio
async def test_unknown_host_token_acks_one_without_an_event(clicks):
    s = clicks
    payload = interaction(s.config, token="astrbot:missing", interaction_id="unknown-click", event_id="outer-unknown")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.calls == [("PUT", "/interactions/unknown-click", {"code": 1})]
    assert s.instance._event_queue.empty()
    record = s.service.records()[0]
    assert record["ack"] == "succeeded" and record["business"] == "rejected"
    assert record["error"] == {"code": "portable_callback_invalid"}


@pytest.mark.asyncio
async def test_external_template_click_uses_the_button_identity_without_callback_data(clicks):
    s = clicks
    payload = interaction(s.config, token="menu-data", button_id="template-button",
                          interaction_id="external-click", event_id="outer-external")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.calls == [("PUT", "/interactions/external-click", {"code": 0})]
    component = s.instance._event_queue.get_nowait().get_messages()[0]
    assert (component.action_id, component.data) == ("template-button", "menu-data")
    assert component.callback_data is None
    raw = interaction(s.config, token="raw-data", interaction_id="raw-click", event_id="outer-raw")
    assert s.service.accept(raw, NOW)
    await settle(s)
    component = s.instance._event_queue.get_nowait().get_messages()[0]
    assert (component.action_id, component.data) == ("raw-data", "raw-data") and component.callback_data is None


@pytest.mark.asyncio
async def test_full_host_queue_rejects_the_click_after_its_ack(clicks):
    s = clicks
    s.owner.delivery_slots.capacity = 0
    token = encode_button_callback("portable-busy", None)
    payload = interaction(s.config, token=token, interaction_id="busy-click", event_id="outer-busy")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.calls == [("PUT", "/interactions/busy-click", {"code": 0})]
    assert s.instance._event_queue.empty()
    record = s.service.records()[0]
    assert record["ack"] == "succeeded" and record["business"] == "rejected"
    assert record["error"]["code"] == "delivery_backpressure"


@pytest.mark.asyncio
async def test_repeated_and_conflicting_clicks_keep_the_retained_receipt(clicks):
    s = clicks
    token = encode_button_callback("portable-once", None)
    payload = interaction(s.config, token=token, interaction_id="same-click", event_id="outer-same")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.calls) == 1 and s.instance._event_queue.qsize() == 1
    conflicting = interaction(s.config, token=token, target="other-group",
                              interaction_id="same-click", event_id="outer-same")
    with pytest.raises(Exception) as error:
        s.service.accept(conflicting, NOW)
    assert error.value.code == "extension_event_conflict"
    s.instance._event_queue.get_nowait().cleanup_temporary_local_files()
