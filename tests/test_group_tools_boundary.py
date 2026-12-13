"""The adapter owns no qq_v2_* LLM tools while preserving public APIs and ledgers."""

import importlib

import pytest

from v2.errors import V2Error
from v2.extensions.state import ExtensionStore
from v2.messaging.store import MessageStore
from v2.models import RobotKey
from v2.profiles.store import ProfileStore
from v2.services.native import NativeService
from v2.services.native_contract import QQNative

pytest_plugins = ("test_lifecycle",)


async def test_adapter_registers_no_qq_v2_llm_tools_and_removes_internal_module(plugin_module, monkeypatch, tmp_path):
    from astrbot.core.provider.register import llm_tools
    from test_lifecycle import context

    assert not any(tool.name.startswith("qq_v2_") for tool in llm_tools.func_list)
    assert not hasattr(plugin_module.QQOfficialV2, "_tool_json")
    assert not any(name.startswith("tool_") for name in dir(plugin_module.QQOfficialV2))
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("v2.group_tools")

    monkeypatch.setattr(plugin_module.StarTools, "get_data_dir", lambda *args: tmp_path)
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    try:
        assert not hasattr(owner, "group_tools")
        plugin_id = owner.fixture_metadata.plugin_id
        for service_id in ("qq-native", "qq-onebot", "qq-events", "qq-transfers", "qq-extension"):
            assert ctx.service.probe(plugin_id, service_id)
        assert owner.extension_state is not None
        assert owner.profiles is not None
    finally:
        await owner.terminate()


@pytest.mark.parametrize("broken", [None, "closed", "sqlite_unreadable", "malformed_fields"])
def test_profile_find_known_members_preserves_group_scope_and_storage_fault_checks(tmp_path, broken):
    robot = RobotKey("app")
    profiles = ProfileStore(tmp_path / "profiles.sqlite3", clock=lambda: 10000)
    try:
        profiles.merge(robot, "group", "g", "u", {"nickname": "Repeated"}, source="chat_history", as_of=9999)
        profiles.merge(robot, "group", "g", "v", {"nickname": "Repeated"}, source="chat_history", as_of=9998)
        profiles.merge(robot, "group", "other", "x", {"nickname": "Repeated"}, source="chat_history", as_of=9998)
        if broken is None:
            found = profiles.find_known_members(robot, "g", "Repeated")
            assert {item["member_openid"] for item in found["candidates"]} == {"u", "v"}
            return
        if broken == "closed":
            profiles.close()
        elif broken == "sqlite_unreadable":
            profiles.db.close()
        else:
            profiles.db.execute("UPDATE profiles SET fields='[]' WHERE subject='u'")
        with pytest.raises(V2Error) as fault:
            profiles.find_known_members(robot, "g", "Missing")
        assert fault.value.code == ("service_stopped" if broken == "closed" else "profile_storage_unavailable")
    finally:
        profiles.close()


async def test_native_group_apis_and_extension_ledger_stay_available_without_adapter_llm_tools(tmp_path):
    required = {
        "group_info",
        "group_member",
        "get_group_member_list",
        "group_mutes",
        "set_group_restrict_chat_setting",
        "group_kick",
        "batch_remove_group_members",
        "get_group_member_blacklist",
        "set_group_member_blacklist",
        "get_group_join_requests",
        "approve_group_join_request",
        "get_join_approval_strategies",
        "extension_status",
        "capabilities",
    }
    assert required <= set(vars(QQNative))
    assert all(callable(getattr(NativeService, name, None)) for name in required)

    path = tmp_path / "messages.sqlite3"
    robot = RobotKey("app")
    messages = MessageStore(path)
    extension = ExtensionStore(messages)
    try:
        assert messages.db.execute("SELECT version FROM extension_schema").fetchone()[0] == 4
        extension.begin(robot, "kept-unknown", "group_kick", "group:g/member:u")
        with messages.transaction():
            messages.db.execute("UPDATE extension_ops SET state='unknown' WHERE op_id='kept-unknown'")
        extension.claim_tool(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g", "mute_members", {"members": ["u"]})
        assert extension.tool_owner(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g") == "mute_members"
    finally:
        await extension.close()
        messages.close()

    reopened = MessageStore(path)
    restored = ExtensionStore(reopened)
    try:
        assert reopened.db.execute("SELECT version FROM extension_schema").fetchone()[0] == 4
        assert restored.operation(robot, "kept-unknown")["state"] == "unknown"
        assert restored.tool_owner(robot, "tool-op", "p", "g", "actor", "p:GroupMessage:g") == "mute_members"
    finally:
        await restored.close()
        reopened.close()
