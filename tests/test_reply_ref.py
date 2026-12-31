"""Ordinary chats sign a reply ref without changing qq_v2_ref."""

import copy
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.star.plugin_service import PluginServiceRegistry
from qq_v2_sdk import RawEnvelope, V2Error
from support.payloads import NOW, chat_payload
from support.runtime_fixtures import Instance, bind, publish

from v2 import PLATFORM_TYPE
from v2.client import V2Client
from v2.event import V2MessageEvent
from v2.extensions.events import EventReplySource
from v2.messaging.convert import ReplySource, convert_chat
from v2.messaging.source import mark_trusted
from v2.models import InstanceKey
from v2.services.runtime import Runtime


def hosted(config):
    identity = InstanceKey.from_config(config)
    chat = convert_chat(identity, RawEnvelope(chat_payload(), NOW))
    client = V2Client(identity)
    stars = []
    context = SimpleNamespace(service=PluginServiceRegistry(), get_all_stars=lambda: stars)
    runtime = Runtime(SimpleNamespace(context=context, instances={Instance(client)}, stopping=False))
    client._state.runtime = runtime
    meta = PlatformMetadata(PLATFORM_TYPE, "test", identity.platform_id)

    def event_for(message, ref=None):
        return V2MessageEvent(message, meta, client, chat.route, ref=ref)

    return SimpleNamespace(identity=identity, chat=chat, client=client, runtime=runtime, event_for=event_for)


def split_source(ref):
    signature, separator, payload = ref["source"].partition(".")
    assert separator
    return signature, payload, json.loads(payload)


async def test_real_reply_source_signs_a_separate_ref(config):
    host = hosted(config)
    chat, identity, runtime = host.chat, host.identity, host.runtime
    plain = runtime.reference(identity)
    supplied = host.event_for(chat.message, ref=plain)
    direct = host.event_for(chat.message)
    reply = supplied.get_extra("qq_v2_reply_ref")
    assert supplied.get_extra("qq_v2_ref") is plain
    assert set(plain) == {"platform_id", "generation"}
    assert direct.get_extra("qq_v2_ref") == plain and "source" not in direct.get_extra("qq_v2_ref")
    assert set(reply) == {"platform_id", "generation", "source"}
    assert all(type(value) is str for value in reply.values())
    _, _, payload = split_source(reply)
    assert payload["route"] == [chat.route.scene, chat.route.target, chat.route.user]
    assert payload["actor"] == chat.message.sender.user_id == "user-one"
    assert payload["message_id"] == chat.source.message_id == "msg-one"
    assert payload["ref_idx"] == chat.source.ref_idx == "REFIDX_msg-one"
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "reply")
    assert token not in reply["source"] and "owner_token" not in reply
    view = runtime.client({**json.loads(json.dumps(reply)), "owner_token": token})
    assert type(view._source) is ReplySource and view._source == chat.source
    assert view._route == chat.route and view.qq._actor == chat.message.sender.user_id
    plain_view = runtime.client({**direct.get_extra("qq_v2_ref"), "owner_token": token})
    assert plain_view._source is None and plain_view.qq._actor is None


async def test_reply_ref_rejects_tampered_fields_and_stale_owner(config):
    host = hosted(config)
    reply = host.event_for(host.chat.message).get_extra("qq_v2_reply_ref")
    meta, consumer = publish(host.runtime)
    token = await bind(host.runtime, meta, consumer, "reply")
    owned = {**reply, "owner_token": token}
    signature, payload, claims = split_source(reply)
    for key, value in (("route", ["c2c", "other", None]), ("actor", "other-user"),
                       ("message_id", "other-message"), ("ref_idx", "other-index")):
        forged = json.dumps({**claims, key: value}, separators=(",", ":"))
        with pytest.raises(V2Error) as tampered:
            host.runtime.client({**owned, "source": signature + "." + forged})
        assert tampered.value.code == "stale_source"
    flipped = ("0" if signature[0] != "0" else "1") + signature[1:]
    with pytest.raises(V2Error) as tampered:
        host.runtime.client({**owned, "source": flipped + "." + payload})
    assert tampered.value.code == "stale_source"
    with pytest.raises(V2Error) as other_platform:
        host.runtime.client({**owned, "platform_id": "other-platform"})
    assert other_platform.value.code == "stale_generation"
    with pytest.raises(V2Error) as old_generation:
        host.runtime.client({**owned, "generation": "old-generation"})
    assert old_generation.value.code == "stale_generation"
    with pytest.raises(V2Error) as stranger:
        host.runtime.client({**reply, "owner_token": "not-a-binding"})
    assert stranger.value.code == "stale_owner"
    meta.initialized = False
    with pytest.raises(V2Error) as stale:
        host.runtime.client(owned)
    assert stale.value.code == "stale_owner"


def test_missing_or_untyped_source_does_not_create_reply_ref(config):
    host = hosted(config)
    bare = copy.copy(host.chat.message)
    del bare.v2_source
    event = host.event_for(bare)
    assert event.bot._source is None and event.get_extra("qq_v2_reply_ref") is None
    assert "source" not in event.get_extra("qq_v2_ref")
    lookalike = copy.copy(host.chat.message)
    lookalike.v2_source = SimpleNamespace(route=host.chat.route, generation=host.identity.generation,
                                         message_id=host.chat.source.message_id, ref_idx=host.chat.source.ref_idx)
    event = host.event_for(lookalike)
    assert event.get_extra("qq_v2_reply_ref") is None and "source" not in event.get_extra("qq_v2_ref")


def test_event_reply_source_is_not_signed_as_chat_reply(config):
    host = hosted(config)
    message = copy.copy(host.chat.message)
    message.v2_source = mark_trusted(EventReplySource(host.chat.route, host.identity.generation, "dispatch", "click",
                                         host.chat.source.sent_at, host.chat.source.received_at))
    event = host.event_for(message)
    assert event.get_extra("qq_v2_reply_ref") is None
    ref = event.get_extra("qq_v2_ref")
    _, _, payload = split_source(ref)
    assert payload["interaction_id"] == "click" and "message_id" not in payload
    view = host.runtime.client(ref)
    assert type(view._source) is EventReplySource
    assert view._source.message_id is None and view._source.interaction_id == "click"


def test_mismatched_generation_does_not_sign_reply_ref(config):
    host = hosted(config)
    message = copy.copy(host.chat.message)
    message.v2_source = replace(host.chat.source, generation="old-generation")
    with pytest.raises(V2Error) as exc:
        host.event_for(message)
    assert exc.value.code == "stale_generation"
