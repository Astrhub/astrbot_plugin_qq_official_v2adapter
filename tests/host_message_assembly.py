"""Profile routing, builtin group context and reply decoration on real V2 events."""
import asyncio
import copy
import time

from support.payloads import chat_payload
from support.compat_fixtures import GROUP_BOT, READY_ID
from transport_assembly import signed


async def host_message_roundtrip(lifecycle, client, owner, instance, callback, replies, completed):
    manager = owner.context.astrbot_config_mgr
    config = copy.deepcopy(dict(owner.context.get_config()))
    config["wake_prefix"] = ["#"]
    config["platform_settings"].update(unique_session=True, ignore_bot_self_message=False, ignore_at_all=True,
        reply_with_mention=False, reply_with_quote=False, empty_mention_waiting=True)
    config["provider_ltm_settings"]["group_icl_enable"] = True
    config["provider_ltm_settings"]["active_reply"]["enable"] = False
    profile = await manager.create_conf(config, "V2 host configuration")
    previous_routes = dict(manager.ucr.umop_to_conf_id)
    previous_isolated, previous_bot = instance.session_isolated, instance.bot_id
    instance.session_isolated, instance.bot_id = False, READY_ID
    count = 0

    async def receive(text, *, mention=False, sender="user-one"):
        nonlocal count
        count += 1
        payload = chat_payload("GROUP_MESSAGE_CREATE", message_id=f"host-config-{count}", timestamp=time.time(), text=text, sender=sender)
        if mention:
            payload["d"]["mentions"] = [{"id": GROUP_BOT, "is_you": True}]
        request = signed(payload, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
        response = await client.post(callback, content=request.raw, headers=dict(request.headers))
        assert response.status_code == 200 and response.json() == {"op": 12}
        event = await asyncio.wait_for(completed.get(), 5)
        bodies = []
        while not replies.empty():
            bodies.append(replies.get_nowait())
        assert event.unified_msg_origin == "webhook-fixture:GroupMessage:group-one"
        assert event.raw_data == payload and event.bot._source.message_id == payload["d"]["id"]
        assert manager.get_conf_info(event.unified_msg_origin)["id"] == profile
        assert owner.context.get_config(event.unified_msg_origin)["wake_prefix"] == ["#"]
        assert not event.get_extra("_session_isolated")
        return event, bodies

    try:
        await manager.ucr.update_routing_data({"webhook-fixture:*:*": profile, **previous_routes})
        await lifecycle.reload_pipeline_scheduler(profile)
        assert owner.context.get_config()["wake_prefix"] == ["/"]
        event, bodies = await receive("#sid")
        assert event.is_at_or_wake_command and event.get_message_str() == "sid"
        assert len(bodies) == 1 and "UMO: 「webhook-fixture:GroupMessage:group-one」" in bodies[0]["markdown"]["content"]
        assert "message_reference" not in bodies[0] and "qqbot-at-user" not in bodies[0]["markdown"]["content"]
        # Coverage moved: host_message_assembly::host_message_roundtrip configuration/context matrix -> test_host_message_compat.py; the real host routed #sid reply smoke remains above.
    finally:
        instance.session_isolated, instance.bot_id = previous_isolated, previous_bot
        await manager.ucr.update_routing_data(previous_routes)
        lifecycle.pipeline_scheduler_mapping.pop(profile, None)
        await manager.delete_conf(profile)
