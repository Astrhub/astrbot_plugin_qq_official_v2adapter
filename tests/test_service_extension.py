"""Command catalog reads stay on the existing catalog JSON and instance binding."""

import inspect
import json
from types import SimpleNamespace
from typing import Protocol

import pytest
from astrbot.api.star import Star, service_contract
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope
from qq_v2_sdk import V2Error, digest

from v2.client import V2Client
from v2.commands import collect_catalog
from v2.messaging.convert import ReplySource
from v2.messaging.store import robot_key
from v2.models import InstanceKey, RobotKey, SessionRoute
from v2.panels import PanelService, export_panel_snapshot
from v2.services import PluginServices
from v2.services.events import EventService, QQEvents
from v2.services.extension import ExtensionService, QQExtension
from v2.services.native import NativeService, OneBotService
from v2.services.native_contract import QQNative, QQOneBot
from v2.services.runtime import Runtime
from v2.services.transfers import QQTransfers, TransferService


@service_contract("receiver")
class Receiver(Protocol):
    async def accept_binding(self, challenge: str, token: str) -> bool: ...


class Consumer:
    def __init__(self):
        self.pending = set()
        self.tokens = []

    async def accept_binding(self, challenge, token):
        if challenge not in self.pending:
            return False
        self.pending.remove(challenge)
        self.tokens.append(token)
        return True


class Instance:
    def __init__(self, client):
        self.client = client
        self.identity = client.identity


def runtime():
    stars = []
    context = SimpleNamespace(
        service=PluginServiceRegistry(), get_all_stars=lambda: stars, get_config=lambda umo=None: {},
    )
    client = V2Client(InstanceKey("p", RobotKey("app")))
    owner = SimpleNamespace(context=context, instances={Instance(client)}, stopping=False)
    return Runtime(owner), client


def publish(runtime):
    context = runtime.owner.context
    meta = StarMetadata(author="fixture", name="consumer", star_cls=Star(context))
    consumer = Consumer()
    with plugin_scope(meta.plugin_id), context.service._lifecycle(meta):
        context.service.provide((Receiver, consumer))
    meta.initialized = True
    context.get_all_stars().append(meta)
    return meta, consumer


async def bind(runtime, meta, consumer):
    consumer.pending.add("challenge")
    with plugin_scope("fixture/qq-provider"):
        assert await runtime.bind(meta.plugin_id, "receiver", "challenge") is True
    return consumer.tokens[-1]


def test_registrations_append_extension_without_replacing_the_existing_services():
    pairs = PluginServices(SimpleNamespace()).registrations()
    assert [contract for contract, _ in pairs] == [QQNative, QQOneBot, QQEvents, QQTransfers, QQExtension]
    assert [type(impl) for _, impl in pairs] == [
        NativeService, OneBotService, EventService, TransferService, ExtensionService,
    ]
    declaration = vars(QQExtension)["command_catalog"]
    assert inspect.iscoroutinefunction(declaration) and declaration.__doc__
    assert inspect.signature(ExtensionService.command_catalog) == inspect.signature(declaration)


async def test_command_catalog_returns_the_existing_catalog_json(monkeypatch):
    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    monkeypatch.setattr("v2.commands.star_handlers_registry", [])
    seen = {}

    def get_config(umo=None):
        seen["umo"] = umo
        return {"wake_prefix": ["!"], "plugin_set": ["*"]}

    host.owner.context.get_config = get_config
    service = ExtensionService(host)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    origin = "p:GroupMessage:group-one"
    result = await service.command_catalog(ref, "group", {"unified_msg_origin": origin})
    assert seen["umo"] == origin
    assert result == collect_catalog(get_config(origin), "group", context=host.owner.context)
    assert result["prefix"] == "!" and result["scene"] == "group" and result["scope"] == "host_default_preview"
    assert type(result["version"]) is str and len(result["version"]) == 64


async def test_command_catalog_rejects_unbound_stale_and_mismatched_callers():
    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    service = ExtensionService(host)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    with pytest.raises(V2Error) as missing:
        await service.command_catalog({"platform_id": "p", "generation": client.identity.generation}, "group")
    assert missing.value.code == "stale_owner"
    with pytest.raises(V2Error) as stale:
        await service.command_catalog({**ref, "generation": "previous"}, "group")
    assert stale.value.code == "stale_generation"
    with pytest.raises(V2Error) as options:
        await service.command_catalog(ref, "group", {"limit": 1})
    assert options.value.code == "invalid_params"
    with pytest.raises(V2Error) as other:
        await service.command_catalog(ref, "group", {"unified_msg_origin": "other:GroupMessage:group-one"})
    assert other.value.code == "identity_mismatch"
    with pytest.raises(V2Error) as private:
        await service.command_catalog(ref, "c2c", {"unified_msg_origin": "p:GroupMessage:group-one"})
    assert private.value.code == "identity_mismatch"
    route = SessionRoute(client.identity.robot, "group", "group-one", "user-one")
    source = ReplySource(route, client.identity.generation, "message", "dispatch", None, "index", 100, 101)
    signed = host.reference(client.identity, route, source, "user-one", binding=host.binding({"owner_token": token}))
    with pytest.raises(V2Error) as scene:
        await service.command_catalog(signed, "c2c")
    assert scene.value.code == "stale_source"
    assert (await service.command_catalog(signed, "group"))["scene"] == "group"


def test_qq_extension_contract_and_stub_signatures_match():
    import ast
    from pathlib import Path

    stub_path = Path(__file__).parents[1] / "contract" / "qq-extension" / "__init__.pyi"
    tree = ast.parse(stub_path.read_text(encoding="utf-8"))
    proto = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "QQExtension")
    stub_methods = {}
    for item in proto.body:
        if isinstance(item, ast.AsyncFunctionDef):
            args = [a.arg for a in item.args.args]
            defaults = [ast.literal_eval(d) for d in item.args.defaults]
            stub_methods[item.name] = (args, defaults)

    expected_names = {"command_catalog", "menu_page", "send_menu_keyboard", "routed_catalogs", "observed_targets", "panel_status"}
    assert set(stub_methods) == expected_names
    for name in expected_names:
        decl = vars(QQExtension)[name]
        assert inspect.iscoroutinefunction(decl) and decl.__doc__
        sig = inspect.signature(decl)
        assert inspect.signature(getattr(ExtensionService, name)) == sig
        params = list(sig.parameters.values())
        decl_defaults = [p.default for p in params if p.default is not inspect.Parameter.empty]
        assert ([p.name for p in params], decl_defaults) == stub_methods[name]


async def test_routed_catalogs_deduplicates_variants_and_validates_caller(monkeypatch):
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.star.context import Context
    from astrbot.core.umop_config_router import UmopConfigRouter
    from test_menu_migration import HandlerList
    from test_settings_commands import fixtures

    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    handlers, plugins, _, _, _ = fixtures()
    for module, plugin in plugins.items():
        plugin.module_path = module
        plugin.plugin_id = "fixture:" + module
    monkeypatch.setattr("v2.commands.star_handlers_registry", HandlerList(handlers))

    default = {"wake_prefix": ["/"], "plugin_set": ["*"]}
    router = UmopConfigRouter(None)
    manager = AstrBotConfigManager(default, router, SimpleNamespace(get=lambda *a, **kw: {}))
    manager.abconf_data = {}
    manager.confs["same"] = {"wake_prefix": ["/"], "plugin_set": ["*"]}
    manager.confs["custom"] = {"wake_prefix": ["!"], "plugin_set": ["*"]}
    manager.confs["other_plat"] = {"wake_prefix": ["?"], "plugin_set": []}
    router.umop_to_conf_id = {
        "p:GroupMessage:g1": "same",
        "p:GroupMessage:g2": "custom",
        "other:GroupMessage:g3": "other_plat",
        "p:FriendMessage:u1": "other_plat",
    }
    stars = list(host.owner.context.get_all_stars())
    host.owner.context._config = default
    host.owner.context.astrbot_config_mgr = manager
    host.owner.context.get_all_stars = lambda: [*stars, *plugins.values()]
    host.owner.context.get_config = lambda umo=None: Context.get_config(host.owner.context, umo)

    service = ExtensionService(host)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    result = await service.routed_catalogs(ref, "group")
    assert result["scene"] == "group"
    assert result["primary"]["prefix"] == "/"
    assert [v["prefix"] for v in result["variants"]] == ["/", "!"]
    assert len({v["version"] for v in result["variants"]}) == 2

    with pytest.raises(V2Error) as missing:
        await service.routed_catalogs({"platform_id": "p", "generation": client.identity.generation}, "group")
    assert missing.value.code == "stale_owner"
    with pytest.raises(V2Error) as bad_scene:
        await service.routed_catalogs(ref, "invalid")
    assert bad_scene.value.code == "invalid_scene"


async def test_observed_targets_checks_robot_scene_retention_and_bounds(tmp_path):
    from qq_v2_sdk import RawEnvelope
    from test_messaging_state import NOW, chat_payload

    from v2.messaging.convert import convert_chat
    from v2.messaging.store import MESSAGE_POLICY_DEFAULTS, MessageStore

    now = [NOW]
    store = MessageStore(tmp_path / "targets.db", clock=lambda: now[0])
    host, client = runtime()
    host.owner.messages = store
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    service = ExtensionService(host)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    try:
        assert await service.observed_targets(ref, "group", []) == {"scene": "group", "observed": [], "missing": []}

        store.observe(convert_chat(client.identity, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE", target="g-ok"), now[0])))
        store.observe(convert_chat(client.identity, RawEnvelope(chat_payload("C2C_MESSAGE_CREATE", target="u-only", sender="u-only"), now[0])))
        other_identity = InstanceKey("p2", RobotKey("other-app"))
        store.observe(convert_chat(other_identity, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE", target="g-other"), now[0])))

        checked = await service.observed_targets(ref, "group", ["g-ok", "u-only", "g-other", "g-missing"])
        assert checked == {
            "scene": "group",
            "observed": ["g-ok"],
            "missing": ["u-only", "g-other", "g-missing"],
        }

        for bad in (["dup", "dup"], [f"g-{i}" for i in range(21)], [123], "not-a-list", [""]):
            with pytest.raises(V2Error) as exc:
                await service.observed_targets(ref, "group", bad)
            assert exc.value.code in {"invalid_params", "invalid_id"}

        now[0] += MESSAGE_POLICY_DEFAULTS["retention_seconds"] + 1
        expired = await service.observed_targets(ref, "group", ["g-ok"])
        assert expired == {"scene": "group", "observed": [], "missing": ["g-ok"]}

        store.close()
        with pytest.raises(V2Error) as stopped:
            await service.observed_targets(ref, "group", ["g-ok"])
        assert stopped.value.code == "service_stopped" and stopped.value.status == 503
    finally:
        store.close()

@pytest.fixture
async def panel_status_env(tmp_path):
    """A bound consumer plus real settings, message and ledger stores for one instance."""
    from v2.extensions.state import ExtensionStore
    from v2.messaging.store import MessageStore
    from v2.settings import SettingsStore

    host, client = runtime()
    settings = SettingsStore(tmp_path / "settings.sqlite3")
    messages = MessageStore(tmp_path / "messages")
    ledger = ExtensionStore(messages)
    owner = host.owner
    owner.store, owner.messages, owner.extension_state, owner.panels = settings, messages, ledger, None
    owner.config = {"remote_menu_sync": False}
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    try:
        yield SimpleNamespace(ref=ref, service=ExtensionService(host), host=host, owner=owner, settings=settings,
                              messages=messages, ledger=ledger, client=client, key=client.identity.settings_key)
    finally:
        await ledger.close()
        settings.close()
        messages.close()


@pytest.mark.asyncio
async def test_extension_delivery_audit_tracks_attempts_without_context(panel_status_env):
    env = panel_status_env
    robot = env.client.identity.robot
    env.ledger.begin(robot, "extension-audit", "panel_sync", "binding", context={"openid": "private"})
    env.ledger.attempt(robot, "extension-audit")
    env.ledger.finish(robot, "extension-audit", "rejected", error={
        "code": "qq_api_error", "phase": "rejected", "business_code": 40034105,
        "details": {"openid": "private"},
    })
    env.ledger.begin(robot, "extension-success", "panel_sync", "binding")
    env.ledger.attempt(robot, "extension-success")
    env.ledger.finish(robot, "extension-success", "succeeded", result={"state": "succeeded"})

    audit = env.messages.delivery_audit(robot)
    assert audit["summary"]["sent"] == 1
    operation = next(row for row in audit["operations"] if row["operation_id"] == digest("extension-audit"))
    assert operation["lane"] == "extension" and operation["attempts"] == 1
    assert operation["error"] == {"code": "qq_api_error", "phase": "rejected", "business_code": 40034105}
    assert "private" not in json.dumps(audit)


async def test_panel_status_reports_applied_switches_and_clean_legacy_state(panel_status_env):
    env = panel_status_env
    assert await env.service.panel_status(env.ref, "group") == {
        "scene": "group", "panel_writes": False, "remote_menu_sync": False,
        "legacy": {"state": "not_managed", "enabled": False, "foreign_owner": False, "has_panel": False,
                   "has_pending": False, "has_manual": False, "migratable": True, "blockers": []},
        "robot_legacy_migratable": True, "robot_legacy_blockers": [],
    }
    # Saving panel_writes into the draft changes nothing until it is applied.
    key, current = env.key, env.settings.get(env.key)
    saved = env.settings.mutate(key, current["revision"], "fixture", operation="save",
                                patch={"extensions": {"panel_writes": True}})
    assert saved["draft"]["extensions"]["panel_writes"] is True
    assert (await env.service.panel_status(env.ref, "group"))["panel_writes"] is False
    env.settings.mutate(key, saved["revision"], "fixture", operation="apply", bindings={})
    env.owner.config["remote_menu_sync"] = True
    live = await env.service.panel_status(env.ref, "dm")
    assert live["panel_writes"] is True and live["remote_menu_sync"] is True and live["scene"] == "dm"


@pytest.mark.parametrize("scene, patch, blocker", [
    ("group", {"enabled": True}, "legacy_scope_enabled"),
    ("group", {"state": "writing", "pending": {"op_id": "op-secret-w"}}, "unresolved_state"),
    ("group", {"state": "unknown"}, "unresolved_state"),
    ("group", {"pending": {"op_id": "op-secret-p"}}, "pending_write"),
    ("c2c", {"manual": {"op_id": "op-secret-m"}}, "unconfirmed_manual_override"),
    ("dm", {"platform_id": "other-instance"}, "foreign_owner"),
])
async def test_panel_status_reports_legacy_blockers_without_private_fields(panel_status_env, scene, patch, blocker):
    env = panel_status_env
    robot = json.dumps([env.client.identity.robot.appid, "production"], separators=(",", ":"))
    row = {"state": "paused", "enabled": False, "platform_id": env.client.identity.platform_id,
           "panel_id": "panel-secret-id", "previous": None, "pending": None, "error": None}
    # MessageStore alone never creates the panels table; a legacy deployment left it and its rows behind.
    env.messages.db.executescript("CREATE TABLE IF NOT EXISTS panels (robot TEXT, scene TEXT, body TEXT NOT NULL, PRIMARY KEY(robot,scene));")
    env.messages.db.execute("INSERT OR REPLACE INTO panels VALUES(?,?,?)", (robot, scene, json.dumps(row | patch)))
    env.messages.db.commit()

    # owner.panels is None, so the row must still be read from the message store's panels table.
    result = await env.service.panel_status(env.ref, scene)
    legacy = result["legacy"]
    assert blocker in legacy["blockers"] and legacy["migratable"] is False
    assert legacy["has_panel"] is True and legacy["enabled"] is patch.get("enabled", False)
    assert legacy["foreign_owner"] is (patch.get("platform_id") == "other-instance")
    assert legacy["has_pending"] is ("pending" in patch) and legacy["has_manual"] is ("manual" in patch)
    assert legacy["state"] == patch.get("state", "paused")
    assert result["robot_legacy_migratable"] is False
    assert result["robot_legacy_blockers"] == sorted(set(result["robot_legacy_blockers"]))
    assert blocker in result["robot_legacy_blockers"]
    assert set(legacy) == {"state", "enabled", "foreign_owner", "has_panel", "has_pending",
                           "has_manual", "migratable", "blockers"}
    serialized = json.dumps(result)
    for private in ("panel-secret-id", "op-secret", "other-instance", env.ref["owner_token"], "previous", "intent"):
        assert private not in serialized
    # The untouched scene stays clean while the robot-wide summary still reports the blocker.
    other = await env.service.panel_status(env.ref, "channel" if scene != "channel" else "group")
    assert other["legacy"]["migratable"] is True and blocker in other["robot_legacy_blockers"]


@pytest.mark.parametrize("foreign, kind, state, blockers", [
    (False, "panel_sync", "reserved", ["unresolved_legacy_op"]),
    (False, "panel_sync", "in_flight", ["unresolved_legacy_op"]),
    (False, "panel_sync", "unknown", ["unresolved_legacy_op"]),
    (False, "panel_sync", "partial", ["unresolved_legacy_op"]),
    (False, "panel_sync", "not_sent", []),
    (True, "panel_sync", "unknown", []),
    (False, "interaction_ack", "unknown", []),
])
async def test_panel_status_reports_an_unresolved_ledger_op_without_its_id(panel_status_env, foreign, kind, state, blockers):
    env = panel_status_env
    robot = robot_key(RobotKey("other-app")) if foreign else robot_key(env.client.identity.robot)
    env.messages.db.execute("INSERT INTO extension_ops VALUES(?,?,?,?,?,?,NULL,NULL,NULL)",
                            (robot, "op-secret-unresolved", kind, "binding", state, 0))
    env.messages.db.commit()

    # The blocker is robot-wide: no scene row is touched, and the operation ID never leaves the ledger.
    result = await env.service.panel_status(env.ref, "group")
    assert result["legacy"]["migratable"] is True and result["legacy"]["blockers"] == []
    assert result["robot_legacy_blockers"] == blockers
    assert result["robot_legacy_migratable"] is (not blockers)
    assert "op-secret-unresolved" not in json.dumps(result)


@pytest.mark.parametrize("missing", ["store", "messages", "extension_state"])
async def test_panel_status_fails_closed_when_state_is_missing(panel_status_env, missing):
    env = panel_status_env
    kept = getattr(env.owner, missing)
    setattr(env.owner, missing, None)
    try:
        with pytest.raises(V2Error) as stopped:
            await env.service.panel_status(env.ref, "group")
        assert stopped.value.code == "service_stopped" and stopped.value.status == 503
    finally:
        setattr(env.owner, missing, kept)


async def test_panel_status_fails_closed_when_ledger_is_closed_or_unreliable(panel_status_env):
    env = panel_status_env
    env.ledger.storage_failed = True
    with pytest.raises(V2Error) as unreliable:
        await env.service.panel_status(env.ref, "group")
    assert unreliable.value.code == "extension_storage_unavailable" and unreliable.value.status == 503
    env.ledger.storage_failed = False
    await env.ledger.close()
    with pytest.raises(V2Error) as closed_ledger:
        await env.service.panel_status(env.ref, "group")
    assert closed_ledger.value.code == "service_stopped" and closed_ledger.value.status == 503


async def test_panel_status_fails_closed_when_settings_are_closed(panel_status_env):
    env = panel_status_env
    env.settings.close()
    with pytest.raises(V2Error) as closed_settings:
        await env.service.panel_status(env.ref, "group")
    assert closed_settings.value.code == "service_stopped" and closed_settings.value.status == 503


async def test_panel_status_fails_closed_when_the_panel_coordinator_is_closed(panel_status_env):
    env = panel_status_env
    panels = PanelService(env.owner)
    env.owner.panels = panels
    # An open coordinator is read through; only a closed one fails closed.
    assert (await env.service.panel_status(env.ref, "group"))["legacy"]["state"] == "not_managed"
    await panels.close()
    with pytest.raises(V2Error) as stopped:
        await env.service.panel_status(env.ref, "group")
    assert stopped.value.code == "service_stopped" and stopped.value.status == 503


async def test_panel_status_fails_closed_when_messages_are_closed(panel_status_env):
    env = panel_status_env
    env.messages.close()
    with pytest.raises(V2Error) as stopped:
        await env.service.panel_status(env.ref, "group")
    assert stopped.value.code == "service_stopped" and stopped.value.status == 503


@pytest.mark.parametrize("closed", [False, True], ids=["missing", "closed"])
async def test_export_panel_snapshot_fails_closed_when_settings_are_missing_or_closed(panel_status_env, closed):
    env = panel_status_env
    if closed:
        env.settings.close()
    else:
        env.owner.store = None
    with pytest.raises(V2Error) as stopped:
        export_panel_snapshot(env.owner, env.client.identity.platform_id, env.client.identity)
    assert stopped.value.code == "service_stopped" and stopped.value.status == 503


async def test_panel_status_rejects_unbound_stale_and_invalid_callers(panel_status_env):
    env = panel_status_env
    with pytest.raises(V2Error) as missing:
        await env.service.panel_status({"platform_id": "p", "generation": env.client.identity.generation}, "group")
    assert missing.value.code == "stale_owner"
    with pytest.raises(V2Error) as stale:
        await env.service.panel_status({**env.ref, "generation": "previous"}, "group")
    assert stale.value.code == "stale_generation"
    with pytest.raises(V2Error) as scene:
        await env.service.panel_status(env.ref, "invalid")
    assert scene.value.code == "invalid_scene"
    with pytest.raises(V2Error) as invalid:
        await env.service.panel_status("not-a-reference", "group")
    assert invalid.value.code == "invalid_params"
    # A signed source fixes the scene; the matching read below proves the reference itself is accepted.
    route = SessionRoute(env.client.identity.robot, "group", "group-one", "user-one")
    source = ReplySource(route, env.client.identity.generation, "message", "dispatch", None, "index", 100, 101)
    signed = env.host.reference(env.client.identity, route, source, "user-one", binding=env.host.binding({"owner_token": env.ref["owner_token"]}))
    with pytest.raises(V2Error) as mismatch:
        await env.service.panel_status(signed, "c2c")
    assert mismatch.value.code == "stale_source"
    assert (await env.service.panel_status(signed, "group"))["scene"] == "group"
