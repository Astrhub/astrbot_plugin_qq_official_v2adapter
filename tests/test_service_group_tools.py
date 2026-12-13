"""Group-tool service rechecks the signed reply and reuses the event tool path."""

import inspect
import json
from types import SimpleNamespace
from typing import Protocol
from urllib.parse import urlsplit

import pytest
from astrbot.api.star import Star, service_contract
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

from v2 import PLUGIN_NAME
from v2.errors import V2Error
from v2.extensions.events import EventReplySource
from v2.group_tools import TOOL_NAMES, GroupTools
from v2.messaging.convert import ReplySource
from v2.models import SessionRoute
from v2.services import PluginServices
from v2.services.group_tools import OWNER_SERVICE, GroupToolsService, QQGroupTools
from v2.services.runtime import Runtime

pytest_plugins = ("test_sdk_group_tools",)


@service_contract(OWNER_SERVICE)
class OwnerBinding(Protocol):
    async def accept_binding(self, challenge: str, token: str) -> bool: ...


@service_contract("receiver")
class OtherBinding(Protocol):
    async def accept_binding(self, challenge: str, token: str) -> bool: ...


class Consumer:
    def __init__(self):
        self.pending = set()
        self.tokens = []

    async def accept_binding(self, challenge, token):
        if challenge not in self.pending:
            return False
        self.pending.remove(challenge)
        self.tokens.append(token)
        return True


def publish(runtime, contract, name):
    context = runtime.owner.context
    meta = StarMetadata(author="fixture", name=name, star_cls=Star(context))
    consumer = Consumer()
    with plugin_scope(meta.plugin_id), context.service._lifecycle(meta):
        context.service.provide((contract, consumer))
    meta.initialized = True
    context.get_all_stars().append(meta)
    return meta, consumer


async def bind(runtime, meta, consumer, service_id):
    consumer.pending.add("challenge")
    with plugin_scope("fixture/qq-provider"):
        assert await runtime.bind(meta.plugin_id, service_id, "challenge") is True
    return consumer.tokens[-1]


@pytest.fixture
async def group_api(tool_env):
    tool = tool_env
    stars = []
    config = {"admins_id": [], "plugin_set": ["*"], "disabled_plugins": []}
    seen = []

    def get_config(umo=None):
        seen.append(umo)
        return config

    context = SimpleNamespace(
        service=PluginServiceRegistry(), get_all_stars=lambda: stars, get_config=get_config,
        get_registered_star=lambda name: None)
    tool.owner.context = context
    tool.owner.group_tools = GroupTools(
        tool.owner, active=lambda name: tool.enabled[0] and name.startswith("qq_v2_"))
    runtime = Runtime(tool.owner)
    meta, consumer = publish(runtime, OwnerBinding, "group_consumer")
    token = await bind(runtime, meta, consumer, OWNER_SERVICE)
    other_meta, other = publish(runtime, OtherBinding, "other_consumer")
    other_token = await bind(runtime, other_meta, other, "receiver")
    service = GroupToolsService(runtime)

    def sign(event=None, *, route=None, source=None, actor=None, owner_token=token):
        if event is not None:
            route, source, actor = event.route, event.bot._source, event.get_sender_id()
        binding = runtime.binding({"owner_token": owner_token})
        return runtime.reference(tool.m.client.identity, route, source, actor, binding=binding)

    try:
        yield SimpleNamespace(
            tool=tool, service=service, runtime=runtime, token=token, other_token=other_token,
            meta=meta, config=config, seen=seen, sign=sign, event=tool.event)
    finally:
        pass


def posts(tool, suffix):
    return [row for row in tool.requests if row[0] == "POST" and row[3].endswith(suffix)]


def paths(tool, suffix):
    return [row[3] for row in tool.requests if row[3].endswith(suffix)]


def test_group_tools_contract_matches_the_provider_signature():
    declaration = vars(QQGroupTools)["call"]
    assert inspect.iscoroutinefunction(declaration) and declaration.__doc__
    assert inspect.signature(GroupToolsService.call) == inspect.signature(declaration)
    pairs = PluginServices(SimpleNamespace()).registrations()
    assert pairs[-1][0] is QQGroupTools and isinstance(pairs[-1][1], GroupToolsService)
    assert len(TOOL_NAMES) == 13


async def test_signed_group_reply_reads_and_writes_on_the_event_ledger(group_api):
    api = group_api
    event = api.event()
    ref = api.sign(event)
    assert await api.service.call(ref, "get_group", {}) == await api.tool.tools.call(event, "get_group")
    assert api.seen[-1] == event.unified_msg_origin
    api.config["admins_id"] = ["actor"]
    event.role = "admin"
    muted = await api.tool.tools.call(event, "mute_members", member_openids=["u"], duration_seconds=60)
    again = await api.service.call(ref, "mute_members", {"member_openids": ["u"], "duration_seconds": 60})
    assert again == muted and again["operation_id"].startswith("tool-")
    assert len(posts(api.tool, "restrict_chat_setting")) == 1
    assert await api.service.call(ref, "get_operation_status", {"operation_id": muted["operation_id"]}) == muted
    stranger = api.sign(api.event(sender="other"))
    with pytest.raises(V2Error) as alien:
        await api.service.call(stranger, "get_operation_status", {"operation_id": muted["operation_id"]})
    assert alien.value.code == "operation_not_found"


async def test_service_rejects_bad_source_owner_and_binding(group_api):
    api = group_api
    event = api.event()
    ref = api.sign(event)
    identity = event.bot.identity
    robot = identity.robot
    with pytest.raises(V2Error) as missing:
        await api.service.call({key: value for key, value in ref.items() if key != "owner_token"}, "get_group", {})
    assert missing.value.code == "stale_owner"
    with pytest.raises(V2Error) as wrong_service:
        await api.service.call(api.sign(event, owner_token=api.other_token), "get_group", {})
    assert wrong_service.value.code == "stale_owner"
    api.meta.initialized = False
    with pytest.raises(V2Error) as stale:
        await api.service.call(ref, "get_group", {})
    assert stale.value.code == "stale_owner"
    api.meta.initialized = True
    with pytest.raises(V2Error) as generation:
        await api.service.call(dict(ref, generation="stale"), "get_group", {})
    assert generation.value.code == "stale_generation"
    private = SessionRoute(robot, "c2c", "actor", None)
    private_source = ReplySource(private, identity.generation, "message", "event", None, None, api.tool.m.clock[0], api.tool.m.clock[0])
    with pytest.raises(V2Error) as scene:
        await api.service.call(api.sign(route=private, source=private_source, actor="actor"), "get_group", {})
    assert scene.value.code == "tool_scope_unavailable"
    interaction_route = SessionRoute(robot, "group", "g", None)
    interaction = EventReplySource(interaction_route, identity.generation, "event", "click", api.tool.m.clock[0], api.tool.m.clock[0])
    with pytest.raises(V2Error) as interaction_ref:
        await api.service.call(api.sign(route=interaction_route, source=interaction, actor="actor"), "get_group", {})
    assert interaction_ref.value.code == "tool_scope_unavailable"
    mismatched = SessionRoute(robot, "group", "g", "someone")
    mismatched_source = ReplySource(mismatched, identity.generation, "message", "event", None, None, api.tool.m.clock[0], api.tool.m.clock[0])
    with pytest.raises(V2Error) as actor:
        await api.service.call(api.sign(route=mismatched, source=mismatched_source, actor="actor"), "get_group", {})
    assert actor.value.code == "tool_scope_unavailable"
    bare = api.runtime.reference(identity)
    bare["owner_token"] = api.token
    with pytest.raises(V2Error) as unsourced:
        await api.service.call(bare, "get_group", {})
    assert unsourced.value.code == "tool_scope_unavailable"
    api.tool.m.clock[0] = event.bot._source.expires
    with pytest.raises(V2Error) as expired:
        await api.service.call(ref, "get_group", {})
    assert expired.value.code == "tool_source_expired"
    assert not paths(api.tool, "/info")


async def test_admin_and_session_gates_do_not_trust_the_caller(group_api):
    api = group_api
    event = api.event()
    ref = api.sign(event)
    before = len(api.tool.requests)
    with pytest.raises(V2Error) as strategies:
        await api.service.call(ref, "list_join_strategies", {"admin": True, "plugin_id": PLUGIN_NAME})
    assert strategies.value.code == "host_admin_required"
    with pytest.raises(V2Error) as mutes:
        await api.service.call(ref, "list_mutes", {})
    assert mutes.value.code == "group_admin_required"
    assert not paths(api.tool, "join_approval_strategy")
    assert not paths(api.tool, "restrict_chat_setting")
    assert paths(api.tool, "/members/actor")
    api.tool.roles[0] = "owner"
    with pytest.raises(V2Error) as still_robot:
        await api.service.call(ref, "list_join_strategies", {})
    assert still_robot.value.code == "host_admin_required"
    assert not paths(api.tool, "join_approval_strategy")
    api.config["admins_id"] = ["actor"]
    listed = await api.service.call(ref, "list_join_strategies", {})
    assert listed["strategies"][0]["strategy_id"] == "strategy"
    assert "other-secret-group" not in json.dumps(listed)
    api.config["disabled_plugins"] = ["group_consumer"]
    with pytest.raises(V2Error) as disabled:
        await api.service.call(ref, "get_group", {})
    assert disabled.value.code == "tool_disabled"
    api.config["disabled_plugins"] = [PLUGIN_NAME]
    assert (await api.service.call(ref, "get_group", {}))["name"] == "Group"
    api.config["disabled_plugins"] = []
    api.config["plugin_set"] = ["astrbot_plugin_qq_official_v2adapter"]
    with pytest.raises(V2Error) as outside:
        await api.service.call(ref, "get_group", {})
    assert outside.value.code == "tool_disabled"
    api.config["plugin_set"] = ["*"]
    with pytest.raises(V2Error) as extra:
        await api.service.call(dict(ref, plugin_id="fixture/group_consumer"), "get_group", {})
    assert extra.value.code == "invalid_ref"
    assert len(api.tool.requests) >= before


async def test_options_origin_must_match_the_signed_session(group_api):
    api = group_api
    event = api.event()
    ref = api.sign(event)
    expected = event.unified_msg_origin
    assert (await api.service.call(ref, "get_group", {}))["group_openid"] == "g"
    assert api.seen[-1] == expected
    assert (await api.service.call(ref, "get_group", {}, {"unified_msg_origin": expected}))["name"] == "Group"
    with pytest.raises(V2Error) as mismatch:
        await api.service.call(ref, "get_group", {}, {"unified_msg_origin": "platform:GroupMessage:other"})
    assert mismatch.value.code == "identity_mismatch"
    with pytest.raises(V2Error) as admin_option:
        await api.service.call(ref, "get_group", {}, {"admin": True})
    assert admin_option.value.code == "invalid_params"


async def test_arguments_names_and_results_stay_plain_json(group_api):
    api = group_api
    ref = api.sign(api.event())
    with pytest.raises(V2Error) as nan:
        await api.service.call(ref, "get_group", {"refresh": float("nan")})
    assert nan.value.code == "invalid_params"
    with pytest.raises(V2Error) as raw:
        await api.service.call(ref, "get_group", {"member": object()})
    assert raw.value.code == "invalid_params"
    with pytest.raises(V2Error) as listed:
        await api.service.call(ref, "get_group", ["get_group"])
    assert listed.value.code == "invalid_params"
    with pytest.raises(V2Error) as unknown:
        await api.service.call(ref, "delete_group", {})
    assert unknown.value.code == "tool_disabled"

    async def hidden(*args):
        return {"client": api.tool.m.client}

    api.tool.owner.group_tools._dispatch = hidden
    with pytest.raises(V2Error) as leaked:
        await api.service.call(ref, "get_group", {})
    assert leaked.value.code == "invalid_service_result"


async def test_repeated_rejected_unknown_and_partial_writes_do_not_replay(group_api):
    api = group_api
    api.config["admins_id"] = ["actor"]
    ref = api.sign(api.event())
    base = api.tool.m.http.request

    async def request(spec, *, before_send=None):
        if api.tool.mode[0] == "rejected" and spec.method == "POST":
            if before_send:
                before_send()
            parsed = urlsplit(spec.url)
            api.tool.requests.append((spec.method, parsed.scheme, parsed.hostname, parsed.path, parsed.query, spec.json_body))
            raise V2Error("qq_api_error", "fixture reject", phase="rejected", http_status=400, status=400)
        return await base(spec, before_send=before_send)

    api.tool.m.http.request = request
    api.tool.mode[0] = "rejected"
    rejected = await api.service.call(ref, "change_blacklist", {"op": "add", "member_openids": ["u"]})
    assert rejected["state"] == "rejected"
    assert await api.service.call(ref, "change_blacklist", {"op": "add", "member_openids": ["u"]}) == rejected
    assert len(posts(api.tool, "member_blacklist")) == 1
    api.tool.mode[0] = "partial"
    partial = await api.service.call(ref, "change_blacklist", {"op": "del", "member_openids": ["u"]})
    assert partial["state"] == "partial" and partial["blacklist_failed"] == ["u"]
    assert await api.service.call(ref, "change_blacklist", {"op": "del", "member_openids": ["u"]}) == partial
    assert len(posts(api.tool, "member_blacklist")) == 2
    api.tool.mode[0] = "unknown"
    unknown = await api.service.call(ref, "change_blacklist", {"op": "add", "member_openids": ["other"]})
    before = len(posts(api.tool, "member_blacklist"))
    assert unknown["state"] == "unknown"
    assert await api.service.call(ref, "change_blacklist", {"op": "add", "member_openids": ["other"]}) == unknown
    assert len(posts(api.tool, "member_blacklist")) == before


async def test_join_flag_is_one_shot_and_bound_to_the_signed_group_and_actor(group_api):
    api = group_api
    api.config["admins_id"] = ["actor", "other"]
    event = api.event()
    ref = api.sign(event)
    listed = await api.service.call(ref, "list_join_requests", {})
    flag = listed["list"][0]["flag"]
    approved = await api.service.call(ref, "approve_join_request", {"flag": flag, "approve": True})
    assert approved["state"] == "succeeded"
    assert await api.service.call(ref, "approve_join_request", {"flag": flag, "approve": True}) == approved
    assert len(paths(api.tool, "approval_join_request/u")) == 1
    stranger = api.sign(api.event(sender="other"))
    with pytest.raises(V2Error) as other_actor:
        await api.service.call(stranger, "approve_join_request", {"flag": flag, "approve": True})
    assert other_actor.value.code == "operation_conflict"
    route = SessionRoute(event.bot.identity.robot, "group", "other-group", None)
    now = api.tool.m.clock[0]
    source = ReplySource(route, event.bot.identity.generation, "other-message", "other-event", None, None, now, now)
    with pytest.raises(V2Error) as other_group:
        await api.service.call(api.sign(route=route, source=source, actor="actor"), "approve_join_request",
                               {"flag": flag, "approve": False})
    assert other_group.value.code == "request_flag_invalid"
    assert len(paths(api.tool, "approval_join_request/u")) == 1
