"""Assemble the four official AstrBot plugin services over one QQ runtime."""

from .events import EventService, QQEvents
from .native import NativeService, OneBotService
from .native_contract import QQNative, QQOneBot
from .runtime import Runtime
from .transfers import QQTransfers, TransferService


class PluginServices:
    def __init__(self, owner):
        self.runtime = Runtime(owner)
        self.events = EventService(self.runtime)
        self.transfers = TransferService(self.runtime)

    def registrations(self):
        return ((QQNative, NativeService(self.runtime)), (QQOneBot, OneBotService(self.runtime)),
                (QQEvents, self.events), (QQTransfers, self.transfers))

    def revoke_owner(self, star):
        self.runtime.revoke_owner(star)
        self.events.revoke_owner(star)
        self.transfers.revoke_owner(star)

    def revoke_instance(self, identity):
        self.events.revoke_instance(identity)
        self.transfers.revoke_instance(identity)
