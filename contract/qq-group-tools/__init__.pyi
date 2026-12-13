"""Run the thirteen registered QQ V2 group tools through one JSON call.

Require a live owner_token whose consumer binding service id is group-tools-owner.
platform_id and generation must name a current instance. source must be a signed
group ReplySource for that instance: current generation, the group route, a real
actor, and an unexpired chat source. An interaction source is rejected.

name is one of the existing group tools, not an arbitrary QQ path. args is a
plain JSON object. options accepts only unified_msg_origin. Omit it to use the
public session derived from the signed route and actor. When it is present, it
must equal that session and cannot replace source.

The result is plain JSON. The call does not return an event, client, database,
profile store, callback, token, or async generator. Host administrator state
and the session plugin gate come from the verified actor and the binding's
plugin name, never from caller-supplied plugin_id or admin flags.
"""

from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("qq-group-tools")
class QQGroupTools(Protocol):
    """Run one registered group tool for a signed group reply."""

    async def call(self, ref: dict, name: str, args: dict, options: dict | None = None) -> dict:
        """Return that tool's JSON. The binding service id must be group-tools-owner."""
        ...
