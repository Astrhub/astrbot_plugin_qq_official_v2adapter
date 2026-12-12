"""JSON command-catalog reads for the optional extension plugin."""

from typing import Protocol

from astrbot.api.star import service_contract
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType

from ..commands import collect_catalog
from ..errors import V2Error
from ..models import SCENES
from .native import _arguments, _result


@service_contract("qq-extension")
class QQExtension(Protocol):
    """Read the effective host command catalog for one bound QQ instance."""

    async def command_catalog(self, ref: dict, scene: str, options: dict | None = None) -> dict:
        """Return catalog nodes, permissions, parameter summaries and the catalog version."""
        ...


class ExtensionService:
    def __init__(self, runtime):
        self._runtime = runtime

    async def command_catalog(self, ref: dict, scene: str, options: dict | None = None) -> dict:
        if type(ref) is not dict:
            raise V2Error("invalid_params", "An instance reference object is required.")
        ref = _arguments(ref)
        if "owner_token" not in ref:
            raise V2Error("stale_owner", "A live consumer binding is required.", status=409)
        client = self._runtime.client(ref)
        if type(scene) is not str or scene not in SCENES:
            raise V2Error("invalid_scene", "Unknown scene.")
        # Normal chat refs omit source. A signed source still fixes the scene.
        if client._route is not None and client._route.scene != scene:
            raise V2Error("stale_source", "Scene does not match the event reference.", status=409)
        if options is None:
            options = {}
        else:
            options = _arguments(options)
        if type(options) is not dict or options.keys() - {"unified_msg_origin"}:
            raise V2Error("invalid_params", "Options accept only unified_msg_origin.")
        origin = options.get("unified_msg_origin")
        if origin is not None:
            if type(origin) is not str or not origin or len(origin) > 2048 or any(ord(c) < 32 for c in origin):
                raise V2Error("invalid_params", "unified_msg_origin must be one session string.")
            try:
                session = MessageSession.from_str(origin)
            except (ValueError, TypeError):
                raise V2Error("invalid_session", "unified_msg_origin is not a host session.") from None
            expected = MessageType.GROUP_MESSAGE if scene in {"group", "channel"} else MessageType.FRIEND_MESSAGE
            if session.platform_id != client.identity.platform_id or session.message_type is not expected:
                raise V2Error("identity_mismatch", "The session does not belong to this instance and scene.", status=409)
        config = self._runtime.owner.context.get_config(origin)
        return _result(collect_catalog(config, scene, context=self._runtime.owner.context))
