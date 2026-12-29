"""Exercise independently loaded consumers through the host registry and local QQ upstream."""

import asyncio
import base64
import json
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from support.interaction_fixtures import interaction
from support.media_fixtures import PNG
from support.payloads import chat_payload
from transport_assembly import signed

PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
CONSUMERS = ("service_alpha", "service_beta")


MENU_CONSUMER = "menu_consumer"


def install_plugin(directory, name, fixture, *, dependency=False):
    target = directory / name
    target.mkdir()
    metadata = f"name: {name}\nauthor: fixture\ndesc: QQ service consumer\nversion: v1.0.0\n"
    if dependency:
        metadata += f'dependencies:\n  {PROVIDER}: ">=1,<2"\n'
    (target / "metadata.yaml").write_text(metadata, encoding="utf-8")
    shutil.copyfile(Path(__file__).parent / "fixtures" / fixture, target / "main.py")


def install_consumers(directory):
    for name in CONSUMERS:
        install_plugin(directory, name, "service_consumer.py", dependency=name == CONSUMERS[0])


def install_menu_consumer(directory):
    install_plugin(directory, MENU_CONSUMER, "menu_consumer.py", dependency=True)


async def consumers_ready(lifecycle):
    consumers = [lifecycle.star_context.get_registered_star(name).star_cls for name in CONSUMERS]
    await asyncio.wait_for(asyncio.gather(*(consumer.ready.wait() for consumer in consumers)), 5)
    return consumers

async def menu_consumer_ready(lifecycle):
    consumer = lifecycle.star_context.get_registered_star(MENU_CONSUMER).star_cls
    await asyncio.wait_for(consumer.ready.wait(), 5)
    return consumer

async def service_roundtrip(lifecycle, http, instance, callback, replies, completed, probe, uncertain_writes):
    alpha, beta = await consumers_ready(lifecycle)
    native, events = alpha.native, alpha.events
    registry = lifecycle.star_context.service
    transfers = await registry.require(PROVIDER, "qq-transfers", timeout=0)
    ref = next(item for item in await native.list_instances() if item["platform_id"] == instance.identity.platform_id)
    assert ref["generation"] == instance.identity.generation
    onebot = await registry.require(PROVIDER, "qq-onebot", timeout=0)
    version = await onebot.call_action(ref, "get_version_info", {})
    assert version["app_version"] == lifecycle.star_context.get_registered_star(PROVIDER.split("/")[1]).version.lstrip("v")
    alpha_ref, beta_ref = ({**ref, "owner_token": star.token} for star in (alpha, beta))
    names = ["GROUP_AT_MESSAGE_CREATE"]
    sub_a, sub_b = await asyncio.gather(events.subscribe(alpha_ref, names), events.subscribe(beta_ref, names))

    async def post(payload):
        req = signed(payload, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
        response = await http.post(callback, content=req.raw, headers=dict(req.headers))
        assert response.status_code == 200 and response.json() == {"op": 12}

    payload = chat_payload(message_id="service-command", text="/service_alpha_group", timestamp=time.time())
    await post(payload)
    wire, event, (raw, projected, receipt), notice_a, notice_b = await asyncio.wait_for(asyncio.gather(
        replies.get(), completed.get(), alpha.receipts.get(), alpha.notices.get(), beta.notices.get()), 5)
    assert raw["group_openid"] == projected["group_id"] == "group-one"
    assert "group_id" not in raw and "group_openid" not in projected
    assert wire["msg_id"] == "service-command" and wire["msg_seq"] == 1 and wire["content"] == "Assembly Group"
    assert (await native.send_status(alpha_ref, receipt["operation_id"]))["state"] == "sent"
    assert json.loads(json.dumps(notice_a))["payload"] == notice_b["payload"] == payload
    assert (notice_a["subscription_id"], notice_b["subscription_id"]) == (sub_a, sub_b)
    assert event.get_extra("qq_v2_ref")["generation"] == ref["generation"]
    assert not await events.unsubscribe(beta_ref, sub_a)

    button = await events.callback_button(notice_a["ref"], label="确认", data={"id": "fixture"})
    card = {"msg_type": 2, "markdown": {"content": "确认操作"},
            "keyboard": {"content": {"rows": [{"buttons": [button]}]}}}
    await native.send(notice_a["ref"], "group", "group-one", {"type": "json", "data": card}, operation_id="service-card")
    card_wire = await asyncio.wait_for(replies.get(), 3)
    click = interaction({"appid": "new-fixture-app"}, token=card_wire["keyboard"]["content"]["rows"][0]["buttons"][0]["action"]["data"],
                        event_id="service-button-event", interaction_id="service-button")
    click["d"]["timestamp"] = datetime.now(UTC).isoformat()
    await post(click)
    notice = await asyncio.wait_for(alpha.buttons.get(), 5)
    assert notice["data"] == {"id": "fixture"} and beta.buttons.empty()
    assert probe.acks.count("/interactions/service-button") == 1

    upload = await transfers.begin_upload(alpha_ref, "group", "group-one", "base64://" + base64.b64encode(PNG).decode(),
                                          name="service.png", operation_id="service-upload")
    assert upload["part_indices"] == [0]
    puts = len(probe.puts)
    with pytest.raises(RuntimeError):
        await transfers.put_part(beta_ref, upload["task_id"], 0)
    assert len(probe.puts) == puts
    await transfers.put_part(alpha_ref, upload["task_id"], 0)
    await transfers.finish_part(alpha_ref, upload["task_id"], 0)
    uploaded = await transfers.complete_upload(alpha_ref, upload["task_id"])
    assert uploaded["file_info"] == "assembly-file" and probe.puts[puts:] == [PNG]
    await native.post_group_message(notice_a["ref"], "group-one", msg_type=7,
                                    media={"file_info": uploaded["file_info"]}, msg_id="service-command",
                                    operation_id="service-use-upload")
    media_wire = await asyncio.wait_for(replies.get(), 3)
    assert media_wire["media"] == {"file_info": uploaded["file_info"]} and media_wire["msg_id"] == "service-command"

    stream = await transfers.begin_stream(notice_b["ref"], "group", "group-one", operation_id="service-stream", markdown=False)
    for fragment in ("service", " stream"):
        await transfers.append_stream(notice_b["ref"], stream["task_id"], fragment)
    result = await transfers.finish_stream(notice_b["ref"], stream["task_id"])
    stream_wire = await asyncio.wait_for(replies.get(), 3)
    assert result["mode"] == "aggregate" and stream_wire["content"] == "service stream" and stream_wire["msg_id"] == "service-command"

    for _ in range(2):
        with pytest.raises(RuntimeError):
            await native.send(notice_b["ref"], "group", "group-one", "service outcome unknown",
                              markdown=False, operation_id="service-unknown")
    assert len(uncertain_writes) == 1 and uncertain_writes[0]["msg_id"] == "service-command"
    assert (await native.send_status(beta_ref, "service-unknown"))["state"] == "unknown"

    await lifecycle.plugin_manager.turn_off_plugin(CONSUMERS[0])
    with pytest.raises(RuntimeError) as stale:
        await native.get_status(notice_a["ref"])
    assert stale.value.code == "stale_owner"
    assert (await native.get_status(beta_ref))["platform_id"] == ref["platform_id"]
    assert await events.unsubscribe(beta_ref, sub_b)
    assert not instance.media.blobs and instance.owner.media_pool.used == 0
