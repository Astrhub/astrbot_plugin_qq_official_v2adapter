from types import SimpleNamespace

import pytest
from astrbot.core.platform.platform_metadata import PlatformMetadata
from qq_v2_sdk import RawEnvelope
from support.payloads import NOW, chat_payload

from v2 import PLATFORM_TYPE
from v2.adapter import V2Adapter
from v2.client import ClientState, V2Client
from v2.event import V2MessageEvent
from v2.messaging.convert import convert_chat
from v2.messaging.outbound import SendingCore
from v2.messaging.session_sources import SessionSourceIndex
from v2.services import PluginServices

READY_ID = "1234567890123456789"
GROUP_BOT = "0123456789ABCDEF0123456789ABCDEF"
GROUP_MEMBER = "FEDCBA9876543210FEDCBA9876543210"


def make_event(chat, client=None, platform=PLATFORM_TYPE):
    return V2MessageEvent(chat.message, PlatformMetadata(platform, "QQ V2", id=chat.identity.platform_id),
                          client or V2Client(chat.identity), chat.route)


@pytest.fixture
async def event_media(media):
    m = media
    state = ClientState(m.identity)
    sender = SendingCore(m.identity, m.http, m.store, is_online=lambda: True, ws_online=lambda: True, media=m.service)
    state.sender, state.http, state.extension_state = sender, m.http, m.state
    client = V2Client(m.identity, state=state)
    chat = convert_chat(m.identity, RawEnvelope(chat_payload("GROUP_MESSAGE_CREATE", target="group-one", timestamp=NOW), NOW))
    event = V2MessageEvent(chat.message, PlatformMetadata("qq_official_v2", "fixture", m.identity.platform_id), client, chat.route)
    try:
        yield SimpleNamespace(event=event, media=m, state=state, sender=sender)
    finally:
        await sender.close()


@pytest.fixture
def adapter(sending):
    instance = object.__new__(V2Adapter)
    instance.identity = sending.client.identity
    instance.client = sending.client
    instance.session_isolated = False
    instance.owner = SimpleNamespace(messages=sending.store, instances={instance}, stopping=False)
    instance.owner.plugin_services = PluginServices(instance.owner)
    instance.client._state.runtime = instance.owner.plugin_services.runtime
    instance.session_sources = SessionSourceIndex(sending.client.identity, capacity=sending.store.source_capacity)
    return instance
