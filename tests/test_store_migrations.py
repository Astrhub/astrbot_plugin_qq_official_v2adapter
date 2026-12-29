"""Schema upgrades, operation alias fences and explicit sequence reservations."""

import copy
import json
import asyncio
import sqlite3

from qq_v2_sdk import RawEnvelope
from support.payloads import NOW, chat_payload
from v2.messaging.convert import convert_chat
from v2.models import InstanceKey
from v2.settings import DEFAULTS, SETTINGS_SCHEMA_VERSION, SettingsStore
import pytest
from qq_v2_sdk import V2Error

from v2.extensions.state import EXTENSION_SCHEMA_VERSION, ExtensionStore
from v2.messaging.store import MESSAGE_SCHEMA_VERSION, MessageStore, robot_key
from v2.models import RobotKey, SessionRoute
from v2.profiles.store import ProfileStore

def test_message_schema_upgrade_keeps_unknown_and_legacy_profile(tmp_path):
    path = tmp_path / "messages.sqlite3"
    robot = RobotKey("app")
    first = MessageStore(path)
    try:
        first.db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (robot_key(robot), "unknown", "group", "g", None, "digest", None,
                          "unknown", 1, 1, None, None))
        first.db.execute("INSERT INTO identities VALUES(?,?,?,?,?,?,?,?)",
                         (robot_key(robot), "member_openid", "group:g", "001",
                          '{"user_id":"001","nickname":"historical"}', 1, 100, "msg"))
        first.db.commit()
    finally:
        first.close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE sdk_bindings")
    db.execute("DROP TABLE sdk_sequences")
    db.execute("PRAGMA user_version=2")
    db.commit()
    db.close()
    upgraded = MessageStore(path)
    profiles = ProfileStore(tmp_path / "profiles.sqlite3")
    try:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == MESSAGE_SCHEMA_VERSION
        assert upgraded.operation(robot, "unknown")["state"] == "unknown"
        assert profiles.migrate_identities(upgraded) == 1
        assert profiles.get_member(robot, "group", "g", "001")["fields"]["nickname"]["value"] == "historical"
        assert profiles.get_member(robot, "group", "g", "001")["membership"] == "unknown"
        assert upgraded.db.execute("SELECT count(*) FROM identities").fetchone()[0] == 1
    finally:
        profiles.close()
        upgraded.close()
    db = sqlite3.connect(path)
    db.execute(f"PRAGMA user_version={MESSAGE_SCHEMA_VERSION + 1}")
    db.commit()
    db.close()
    with pytest.raises(V2Error) as error:
        MessageStore(path)
    assert error.value.code == "message_state_corrupt"

def test_v3_source_schema_adds_event_id_without_erasing_pending_operations(tmp_path):
    path = tmp_path / "v3.sqlite3"
    robot = RobotKey("app")
    first = MessageStore(path)
    try:
        with first.transaction():
            first.db.execute("INSERT INTO sources(robot,scene,target,message_id,started,received,expires) VALUES(?,?,?,?,?,?,?)",
                             (robot_key(robot), "group", "g", "incoming", 1, 1, 9999999999))
            first.db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             (robot_key(robot), "pending", "group", "g", "incoming", "digest", 1,
                              "unknown", 1, 1, None, None))
    finally:
        first.close()
    db = sqlite3.connect(path)
    try:
        db.execute("DROP INDEX source_event_id")
        db.execute("ALTER TABLE sources DROP COLUMN event_id")
        db.execute("PRAGMA user_version=3")
        db.commit()
    finally:
        db.close()
    upgraded = MessageStore(path)
    try:
        assert upgraded.db.execute("PRAGMA user_version").fetchone()[0] == MESSAGE_SCHEMA_VERSION
        assert upgraded.db.execute("SELECT event_id FROM sources WHERE message_id='incoming'").fetchone()[0] is None
        assert upgraded.operation(robot, "pending")["state"] == "unknown"
    finally:
        upgraded.close()

async def test_extension_v3_to_v4_adds_owned_tool_operations_without_erasing_unknown(tmp_path):
    path = tmp_path / "messages.sqlite3"
    robot = RobotKey("app")
    messages = MessageStore(path)
    extension = ExtensionStore(messages)
    try:
        extension.begin(robot, "legacy-unknown", "group_mute", "group:g/member:u")
        with messages.transaction():
            messages.db.execute("UPDATE extension_ops SET state='unknown' WHERE op_id='legacy-unknown'")
        assert messages.db.execute("SELECT version FROM extension_schema").fetchone()[0] == EXTENSION_SCHEMA_VERSION
    finally:
        await extension.close()
        messages.close()
    db = sqlite3.connect(path)
    db.execute("DROP TABLE tool_ops")
    db.execute("UPDATE extension_schema SET version=3")
    db.commit()
    db.close()
    reopened = MessageStore(path)
    upgraded = ExtensionStore(reopened)
    try:
        assert reopened.db.execute("PRAGMA user_version").fetchone()[0] == MESSAGE_SCHEMA_VERSION
        assert reopened.db.execute("SELECT version FROM extension_schema").fetchone()[0] == EXTENSION_SCHEMA_VERSION
        assert upgraded.operation(robot, "legacy-unknown")["state"] == "unknown"
        upgraded.claim_tool(robot, "tool-operation", "p", "g", "actor", "p:GroupMessage:g", "mute_members", {"members": ["u"]})
        assert upgraded.tool_owner(robot, "tool-operation", "p", "g", "actor", "p:GroupMessage:g") == "mute_members"
    finally:
        await upgraded.close()
        reopened.close()
    db = sqlite3.connect(path)
    db.execute(f"UPDATE extension_schema SET version={EXTENSION_SCHEMA_VERSION + 1}")
    db.commit()
    db.close()
    check = MessageStore(path)
    try:
        with pytest.raises(V2Error) as future:
            ExtensionStore(check)
        assert future.value.code == "extension_state_corrupt"
    finally:
        check.close()




def test_cross_lane_binding_and_sequence_collision(tmp_path):
    robot = RobotKey("app")
    route = SessionRoute(robot, "group", "g")
    messages = MessageStore(tmp_path / "messages.sqlite3")
    extension = ExtensionStore(messages)
    try:
        with messages.transaction():
            messages._bind_operation(robot, "op1", "send", "abc")
        with pytest.raises(V2Error) as exc:
            extension.begin(robot, "op1", "group_kick", "xyz")
        assert exc.value.code == "operation_conflict"
        assert messages.claim_sequence(route, "message", "source", "op2", 2, lane="extension", binding="same") == 2
        assert messages.claim_sequence(route, "message", "source", "op2", 2, lane="extension", binding="same") == 2
        assert messages.claim_sequence(route, "event", "preclaim-source", "preclaim", 1, lane="send", binding="preclaim") == 1
        reserved = messages.reserve(route, None, "preclaim", "preclaim")
        assert reserved["state"] == "reserved"
        with pytest.raises(V2Error, match="another write"):
            messages.claim_sequence(route, "message", "source", "op2", 2, lane="extension", binding="changed")
        assert messages.claim_sequence(route, "message", "source", "op3", 1, lane="extension", binding="same") == 1  # Unused lower number is valid.
        with pytest.raises(V2Error, match="already claimed"):
            messages.claim_sequence(route, "message", "source", "op4", 2, lane="extension", binding="same")
        with pytest.raises(V2Error, match="another source"):
            messages.claim_sequence(SessionRoute(robot, "group", "other"), "message", "source", "op2", 2, lane="extension", binding="same")
        assert messages.claim_sequence(route, "event", "source", "op5", None, lane="extension", binding="same") == 1
        assert messages.claim_sequence(route, "message", "source", "op6", None, lane="extension", binding="same") == 3
        with messages.transaction():
            messages.db.execute("INSERT INTO operations VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (robot_key(robot), "legacy", "group", "g", "observed", "digest", 4,
                 "sent", 1, 1, '{"message_id":"server"}', None))
        with pytest.raises(V2Error, match="retained send"):
            messages.claim_sequence(route, "message", "observed", "op7", 4, lane="extension", binding="same")
        assert messages.claim_sequence(route, "message", "observed", "op8", lane="extension", binding="same") == 5
        messages.prune()
        assert messages.db.execute("SELECT seq FROM sdk_sequences WHERE robot=? AND op_id='op2'", (robot_key(robot),)).fetchone()[0] == 2
    finally:
        messages.close()
def test_message_state_upgrade_keeps_unknown_charges_and_source_usage(tmp_path, config):
    path = tmp_path / "messages"
    identity = InstanceKey.from_config(config)
    store = MessageStore(path, clock=lambda: NOW)
    chat = convert_chat(identity, RawEnvelope(chat_payload("C2C_MESSAGE_CREATE"), NOW))
    store.observe(chat)
    store.reserve(chat.route, chat.source, "binding", "legacy-operation")
    store.prepare_attempt(chat.route, chat.source, "legacy-operation")
    store.db.execute("INSERT INTO charges VALUES(?,?,?,?,?)", (robot_key(identity.robot), "legacy-operation", "message_qps", "bot", NOW + 86400))
    store.db.execute("PRAGMA user_version=1")
    store.db.commit()
    store.close()
    restored = MessageStore(path, clock=lambda: NOW)
    assert restored.db.execute("PRAGMA user_version").fetchone()[0] == MESSAGE_SCHEMA_VERSION
    assert restored.operation(identity.robot, "legacy-operation")["state"] == "unknown"
    assert restored.db.execute("SELECT used FROM sources").fetchone()[0] == 1
    assert restored.db.execute("SELECT count(*) FROM charges").fetchone()[0] > 0
    with pytest.raises(V2Error):
        restored.reserve(chat.route, chat.source, "binding", "legacy-operation")
    restored.close()
def test_legacy_settings_normalize_without_losing_selections_or_history(tmp_path):
    store = SettingsStore(tmp_path / "settings")
    old = copy.deepcopy(DEFAULTS)
    old.pop("extensions")
    old["schema_version"] = 1
    old["title"] = "retained choice"
    old["panels"]["group"] = {"mode": "custom", "selected": ["real-handler"]}
    body = json.dumps(old)
    with store.db:
        store.db.execute("INSERT INTO settings VALUES(?,?,?,?,?,?)", ("key", 3, body, 3, body, "legacy"))
        store.db.execute("INSERT INTO versions VALUES(?,?,?)", ("key", 3, body))
    current = store.get("key")
    assert current["revision"] == 3 and current["draft"]["schema_version"] == SETTINGS_SCHEMA_VERSION
    assert current["draft"]["panels"]["group"]["selected"] == ["real-handler"]
    assert not current["applied"]["extensions"]["panel_writes"]
    assert store.versions("key") == [3]
    store.close()


