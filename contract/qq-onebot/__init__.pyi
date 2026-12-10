"""AstrBot service declarations for in-process QQ operations."""

from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("qq-onebot")
class QQOneBot(Protocol):
    """OneBot v11 OpenID projections; use QQNative for named official operations."""

    async def call_action(self, ref: dict, action: str, params: dict) -> dict | list:
        """Call a supported OneBot or _qq_ action without forwarding arbitrary native names."""
        ...
