"""AstrBot contracts for the QQ V2 provider's in-process services."""

from .v2.services.events import QQEvents
from .v2.services.extension import QQExtension
from .v2.services.group_tools import QQGroupTools
from .v2.services.native_contract import QQNative, QQOneBot
from .v2.services.transfers import QQTransfers

__all__ = ["QQNative", "QQOneBot", "QQEvents", "QQTransfers", "QQExtension", "QQGroupTools"]
