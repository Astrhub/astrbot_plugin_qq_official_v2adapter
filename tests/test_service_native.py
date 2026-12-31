"""Consumer-visible service behavior with the real SDK and isolated QQ fixtures."""
from dataclasses import replace

import base64
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.core.star.plugin_service import (
    PluginServiceRegistry,
    ServiceUnavailableError,
)
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope
from qq_v2_sdk import RequestSpec, V2Error
from qq_v2_sdk.api.groups import GroupReads
from qq_v2_sdk.transport.http import HTTPResult
from support.media_fixtures import sending_core

from v2.client import NativeView, V2Client
from v2.extensions.management import NATIVE_ACTIONS
from v2.extensions.state import ExtensionStore
from v2.messaging.history import HistoryStore
from v2.messaging.store import MessageStore
from v2.models import InstanceKey, RobotKey
from v2.services.native import NativeService, OneBotService, QQNative, QQOneBot

TARGET_PUBLIC = """
get_guild get_guild_roles create_guild_role update_guild_role delete_guild_role
create_guild_role_member delete_guild_role_member get_guild_member get_delete_member
get_guild_members get_guild_role_members get_voice_members get_channel get_channels
create_channel update_channel delete_channel get_channel_user_permissions
update_channel_user_permissions get_channel_role_permissions update_channel_role_permissions
get_message post_message recall_message post_keyboard_message on_interaction_result
patch_guild_message create_dms post_dms update_audio on_microphone off_microphone me
me_guilds get_ws_url mute_all cancel_mute_all mute_member mute_multi_member
cancel_mute_multi_member create_announce create_recommend_announce delete_announce
get_permissions post_permission_demand get_schedules get_schedule create_schedule
update_schedule delete_schedule put_reaction delete_reaction get_reaction_users
put_pin delete_pin get_pins get_threads get_thread_detail post_thread delete_thread
post_group_message post_c2c_message post_group_file post_c2c_file search_message_history
""".split()


class Runtime:
    def __init__(self, client, **source):
        self.bound = client
        self.ref = {"platform_id": client.identity.platform_id, "generation": client.identity.generation, **source}

    def list_instances(self):
        return [self.ref]

    def client(self, ref):
        if ref != self.ref:
            raise V2Error("stale_generation", "Reference no longer matches this instance.", status=409)
        self.bound.check()
        return self.bound


async def test_registry_exposes_only_contract_coroutines_and_revokes_held_methods():
    owner = StarMetadata(author="test", name="provider")
    runtime = Runtime(V2Client(InstanceKey("p", RobotKey("app"))))
    registry = PluginServiceRegistry()
    with plugin_scope(owner.plugin_id), registry._lifecycle(owner):
        registry.provide((QQNative, NativeService(runtime)), (QQOneBot, OneBotService(runtime)))

    native = await registry.require(owner.plugin_id, "qq-native", timeout=0)
    onebot = await registry.require(owner.plugin_id, "qq-onebot", timeout=0)
    names = {name for name in vars(QQNative) if not name.startswith("_")}
    assert set(TARGET_PUBLIC) | NATIVE_ACTIONS <= names
    for name in names:
        assert inspect.iscoroutinefunction(vars(QQNative)[name]), name
    for name in TARGET_PUBLIC:
        original = list(inspect.signature(getattr(NativeView, name)).parameters.values())[1:]
        public = list(inspect.signature(vars(QQNative)[name]).parameters.values())[2:]
        assert [(p.name, p.kind, p.default) for p in public] == [(p.name, p.kind, p.default) for p in original]
    for name in ("begin_upload", "send_streaming", "callback_button", "get_client", "with_options", "events"):
        assert not hasattr(native, name) and not hasattr(onebot, name)
    assert not hasattr(onebot, "get_guild") and not hasattr(native, "call_action")
    refs = await native.list_instances()
    assert refs == [runtime.ref]
    url = native.avatar_url
    assert (await url(refs[0], "001")).endswith("/app/001/100")
    refs[0]["generation"] = "previous"
    with pytest.raises(V2Error) as stale:
        await url(refs[0], "001")
    assert stale.value.code == "stale_generation"
    assert (await onebot.call_action(runtime.ref, "get_status", {}))["generation"] == runtime.ref["generation"]
    registry._remove(owner)
    with pytest.raises(ServiceUnavailableError):
        await url(runtime.ref, "001")


async def test_named_management_alias_and_onebot_projection_share_the_write_gate(management):
    client = V2Client(management.http.identity)
    client._state.http, client._state.management = management.http, management.service
    runtime = Runtime(client)
    native, onebot = NativeService(runtime), OneBotService(runtime)
    direct = await native.get_group_info(runtime.ref, group_openid="g")
    assert await native.group_info(runtime.ref, group="g") == direct
    projected = await onebot.call_action(runtime.ref, "get_group_info", {"group_id": "g"})
    assert "group_id" not in direct and direct["group_openid"] == projected["group_id"]
    assert direct["group_member_num"] == projected["member_count"] == 2
    assert "group_openid" not in projected
    assert [call[0] for call in management.calls] == ["GET"] * 3


async def test_page_alias_keeps_opaque_cursor_and_fetches_only_one_page(management):
    client = V2Client(management.http.identity)
    client._state.reads = GroupReads(client.identity, management.http, RequestSpec)
    runtime = Runtime(client)
    service = NativeService(runtime)
    first = await service.iter_group_members(runtime.ref, "g")
    assert first["next_cursor"] == "opaque &+" and len(management.calls) == 1
    second = await service.iter_group_members(runtime.ref, "g", cursor=first["next_cursor"])
    assert second["next_cursor"] == "" and [row["member_openid"] for row in second["members"]] == ["v"]
    assert management.calls[1][2] == {"cursor": "opaque &+"} and len(management.calls) == 2


async def test_guild_role_page_uses_the_iterator_limit_and_explicit_start_index():
    client = V2Client(InstanceKey("p", RobotKey("a")))
    page = {"data": [{"user": {"id": "001"}}], "next": "opaque"}
    request = AsyncMock(return_value=HTTPResult(page, 200, None))
    client._state.http = SimpleNamespace(request=request)
    runtime = Runtime(client)
    native = NativeService(runtime)
    assert await native.iter_guild_role_members(runtime.ref, "guild", "role", start_index="00") == page
    spec = request.await_args.args[0]
    assert spec.path == "/guilds/guild/roles/role/members" and spec.params == {"limit": 400, "start_index": "00"}
    assert request.await_count == 1


async def test_read_request_returns_only_http_result_data_and_refuses_other_environments(management):
    client = V2Client(management.http.identity)
    client._state.http = management.http
    runtime = Runtime(client)
    service = NativeService(runtime)
    for spec in (
        {"method": "DELETE", "path": "/groups/g"}, {"method": "GET", "path": "//elsewhere.invalid"},
        {"method": "HEAD", "path": "/gateway", "environment": "sandbox"},
        {"method": "GET", "path": "/gateway", "headers": {}}, {"method": "GET", "path": "/", "multipart": {}},
    ):
        with pytest.raises(V2Error):
            await service.request(runtime.ref, spec)
    assert not management.calls
    result = await service.request(runtime.ref, {"method": "GET", "path": "/users/@me"})
    assert result == {"data": {"id": "actual-bot-id", "username": "actual-bot-name", "bot": True},
                      "status": 200, "phase": "response_received", "trace_id": None}
    client._state.http = SimpleNamespace(request=AsyncMock(return_value=HTTPResult(None, 204, "trace")))
    head = await service.request(runtime.ref, {"method": "HEAD", "path": "/users/@me"})
    assert head == {"data": None, "status": 204, "phase": "response_received", "trace_id": "trace"}
    assert client._state.http.request.await_args.args[0].method == "HEAD"


@pytest.mark.parametrize(("action", "params", "code"), [
    ("get_client", {}, "unsupported"), ("begin_upload", {}, "unsupported"),
    ("put_part", {}, "unsupported"), ("get_message", {}, "unsupported"),
    ("request", {"spec": {}}, "unsupported"), ("_check", {}, "unsupported"),
    ("send_streaming", {}, "unsupported"), ("get_friend_list", {}, "unsupported"),
    ("get_group_info", {"guard": None}, "invalid_params"),
    ("set_group_ban", {"guard": False}, "invalid_params"),
    ("get_login_info", {"action": "begin_upload"}, "invalid_params"),
    ("send_msg", {"message": {"nested": object()}}, "invalid_params"),
    ("get_status", {1: "x"}, "invalid_params"), ("get_status", [], "invalid_params"),
])
async def test_onebot_rejects_unknown_methods_and_parameters_before_dispatch(action, params, code):
    client = V2Client(InstanceKey("p", RobotKey("a")))
    client.call_action = AsyncMock()
    runtime = Runtime(client)
    with pytest.raises(V2Error) as error:
        await OneBotService(runtime).call_action(runtime.ref, action, params)
    assert error.value.code == code
    client.call_action.assert_not_called()


async def test_native_search_message_history_returns_real_ids_and_binds_group_route(sending, tmp_path):
    chat, client = sending.observe()
    history = HistoryStore(tmp_path / "history.sqlite3", clock=lambda: chat.source.received_at)
    assert history.record(chat) is True
    client._state.history = history
    calls = []
    original_backfill = history.backfill_search

    def backfill(**kwargs):
        calls.append(kwargs)
        return original_backfill(**kwargs)

    history.backfill_search = backfill
    try:
        runtime = Runtime(client, source=chat.source.message_id)
        service = NativeService(runtime)

        result = await service.search_message_history(runtime.ref, "group-one", query="/v2menu")

        assert calls == [{"owner": client.identity.settings_key, "scene": "group", "target": "group-one"}]
        assert result["messages"] == [{
            "message_id": "msg-one",
            "sender_openid": "user-one",
            "sent_at": chat.source.sent_at,
            "text": "/v2menu",
        }]
        with pytest.raises(V2Error) as mismatch:
            await service.search_message_history(runtime.ref, "other-group")
        assert mismatch.value.code == "route_mismatch"
        unbound = V2Client(client.identity, state=client._state, route=chat.route)
        with pytest.raises(V2Error) as missing_source:
            await NativeService(Runtime(unbound)).search_message_history(
                Runtime(unbound).ref, "group-one")
        assert missing_source.value.code == "route_mismatch"
        forged = V2Client(client.identity, state=client._state).bind(
            chat.route, source=replace(chat.source, trusted=False))
        with pytest.raises(V2Error) as forged_source:
            await NativeService(Runtime(forged)).search_message_history(
                Runtime(forged).ref, "group-one")
        assert forged_source.value.code == "route_mismatch"
    finally:
        history.close()


async def test_source_and_unknown_outcomes_use_the_shared_delivery_ledger(sending):
    chat, client = sending.observe()
    runtime = Runtime(client, source=chat.source.message_id)
    native, onebot = NativeService(runtime), OneBotService(runtime)
    receipt = await onebot.call_action(runtime.ref, "send_group_msg", {"group_id": "group-one", "message": "first"})
    assert (await native.send_status(runtime.ref, receipt["operation_id"]))["state"] == "sent"
    sending.modes.append("500")
    with pytest.raises(V2Error) as error:
        await native.send(runtime.ref, "group", "group-one", "once", operation_id="keep-unknown")
    failure = error.value
    assert (failure.business_code, failure.http_status, failure.phase, failure.operation_id) == (
        50055001, 500, "result_unknown", "keep-unknown")
    record = await onebot.call_action(runtime.ref, "_qq_get_send_status", {"operation_id": "keep-unknown"})
    assert record["state"] == "unknown" and record["error"]["details"] == failure.details
    with pytest.raises(V2Error) as duplicate:
        await native.send(runtime.ref, "group", "group-one", "once", operation_id="keep-unknown")
    assert duplicate.value.code == "send_result_unknown"
    assert [body["msg_seq"] for _, body in sending.calls] == [1, 2]
    assert all(body["msg_id"] == chat.source.message_id for _, body in sending.calls)


async def test_plain_json_image_keeps_its_url_through_the_shared_media_path(media):
    core, chat = sending_core(media)
    client = V2Client(media.identity)
    client._state.sender = core
    runtime = Runtime(client.bind(chat.route, source=chat.source))
    service = NativeService(runtime)
    url = "https://media.invalid/image?a=1&b=two%2Bthree"
    image = {"type": "image", "data": {"url": url}}
    try:
        await service.send(runtime.ref, "group", chat.route.target, image)
        assert media.calls[0][1]["url"] == url and media.calls[1][1]["msg_id"] == chat.source.message_id
        assert image["data"] == {"url": url} and not media.puts
    finally:
        await core.close()


@pytest.mark.parametrize("entry", ["native", "onebot"])
async def test_markdown_url_uses_the_instance_material_setting(media, entry):
    core, chat = sending_core(media)
    snippet = "![image #30px #20px](qqbot-media://image/v1/test)"
    core.materials = SimpleNamespace(snippet=AsyncMock(return_value=snippet))
    client = V2Client(media.identity)
    client._state.sender = core
    runtime = Runtime(client.bind(chat.route, source=chat.source))
    target = chat.route.target
    url = "https://media.invalid/image?a=1&b=two%2Bthree"

    async def send():
        if entry == "native":
            parts = [{"type": "text", "data": {"text": "caption"}}, {"type": "image", "data": {"url": url}}]
            return await NativeService(runtime).send(runtime.ref, "group", target, parts, markdown=True)
        return await OneBotService(runtime).call_action(runtime.ref, "send_group_msg", {
            "group_id": target, "message": f"[CQ:markdown,content=caption][CQ:image,file={url}]",
        })

    try:
        with pytest.raises(V2Error) as off:
            await send()
        assert off.value.code == "unsupported" and not media.calls
        core.materials.snippet.assert_not_called()
        core.materials_enabled = True
        result = await send()
        assert result["message_id"] == "actual-media-message"
        assert media.calls == [(f"/v2/groups/{target}/messages", {"msg_type": 2, "msg_seq": 1,
                                "msg_id": chat.source.message_id, "markdown": {"content": "caption" + snippet}})]
        assert core.materials.snippet.await_count == 1 and core.materials.snippet.await_args.args[0].value == url
    finally:
        await core.close()


async def test_direct_file_accepts_bounded_base64_and_preserves_the_official_receipt(media):
    client = V2Client(media.identity)
    core, chat = sending_core(media)
    client._state.http, client._state.extension_state, client._state.sender = media.http, media.state, core
    runtime = Runtime(client)
    send = NativeService(runtime).post_group_file
    target = chat.route.target
    fields = {"file_name": "text.bin", "operation_id": "upload-once"}
    try:
        for data in ("", "not!base64", b"binary", "A" * (4 * ((5 * 1024 * 1024 + 2) // 3))):
            with pytest.raises(V2Error):
                await send(runtime.ref, target, 4, file_data=data, **fields)
        assert not media.calls
        encoded = base64.b64encode(b"\x00test\xff").decode("ascii")
        receipt = await send(runtime.ref, target, 4, file_data=encoded, **fields)
        assert media.calls == [(f"/v2/groups/{target}/files", {"file_type": 4, "srv_send_msg": False,
                                                                "file_name": "text.bin", "file_data": encoded})]
        assert receipt["file_info"] == "actual-file-receipt" and receipt["ttl"] == 5
    finally:
        await core.close()


async def test_profile_reads_use_the_owned_view_and_detach_returned_json():
    client = V2Client(InstanceKey("p", RobotKey("a")))
    owner = object()
    client.qq = client.qq.with_options(owner=owner)
    cached = {"user_id": "001", "fields": {"nickname": "Alice"}}
    client._state.profiles = SimpleNamespace(get_member=AsyncMock(return_value=cached), cached_roster=lambda group: None)
    runtime = Runtime(client)
    service = NativeService(runtime)
    data = await service.profiles_get_member(runtime.ref, "g", "001", mode="cache_only")
    assert data == cached
    data["fields"]["nickname"] = "changed"
    assert cached["fields"]["nickname"] == "Alice"
    assert client._state.profiles.get_member.await_args.kwargs["mode"] == "cache_only"
    assert await service.profiles_cached_roster(runtime.ref, "g") is None
    client._state.revoke_owner(owner)
    with pytest.raises(V2Error) as revoked:
        await service.profiles_cached_roster(runtime.ref, "g")
    assert revoked.value.code == "stale_owner"


async def test_live_objects_and_nonfinite_numbers_cannot_cross_either_service():
    client = V2Client(InstanceKey("p", RobotKey("a")))
    client.qq.create_channel = AsyncMock(return_value={"id": "001"})
    runtime = Runtime(client)
    native = NativeService(runtime)
    for fields in ({"position": float("nan")}, {"guard": False}, {"private_user_ids": [object()]}):
        with pytest.raises(V2Error) as error:
            await native.create_channel(runtime.ref, "g", "name", 0, 0, **fields)
        assert error.value.code == "invalid_params"
    client.qq.create_channel.assert_not_called()
    assert await native.create_channel(runtime.ref, "g", "name", 0, 0, position=0) == {"id": "001"}
    assert client.qq.create_channel.await_args.kwargs["position"] == 0
    client.qq.me = AsyncMock(return_value={"nested": [client]})
    client.call_action = AsyncMock(return_value={"bad": float("inf")})
    with pytest.raises(V2Error) as bad_native:
        await native.me(runtime.ref)
    with pytest.raises(V2Error) as bad_onebot:
        await OneBotService(runtime).call_action(runtime.ref, "get_login_info", {})
    assert bad_native.value.code == bad_onebot.value.code == "invalid_service_result"


async def test_native_group_apis_and_extension_ledger_stay_available_without_adapter_llm_tools(tmp_path):
    required = {
        "group_info",
        "group_member",
        "get_group_member_list",
        "group_mutes",
        "set_group_restrict_chat_setting",
        "group_kick",
        "batch_remove_group_members",
        "get_group_member_blacklist",
        "set_group_member_blacklist",
        "get_group_join_requests",
        "approve_group_join_request",
        "get_join_approval_strategies",
        "extension_status",
        "capabilities",
    }
    assert required <= set(vars(QQNative))
    assert all(callable(getattr(NativeService, name, None)) for name in required)

    path = tmp_path / "messages.sqlite3"
    robot = RobotKey("app")
    messages = MessageStore(path)
    extension = ExtensionStore(messages)
    try:
        extension.begin(robot, "kept-unknown", "group_kick", "group:g/member:u")
        with messages.transaction():
            messages.db.execute("UPDATE extension_ops SET state='unknown' WHERE op_id='kept-unknown'")
        extension.claim_tool(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g", "mute_members", {"members": ["u"]})
        assert extension.tool_owner(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g") == "mute_members"
    finally:
        await extension.close()
        messages.close()

    reopened = MessageStore(path)
    restored = ExtensionStore(reopened)
    try:
        assert restored.operation(robot, "kept-unknown")["state"] == "unknown"
        assert restored.tool_owner(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g") == "mute_members"
    finally:
        await restored.close()
        reopened.close()
