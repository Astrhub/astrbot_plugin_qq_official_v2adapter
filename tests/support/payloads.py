"""Shared messaging and control API payload helpers."""

import json
from datetime import UTC, datetime

import pytest
from qq_v2_sdk import RawEnvelope

from v2.messaging.convert import convert_chat
from v2.messaging.store import MessageStore
from v2.models import InstanceKey

NOW = 1800000000.0


def parse(response):
    return json.loads(bytes(response.body))


def chat_payload(event="GROUP_AT_MESSAGE_CREATE", *, message_id="msg-one", target="group-one", sender="user-one", text="/v2menu", timestamp=NOW):
    scene = {"C2C_MESSAGE_CREATE": "c2c", "DIRECT_MESSAGE_CREATE": "dm", "MESSAGE_CREATE": "channel", "AT_MESSAGE_CREATE": "channel"}.get(event, "group")
    field = {"group": "member_openid", "c2c": "user_openid", "channel": "id", "dm": "id"}[scene]
    data = {"id": message_id, "author": {field: sender, "username": "same-name"}, "content": text,
            "timestamp": datetime.fromtimestamp(timestamp, UTC).isoformat(), "message_type": 0}
    if scene == "group":
        data["group_openid"] = target
    elif scene in ("channel", "dm"):
        data.update(channel_id=target if scene == "channel" else "dm-channel", guild_id="guild-one" if scene == "channel" else target)
    if scene in ("c2c", "group"):
        data["message_scene"] = {"source": "default", "ext": [f"msg_idx=REFIDX_{message_id}", "auth_token=fixture-not-for-identity-db"]}
    return {"op": 0, "s": 12, "t": event, "id": "event-" + message_id, "d": data}


def observed(config, event="GROUP_AT_MESSAGE_CREATE", **kwargs):
    return convert_chat(InstanceKey.from_config(config), RawEnvelope(chat_payload(event, **kwargs), NOW))


@pytest.fixture
def clock():
    return [NOW]


@pytest.fixture
def state(tmp_path, clock):
    store = MessageStore(tmp_path / "messaging.sqlite3", clock=lambda: clock[0])
    yield store
    store.close()
