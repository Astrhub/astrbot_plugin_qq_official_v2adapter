"""Group-scoped LLM tools with host session checks and durable operation ownership."""

import functools
import hashlib
from datetime import UTC, datetime
from types import SimpleNamespace

from astrbot.core.provider.register import llm_tools

from . import PLATFORM_TYPES, PLUGIN_NAME
from .errors import V2Error, unsupported
from .event import V2MessageEvent
from .extensions.management import timestamp
from .extensions.state import digest
from .models import text_id
from .onebot_profiles import official_member
from .profiles.store import key_of

READ_TOOLS = {"get_group", "get_member", "list_members", "find_known_members"}
GROUP_ADMIN_TOOLS = {"list_mutes", "mute_members", "kick_members", "list_blacklist", "change_blacklist",
                     "list_join_requests", "approve_join_request"}
ROBOT_ADMIN_TOOLS = {"list_join_strategies"}
TOOL_NAMES = READ_TOOLS | GROUP_ADMIN_TOOLS | ROBOT_ADMIN_TOOLS | {"get_operation_status"}
WRITES = {"mute_members", "kick_members", "change_blacklist", "approve_join_request"}


def bounded_members(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 20 or any(not isinstance(value, str) for value in values):
        raise V2Error("invalid_members", "Provide 1..20 explicit member OpenIDs.")
    names = [text_id(value) for value in values]
    if len(set(names)) != len(names):
        raise V2Error("invalid_members", "Duplicate member OpenIDs are not accepted.")
    return sorted(names)

def management_page(page, field, *, cursor=None, limit=100, now=None):
    if (not isinstance(page, dict) or not isinstance(page.get(field), list) or
            len(page[field]) > limit or not isinstance(page.get("next_cursor"), str) or
            len(page["next_cursor"]) > 2048 or cursor and page["next_cursor"] == cursor):
        raise V2Error("invalid_management_response", "QQ returned an incomplete management page.", status=502)
    for row in page[field]:
        if not isinstance(row, dict):
            raise V2Error("invalid_management_response", "QQ returned a malformed management record.", status=502)
        for name in (("member_openid", "join_request_id", "apply_at") if field == "list" else ("member_openid",)):
            try:
                text_id(row.get(name))
            except V2Error:
                raise V2Error("invalid_management_response", "QQ omitted a required management identity.", status=502) from None
        if field == "list" and row.get("apply_source") not in {"self_apply", "invited"}:
            raise V2Error("invalid_management_response", "QQ returned an invalid application source.", status=502)
        if field == "list" and row.get("auto_approved") is None and timestamp(row["apply_at"]) > now + 30:
            raise V2Error("invalid_management_response", "QQ returned an application timestamp in the future.", status=502)
        for name in ("username", "apply_at", "apply_source") if field == "list" else ("username", "banned_at"):
            if row.get(name) is not None and not isinstance(row[name], str):
                raise V2Error("invalid_management_response", "QQ returned an invalid management field.", status=502)
        if field == "users" and row.get("bot") is not None and type(row["bot"]) is not bool:
            raise V2Error("invalid_management_response", "QQ returned an invalid robot marker.", status=502)
    return page[field]


def compact_operation(row):
    result = {"operation_id": row["op_id"], "state": row["state"], "kind": row["kind"]}
    error = row.get("error") or {}
    if error:
        result["error"] = {key: error[key] for key in ("code", "phase", "business_code") if key in error}
        details = error.get("details") or {}
        for key in ("removed", "failed", "succeeded", "blacklist_failed"):
            if isinstance(details.get(key), list):
                result[key] = details[key][:20]
    safe = row.get("result") or {}
    if isinstance(safe, dict):
        for key in ("state", "removed", "user_ids"):
            if key in safe and (key == "state" or isinstance(safe[key], list)):
                result[key] = safe[key] if key == "state" else safe[key][:20]
    return result


class GroupToolContext:
    """Provider-owned inputs for one group tool call. Never part of the JSON contract."""

    def __init__(self, *, bot, qq, route, source, actor, origin, host_admin, plugin_name, raw, group, read_group, service_call=False):
        self.bot = bot
        self.qq = qq
        self.route = route
        self.source = source
        self.actor = actor
        self.origin = origin
        self.host_admin = host_admin
        self.plugin_name = plugin_name
        self.raw = raw
        self.group = group
        self._read_group = read_group
        self.service_call = service_call

    async def get_group(self):
        return await self._read_group()


def event_context(event, group, actor):
    source = event.bot._source
    raw = event.raw_data if isinstance(event.raw_data, dict) else {}
    return GroupToolContext(
        bot=event.bot, qq=event.qq, route=event.route, source=source, actor=actor,
        origin=event.unified_msg_origin, host_admin=event.is_admin(), plugin_name=PLUGIN_NAME,
        raw={"message_id": source.message_id, "event_id": source.event_id, "t": raw.get("t")},
        group=group, read_group=event.get_group)


def bound_group_reader(bot, route):
    view = SimpleNamespace(bot=bot, qq=bot.qq, route=route, raw_data={},
                           message_obj=SimpleNamespace(group_id=route.target, group=None))

    async def read_group():
        return await V2MessageEvent.get_group(view)

    return read_group


class GroupTools:
    def __init__(self, owner, *, active=None, session_allowed=None):
        self.owner = owner
        self._active = active or self._registered_tool_active
        self._session_allowed = session_allowed or self._session_plugin_enabled

    async def _session_plugin_enabled(self, umo, plugin_name):
        config = self.owner.context.get_config(umo)
        plugin = self.owner.context.get_registered_star(plugin_name)
        if plugin is not None and plugin.reserved:
            return True
        disabled = config.get("disabled_plugins", [])
        if isinstance(disabled, list) and plugin_name in disabled:
            return False
        allowed = config.get("plugin_set", ["*"])
        if isinstance(allowed, list) and "*" not in allowed and plugin_name not in allowed:
            return False
        return True

    def _registered_tool_active(self, name):
        module = type(self.owner).__module__
        return any(tool.name == name and tool.active and tool.handler_module_path == module
                   and isinstance(tool.handler, functools.partial) and tool.handler.args == (self.owner,)
                   for tool in llm_tools.func_list)

    async def _bound(self, event, name):
        if name not in TOOL_NAMES or self.owner.stopping or not self._active("qq_v2_" + name):
            raise V2Error("tool_disabled", "This group tool is not currently enabled.", status=403)
        if (type(event) is not V2MessageEvent or event.get_platform_name() not in PLATFORM_TYPES or
                event.route.scene != "group" or event.message_obj.group_id != event.route.target or
                event.raw_data.get("t") not in {"GROUP_AT_MESSAGE_CREATE", "GROUP_MESSAGE_CREATE"} or
                event.raw_data.get("derived_from_interaction") or event.bot._source is None or
                event.bot._source.route != event.route or event.bot._source.generation != event.bot.identity.generation or
                event.bot._source.message_id != event.message_obj.message_id):
            raise V2Error("tool_scope_unavailable", "A live QQ V2 group chat is required.", status=403)
        instance = next((item for item in self.owner.instances if item.identity == event.bot.identity and
                         item.client._state is event.bot._state), None)
        if instance is None:
            raise V2Error("tool_scope_unavailable", "This event is not owned by a live platform instance.", status=403)
        instance.check_generation()
        if event.bot._source.expires <= self.owner.messages.now():
            raise V2Error("tool_source_expired", "A historical event cannot initiate a new group tool call.", status=409)
        if not await self._session_allowed(event.unified_msg_origin, PLUGIN_NAME):
            raise V2Error("tool_disabled", "This plugin is disabled for the current session.", status=403)
        return event.route.target, text_id(event.get_sender_id())

    async def _authorize(self, ctx, name, group, actor):
        if name in ROBOT_ADMIN_TOOLS:
            if not ctx.host_admin:
                raise V2Error("host_admin_required", "Robot-wide strategies require an AstrBot administrator.", status=403)
        elif name in GROUP_ADMIN_TOOLS or name == "get_operation_status":
            if ctx.host_admin:
                return
            try:
                live = await ctx.qq.get_group_member_info(group, actor)
            except V2Error:
                raise V2Error("operator_verification_unavailable", "A current QQ group role could not be verified.", status=403) from None
            if live.get("member_role") not in {"owner", "admin"}:
                raise V2Error("group_admin_required", "Only a current group owner or administrator may manage this group.", status=403)
    def _operation_id(self, ctx, group, actor, name, logical):
        binding = [ctx.bot.identity.robot.appid, ctx.bot.identity.robot.environment, ctx.bot.identity.platform_id,
                   ctx.bot.identity.generation, ctx.source.message_id, ctx.source.event_id,
                   ctx.origin, group, actor, name, logical]
        return "tool-" + digest(binding)

    async def _write(self, ctx, name, group, actor, logical, frozen, execute, *, operation_id=None):
        op_id = operation_id or self._operation_id(ctx, group, actor, name, logical)
        state = self.owner.extension_state
        data = state.claim_tool(ctx.bot.identity.robot, op_id, ctx.bot.identity.platform_id, group,
                                actor, ctx.origin, name, frozen, logical=logical)
        try:
            previous = state.operation(ctx.bot.identity.robot, op_id)
        except V2Error as exc:
            if exc.code != "operation_not_found":
                raise
        else:
            return compact_operation(previous)
        try:
            await execute(op_id, data)
        except V2Error as original:
            try:
                return compact_operation(state.operation(ctx.bot.identity.robot, op_id))
            except V2Error as exc:
                if exc.code != "operation_not_found":
                    raise
                raise original
        return compact_operation(state.operation(ctx.bot.identity.robot, op_id))
    async def call(self, event, name, **args):
        """Execute only the explicitly registered group tool with event-bound authority."""
        group, actor = await self._bound(event, name)
        return await self._dispatch(event_context(event, group, actor), name, group, actor, args)

    async def _run(self, ctx, name, args):
        """Apply the session gate to a verified context, then use the event dispatch."""
        if name not in TOOL_NAMES or self.owner.stopping or (not ctx.service_call and not self._active("qq_v2_" + name)):
            raise V2Error("tool_disabled", "This group tool is not currently enabled.", status=403)
        if ctx.source.expires <= self.owner.messages.now():
            raise V2Error("tool_source_expired", "A historical event cannot initiate a new group tool call.", status=409)
        if not await self._session_allowed(ctx.origin, ctx.plugin_name):
            raise V2Error("tool_disabled", "This plugin is disabled for the current session.", status=403)
        return await self._dispatch(ctx, name, ctx.group, ctx.actor, args)

    async def _dispatch(self, ctx, name, group, actor, args):
        await self._authorize(ctx, name, group, actor)
        qq = ctx.qq
        if name == "get_group":
            info = await ctx.get_group()
            return {"group_openid": group, "name": info.group_name, "member_count": info.member_count,
                    "source": "official_query" if info.group_name is not None else "event"}
        if name == "get_member":
            user = text_id(args["member_openid"])
            refresh = args.get("refresh", False)
            if type(refresh) is not bool:
                raise V2Error("invalid_refresh", "refresh must be boolean.")
            return await ctx.bot.call_action("get_group_member_info", group_id=group, user_id=user, no_cache=refresh)
        if name == "list_members":
            cursor = args.get("cursor", "")
            page = await qq.get_group_member_list(group, cursor)
            return {"members": [official_member(group, member, source="official_page", current=False)
                                for member in page["members"]], "next_cursor": page["next_cursor"],
                    "pagination_done": page["next_cursor"] == "", "non_atomic": True}
        if name == "find_known_members":
            term = args["query"]
            if not isinstance(term, str) or not 1 <= len(term) <= 100:
                raise V2Error("invalid_query", "Supply a bounded name or OpenID fragment.")
            return self.owner.profiles.find_known_members(ctx.bot.identity.robot, group, term)
        if name == "list_mutes":
            data = await qq.get_group_restrict_chat_setting(group)
            members = data.get("members")
            if not isinstance(members, list):
                raise V2Error("invalid_management_response", "QQ did not supply member mute state.", status=502)
            return {"mode": (data.get("global_rule") or {}).get("mode"), "members": [
                {key: row.get(key) for key in ("member_openid", "username", "mute_expire_at")}
                for row in members[:100]], "truncated": len(members) > 100}
        if name == "list_blacklist":
            cursor = args.get("cursor")
            page = await qq.get_group_member_blacklist(group, cursor, args.get("limit", 20))
            users = management_page(page, "users", cursor=cursor)
            return {"users": [{key: row.get(key) for key in ("member_openid", "username", "banned_at", "bot")}
                              for row in users], "next_cursor": page["next_cursor"]}
        if name == "list_join_requests":
            cursor = args.get("cursor")
            page = await qq.get_group_join_requests(group, cursor, args.get("limit", 20))
            manager = ctx.bot._state.management
            rows = management_page(page, "list", cursor=cursor, limit=50, now=manager.store.now())
            return {"list": [{"member_openid": row["member_openid"], "username": row.get("username"),
                              "apply_at": row.get("apply_at"), "apply_source": row.get("apply_source"),
                              "flag": manager.observe_request(group, row, fresh_read=True)} for row in rows],
                    "next_cursor": page["next_cursor"]}
        if name == "list_join_strategies":
            page = await qq.get_join_approval_strategies(args.get("cursor"), args.get("limit", 20))
            return {"strategies": [{key: row.get(key) for key in ("strategy_id", "remark", "is_enable")}
                                   for row in page["strategies"]], "next_cursor": page["next_cursor"]}
        if name == "get_operation_status":
            op_id = text_id(args["operation_id"])
            kind = self.owner.extension_state.tool_owner(ctx.bot.identity.robot, op_id,
                ctx.bot.identity.platform_id, group, actor, ctx.origin)
            if kind in ROBOT_ADMIN_TOOLS and not ctx.host_admin:
                raise V2Error("host_admin_required", "Robot-wide tool status requires an AstrBot administrator.", status=403)
            try:
                return compact_operation(self.owner.extension_state.operation(ctx.bot.identity.robot, op_id))
            except V2Error as exc:
                if exc.code != "operation_not_found":
                    raise
                return {"operation_id": op_id, "state": "not_started", "kind": kind}
        if name in {"mute_members", "kick_members", "change_blacklist"}:
            users = bounded_members(args["member_openids"])
            if name == "mute_members":
                seconds = args["duration_seconds"]
                if type(seconds) is not int or not 0 <= seconds <= 30 * 86400:
                    raise V2Error("invalid_duration", "Group mute duration is 0..2592000 seconds.")
                expiry = datetime.fromtimestamp(self.owner.messages.now() + seconds, UTC).isoformat() if seconds else ""
                frozen = {"members": [{"op": "update" if seconds else "del", "member_openid": user,
                                       "mute_expire_at": expiry} for user in users]}
                async def execute(op_id, request):
                    await qq.set_group_restrict_chat_setting(group, request["members"], operation_id=op_id)
                return await self._write(ctx, name, group, actor, {"users": users, "duration_seconds": seconds}, frozen, execute)
            if name == "kick_members":
                blacklist = args.get("blacklist", False)
                if type(blacklist) is not bool:
                    raise V2Error("invalid_blacklist", "blacklist must be boolean.")
                if blacklist:
                    # QQ removed the removal-time blacklist field; the separate blacklist tool still applies.
                    raise unsupported("QQ no longer accepts a blacklist choice on group removal; call change_blacklist after the removal.")
                frozen = {"members": users}
                async def execute(op_id, request):
                    await qq.batch_remove_group_members(group, request["members"], operation_id=op_id)
                return await self._write(ctx, name, group, actor, frozen, frozen, execute)
            op = args["op"]
            if op not in ("add", "del"):
                raise V2Error("invalid_blacklist", "Choose add or del.")
            frozen = {"members": users, "op": op}
            async def execute(op_id, request):
                await qq.set_group_member_blacklist(group, request["op"], request["members"], operation_id=op_id)
            return await self._write(ctx, name, group, actor, frozen, frozen, execute)
        if name == "approve_join_request":
            flag = text_id(args["flag"])
            approve = args["approve"]
            reason = args.get("reason", "")
            blacklist = args.get("blacklist", False)
            if type(approve) is not bool or type(blacklist) is not bool or not isinstance(reason, str) or len(reason) > 200:
                raise V2Error("invalid_approval", "Provide explicit approval and bounded rejection options.")
            fingerprint = hashlib.sha256(flag.encode()).hexdigest()
            op_id = "approve-" + fingerprint
            frozen = {"flag_hash": fingerprint, "approve": approve, "reason": reason, "blacklist": blacklist}
            manager = ctx.bot._state.management
            row = manager.store.db.execute("SELECT target FROM join_flags WHERE robot=? AND flag_hash=?", (key_of(ctx.bot.identity.robot), fingerprint)).fetchone()
            if row is None or row["target"] != group:
                raise V2Error("request_flag_invalid", "A current group application flag is required.", status=404)
            async def execute(op_id, request):
                await manager.approve(flag, approve=request["approve"], reason=request["reason"], blacklist=request["blacklist"])
            return await self._write(ctx, name, group, actor, frozen, frozen, execute, operation_id=op_id)
        raise V2Error("invalid_tool", "No group tool is registered under this name.")
