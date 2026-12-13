"""JSON boundary for the thirteen registered group tools."""

from typing import Protocol

from astrbot.api.star import service_contract

from ..errors import V2Error
from ..group_tools import GroupToolContext, bound_group_reader
from ..help import menu_is_admin
from ..messaging.convert import ReplySource
from ..models import text_id
from .native import _arguments, _result

OWNER_SERVICE = "group-tools-owner"


@service_contract("qq-group-tools")
class QQGroupTools(Protocol):
    """Run one registered group tool for a signed group reply."""

    async def call(self, ref: dict, name: str, args: dict, options: dict | None = None) -> dict:
        """Return that tool's JSON. The binding service id must be group-tools-owner."""
        ...


class GroupToolsService:
    def __init__(self, runtime):
        self._runtime = runtime

    def _options(self, options):
        if options is None:
            return {}
        options = _arguments(options)
        if type(options) is not dict or options.keys() - {"unified_msg_origin"}:
            raise V2Error("invalid_params", "Options accept only unified_msg_origin.")
        return options

    async def call(self, ref: dict, name: str, args: dict, options: dict | None = None) -> dict:
        if type(ref) is not dict:
            raise V2Error("invalid_params", "An instance reference object is required.")
        ref = _arguments(ref)
        if type(ref) is not dict or "owner_token" not in ref:
            raise V2Error("stale_owner", "A live consumer binding is required.", status=409)
        binding = self._runtime.binding(ref)
        if binding.service_id != OWNER_SERVICE:
            raise V2Error("stale_owner", "Group tools require a group-tools-owner binding.", status=409)
        plugin_name = binding.metadata.name
        if (type(plugin_name) is not str or not plugin_name or len(plugin_name) > 256
                or any(ord(character) < 32 for character in plugin_name)):
            raise V2Error("stale_owner", "The group-tools binding has no consumer plugin.", status=409)
        client = self._runtime.client(ref)
        route, source, actor = client._route, client._source, client.qq._actor
        if (type(source) is not ReplySource or route is None or route.scene != "group"
                or source.route != route or source.generation != client.identity.generation
                or source.interaction_id is not None or type(actor) is not str
                or (route.user is not None and route.user != actor)):
            raise V2Error("tool_scope_unavailable", "A live QQ V2 group chat is required.", status=403)
        actor = text_id(actor)
        owner = self._runtime.owner
        instance = next((item for item in owner.instances
                         if item.identity == client.identity and item.client._state is client._state), None)
        if instance is None:
            raise V2Error("tool_scope_unavailable", "This event is not owned by a live platform instance.", status=403)
        instance.check_generation()
        if source.expires <= owner.messages.now():
            raise V2Error("tool_source_expired", "A historical event cannot initiate a new group tool call.", status=409)
        if type(args) is not dict:
            raise V2Error("invalid_params", "Tool arguments must be a JSON object.")
        args = _arguments(args)
        options = self._options(options)
        expected = str(route.public_session(client.identity.platform_id, sender=actor))
        if "unified_msg_origin" not in options:
            origin = expected
        else:
            origin = options["unified_msg_origin"]
            if type(origin) is not str or not origin or len(origin) > 2048 or any(ord(character) < 32 for character in origin):
                raise V2Error("invalid_params", "unified_msg_origin must be one session string.")
            if origin != expected:
                raise V2Error("identity_mismatch", "The session does not match the signed group source.", status=409)
        tools = getattr(owner, "group_tools", None)
        if tools is None:
            raise V2Error("service_stopped", "Group tools are not initialized.", status=503)
        ctx = GroupToolContext(
            bot=client, qq=client.qq, route=route, source=source, actor=actor, origin=origin,
            host_admin=menu_is_admin(owner.context.get_config(origin), actor), plugin_name=plugin_name,
            raw={"message_id": source.message_id, "event_id": source.event_id},
            group=route.target, read_group=bound_group_reader(client, route), service_call=True)
        return _result(await tools._run(ctx, name, args))
