"""Full host queue/pipeline and real local HTTP output, without invoking handlers directly."""
import asyncio
import copy
import importlib
import json
import time

from aiohttp import web
from support.payloads import chat_payload
from transport_assembly import MappedSession, signed, upstream

from v2 import PLUGIN_NAME


def wire_text(body):
    """Outbound text of one body, regardless of the default Markdown selection."""
    return body["markdown"]["content"] if "markdown" in body else body["content"]


async def messaging_roundtrip(lifecycle, client, headers, owner, instance, callback, monkeypatch):
    from extensions_assembly import ExtensionProbe, extension_roundtrip
    probe = ExtensionProbe()
    replies, completed = asyncio.Queue(), asyncio.Queue()
    sent = []
    panels, panel_requests = {}, []
    reject_next = []
    uncertain_writes = []
    async def upstream_handler(request):
        result = await probe.handle(request)
        if result is not None:
            return result
        if reject_next and request.method == "POST" and request.path.endswith("/messages"):
            assert request.headers["X-Union-Appid"] == "new-fixture-app"
            return web.json_response({"code": reject_next.pop(0)}, status=400)
        if request.path.startswith("/v2/panels"):
            assert request.headers["X-Union-Appid"] == "new-fixture-app"
            panel_requests.append((request.method, request.path))
            if request.method == "GET" and request.path == "/v2/panels":
                assert set(request.query) == {"scope", "limit"} and request.query["limit"] == "50"
                assert request.query["scope"] in {"group", "c2c", "channel", "dm"}
                return web.json_response({"records": [p for p in panels.values() if p["scope"] == request.query["scope"]], "is_end": True, "next_cursor": ""})
            if request.method == "GET":
                return web.json_response(panels[request.path.rsplit("/", 1)[-1]])
            if request.method == "PUT":
                panel = panels[request.path.rsplit("/", 1)[-1]]
                panel["panel"] = (await request.json())["panel"]
                panel["version"] += 1
                return web.json_response({"version": panel["version"]})
            if request.method == "DELETE":
                panels.pop(request.path.rsplit("/", 1)[-1])
                return web.json_response({})
            assert request.method == "POST" and request.path == "/v2/panels"
            data = await request.json()
            assert data["scope"] == "group" and data["target_type"] == "all" and len(data["panel"]["items"]) == 1
            panel_id = "assembly-panel" if panel_requests.count(("POST", "/v2/panels")) == 1 else "assembly-panel-2"
            panels[panel_id] = {**data, "panel_id": panel_id, "version": 1}
            return web.json_response({"panel_id": panel_id})
        if request.method == "GET" and request.path == "/v2/groups/group-one/info":
            assert request.headers["X-Union-Appid"] == "new-fixture-app"
            assert request.headers["Authorization"].startswith("QQBot ")
            return web.json_response({"group_openid": "group-one", "group_name": "Assembly Group", "group_member_num": 12})
        if request.method == "GET" and request.path == "/v2/users/user-one/info":
            assert request.headers["X-Union-Appid"] == "new-fixture-app"
            assert request.headers["Authorization"].startswith("QQBot ")
            return web.json_response({"username": "Assembly User", "avatar": "https://q.qlogo.cn/u", "allow_proactive_msg": True})
        assert request.method == "POST" and request.path in {"/v2/groups/group-one/messages", "/v2/users/user-one/messages"}
        assert request.headers["X-Union-Appid"] == "new-fixture-app"
        assert request.headers["Authorization"].startswith("QQBot ")
        body = await request.json()
        if body.get("content") == "service outcome unknown":
            uncertain_writes.append(body)
            return web.Response(status=503)
        sent.append(body)
        replies.put_nowait(body)
        return web.json_response({"id": "assembly-real-id-" + str(len(sent)), "timestamp": "2026-09-20T08:00:00+08:00", "ext_info": {"ref_idx": "REFIDX_assembly" + str(len(sent))}})
    module = importlib.import_module(f"data.plugins.{PLUGIN_NAME}.v2.event")
    original_cleanup = module.V2MessageEvent.cleanup_temporary_local_files
    def cleanup(event):
        original_cleanup(event)
        completed.put_nowait(event)
    monkeypatch.setattr(module.V2MessageEvent, "cleanup_temporary_local_files", cleanup)
    config = owner.context.get_config()
    config["wake_prefix"] = ["/"]
    config["admins_id"] = ["not-the-fixture-user"]
    config.save_config()
    instance.session_isolated = True
    dispatcher = asyncio.create_task(lifecycle.event_bus.dispatch(), name="assembly-real-event-bus")
    try:
        async with upstream(upstream_handler) as base:
            await instance.http.session.close()
            instance.http.session = None
            instance.http._factory = lambda: MappedSession(base)
            for number, text in enumerate(("v2menu system", "/provider")):
                payload = chat_payload(message_id="assembly-chat-" + str(number), timestamp=time.time(), text=text)
                request = signed(payload, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
                response = await client.post(callback, content=request.raw, headers=dict(request.headers))
                assert response.status_code == 200 and response.json() == {"op": 12}
                body = await asyncio.wait_for(replies.get(), 5)
                event = await asyncio.wait_for(completed.get(), 5)
                assert body["msg_id"] == payload["d"]["id"] and body["msg_seq"] == 1
                assert event._has_send_oper
                assert event.get_extra("qq_send_result")["message_id"] == "assembly-real-id-" + str(number + 1)
                assert event.raw_data == payload and event.route.user == "user-one"
                assert event.unified_msg_origin == "webhook-fixture:GroupMessage:user-one_group-one"
                assert event.message_obj.session_id == event.get_session_id() == "user-one_group-one"
                assert event.get_extra("_session_isolated") is False and event.role == "member"
                assert owner.messages.lookup(instance.identity.robot, "member_openid", "group:group-one", "user-one")["source_message_id"] == payload["d"]["id"]
                if number == 0:
                    assert "系统指令" in wire_text(body) and "首页" in wire_text(body)
                    assert any(h.handler_name == "menu" for h in event.get_extra("activated_handlers"))
                else:
                    assert "权限不足" in wire_text(body)
            from astrbot.core.message.components import Plain
            from astrbot.core.message.message_event_result import MessageChain
            await instance.send_by_session(event.session, MessageChain([Plain("explicit active send")]))
            active = await asyncio.wait_for(replies.get(), 2)
            assert wire_text(active) == "explicit active send" and "msg_id" not in active
            # Coverage moved: messaging_assembly::group_mention_roundtrip -> test_messaging_wakeup.py::test_structured_group_self_mention_wakes_host_and_matches_command and ::test_unconfirmed_group_mentions_and_nonliteral_is_you_do_not_wake_host.
            # Coverage moved: messaging_assembly::session_compat_roundtrip -> test_session_compat.py::test_public_event_umo_is_native_and_source_route_remains_private and ::test_bound_session_card_send_preserves_keyboard_without_chat_identity.
            await session_fallback_roundtrip(client, owner, instance, callback, replies, completed, reject_next)
            from host_message_assembly import host_message_roundtrip
            await host_message_roundtrip(lifecycle, client, owner, instance, callback, replies, completed)
            prefix = f"/api/v1/plugins/extensions/{PLUGIN_NAME}"
            boot = (await client.get(prefix + "/bootstrap", headers=headers)).json()
            view = (await client.get(prefix + "/config", params={"platform_id": instance.identity.platform_id}, headers=headers)).json()
            virtual_clock = [time.time()]
            monkeypatch.setattr(owner.panels, "clock", lambda: virtual_clock[0])
            body = {"csrf": boot["csrf"], "platform_id": instance.identity.platform_id, "fingerprint": view["fingerprint"], "scene": "group", "menu_only": True}
            response = await client.post(prefix + "/panels/plan", json=body, headers=headers)
            assert response.status_code == 200 and not panel_requests
            virtual_clock[0] += 2
            enable_body = {**body, "plan_fingerprint": response.json()["fingerprint"]}
            assert (await client.post(prefix + "/panels/enable", json=enable_body, headers=headers)).status_code == 400
            assert not panel_requests
            response = await client.post(prefix + "/panels/enable", json={**enable_body, "confirm": True}, headers=headers)
            assert response.status_code == 200, response.text
            assert response.json()["panel_id"] == "assembly-panel" and response.json()["state"] == "synced"
            assert panel_requests.count(("POST", "/v2/panels")) == 1
            previous_policy = instance.management.settings
            instance.management.settings = lambda: {"panel_writes": True}
            try:
                manual_panel = copy.deepcopy(panels["assembly-panel"]["panel"])
                manual_panel["remark"] = "assembly-manual"
                assert (await instance.client.qq.update_panel("assembly-panel", manual_panel, operation_id="assembly-override"))["version"] == 2
                assert not owner.panels.state(instance, "group")["enabled"]
                plan = (await client.post(prefix + "/panels/plan", json=body, headers=headers)).json()
                assert (await client.post(prefix + "/panels/enable", json={**body, "plan_fingerprint": plan["fingerprint"]}, headers=headers)).status_code == 400
                assert panel_requests.count(("PUT", "/v2/panels/assembly-panel")) == 1
                recovered = await client.post(prefix + "/panels/enable", json={**body, "plan_fingerprint": plan["fingerprint"], "confirm": True}, headers=headers)
                assert recovered.status_code == 200, recovered.text
                assert recovered.json()["previous"]["panel"]["remark"] == "assembly-manual"
                assert recovered.json()["panel_id"] == "assembly-panel"
                assert panel_requests.count(("PUT", "/v2/panels/assembly-panel")) == 1
                assert await instance.client.qq.delete_panel("assembly-panel", operation_id="assembly-delete") == {}
                assert "assembly-panel" not in panels and not owner.panels.state(instance, "group")["enabled"]
                plan = (await client.post(prefix + "/panels/plan", json=body, headers=headers)).json()
                assert panel_requests.count(("POST", "/v2/panels")) == 1
                recreated = await client.post(prefix + "/panels/enable", json={**body, "plan_fingerprint": plan["fingerprint"], "confirm": True}, headers=headers)
                assert recreated.status_code == 200, recreated.text
                assert recreated.json()["panel_id"] == "assembly-panel-2"
                assert panel_requests.count(("POST", "/v2/panels")) == 2
                blocked_export = (await client.get(prefix + "/panels/export", params={"platform_id": instance.identity.platform_id}, headers=headers)).json()
                assert not blocked_export["migratable"]
                assert "legacy_scope_enabled" in blocked_export["managed_panels"]["group"]["blockers"]
            finally:
                instance.management.settings = previous_policy
            stopped = await client.post(prefix + "/panels/disable", json={**body, "confirm": True}, headers=headers)
            assert stopped.status_code == 200 and not stopped.json()["enabled"] and len(panels) == 1
            exported = (await client.get(prefix + "/panels/export", params={"platform_id": instance.identity.platform_id}, headers=headers)).json()
            assert exported["migratable"] is True and exported["platform_id"] == instance.identity.platform_id
            assert exported["managed_panels"]["group"]["panel_id"] == "assembly-panel-2"
            assert exported["managed_panels"]["group"]["previous"] and exported["managed_panels"]["group"]["intent"]
            assert isinstance(exported["command_bindings"], dict)
            assert "new-fixture-secret" not in json.dumps(exported)
            await extension_roundtrip(lifecycle, client, headers, owner, instance, callback, base, replies, completed, probe, event, monkeypatch)
            from services_assembly import service_roundtrip
            await service_roundtrip(lifecycle, client, instance, callback, replies, completed, probe, uncertain_writes)
            assert not owner.delivery_slots.events
            assert instance.consumer.task and not instance.consumer.task.done()
            await asyncio.wait_for(asyncio.gather(*lifecycle.event_bus._pending_tasks), 5)

            diagnostic = (await client.get(prefix + "/config", params={"platform_id": instance.identity.platform_id}, headers=headers)).json()
            audit = diagnostic["extension_state"]
            assert audit["operations"] and audit["debug_log"]
            assert all("result" not in row for row in audit["operations"])
            assert all(set(row) <= {"op_id", "kind", "state", "updated", "attempts", "retry_count", "error"}
                       for row in audit["operations"])
            assert "versions" in diagnostic["runtime"] and diagnostic["runtime"]["versions"]["qq_v2_sdk"]
    finally:
        dispatcher.cancel()
        await asyncio.gather(dispatcher, return_exceptions=True)





async def session_fallback_roundtrip(client, owner, instance, callback, replies, completed, reject_next):
    """The real receive chain records the candidate; one 40034105 converts the session send."""
    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageChain

    payload = chat_payload("GROUP_MESSAGE_CREATE", message_id="assembly-fallback-chat", timestamp=time.time(), text="/v2menu")
    request = signed(payload, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
    response = await client.post(callback, content=request.raw, headers=dict(request.headers))
    assert response.status_code == 200 and response.json() == {"op": 12}
    event = await asyncio.wait_for(completed.get(), 5)
    menu_body = await asyncio.wait_for(replies.get(), 2)
    assert menu_body["msg_id"] == "assembly-fallback-chat" and menu_body["msg_seq"] == 1
    reject_next.append(40034105)
    umo = "webhook-fixture:GroupMessage:" + event.message_obj.session_id
    assert await owner.context.send_message(umo, MessageChain([Plain("assembly fallback")]))
    assert not reject_next, "the rejection was consumed by the active attempt"
    passive = await asyncio.wait_for(replies.get(), 2)
    assert passive["markdown"]["content"] == "assembly fallback"
    assert passive["msg_id"] == "assembly-fallback-chat" and passive["msg_seq"] == 2
    row = owner.messages.db.execute(
        "SELECT result FROM operations WHERE json_extract(result,'$.delivery.converted')='active_to_passive'").fetchone()
    assert row
    delivery = json.loads(row[0])["delivery"]
    assert delivery["source_origin"]["message_id"] == "assembly-fallback-chat"
    assert [(a["mode"], a["state"]) for a in delivery["attempts"]] == [("active", "rejected"), ("passive", "sent")]
    print("SESSION_FALLBACK: real webhook receive chain feeds the one-shot 40034105 passive conversion")
