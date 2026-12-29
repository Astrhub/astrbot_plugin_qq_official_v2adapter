import asyncio
import copy
from types import SimpleNamespace

import pytest
from qq_v2_sdk import V2Error
from support.handler_fixtures import HandlerList
from support.host_harness import plugin_module as plugin_module
from support.service_fixtures import bind, publish, runtime
from support.panel_fixtures import enable
from support.panel_fixtures import panel_env as panel_env
from support.settings_fixtures import fixtures

from v2 import PLUGIN_NAME
from v2.messaging.convert import ReplySource
from v2.models import SessionRoute
from v2.services.extension import ExtensionService
from v2.commands import PANEL_MENU_ID, collect_catalog
from v2.help import node_token, render_help, text_link
from v2.messaging.store import robot_key
from v2.settings import DEFAULTS


def test_help_110_commands_pagination_permissions_and_no_execution():
    handlers, plugins, add, child_md, child = fixtures()
    for n in range(110):
        add(f"test{n}", module="data.plugins.many.main")
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    first = render_help(catalog, DEFAULTS, "search 0 test")
    items = []
    for page in range(first["pages"]):
        value = render_help(catalog, DEFAULTS, f"search {page} test")
        items.extend(item["id"] for item in value["items"])
        assert len(value["text"]) <= 4096 and "真实@" in value["text"]
    assert len(items) == len(set(items)) == 110
    node = next(n for n in catalog["nodes"] if n["id"] == child_md.handler_full_name)
    with pytest.raises(V2Error):
        render_help(catalog, DEFAULTS, "detail " + node_token(node))
    detail = render_help(catalog, DEFAULTS, "detail " + node_token(node), admin=True, markdown=True)
    assert "do-not-leak" not in detail["text"] and "cmd-enter" not in detail["text"]
    assert "required_optional" in detail["text"] and "参数只作提示" in detail["text"]
    child.command_name = "renamed"
    child._cmpl_cmd_names = None
    renamed = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    assert "renamed" in render_help(renamed, DEFAULTS, "detail " + node_token(node), admin=True)["text"]
    child.handler_params["new-required"] = str
    changed = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    with pytest.raises(V2Error) as exc:
        render_help(changed, DEFAULTS, "detail " + node_token(node), admin=True)
    assert exc.value.code == "menu_node_expired"


def test_text_chain_encoding_injection_and_limits():
    link = text_link('/x "<& 中文', '显示"<&', scene="group")
    assert "%22%3C%26" in link and "<&" not in link and "cmd-input" in link
    assert text_link("中" * 12, "x", scene="c2c") is None
    with pytest.raises(V2Error):
        text_link("/x", "x", scene="group", enter=True)
    handlers, plugins, _, _, _ = fixtures()
    handlers[0].desc = '<qqbot-cmd-enter text="evil" />'
    settings = copy.deepcopy(DEFAULTS)
    settings["title"] = '<qqbot-cmd-enter text="evil" />'
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    result = render_help(catalog, settings, "system", markdown=True)
    assert "<qqbot-cmd-enter" not in result["text"] and "&lt;qqbot" in result["text"]


async def test_panel_preview_zero_network_and_independent_gate(panel_env):
    e = panel_env
    plan = e.service.plan(e.instance, "group")
    assert plan["payload"]["scope"] == "group" and not e.calls
    with pytest.raises(V2Error) as exc:
        await e.service.enable(e.instance, "group", plan["fingerprint"], confirm=True)
    assert exc.value.code == "remote_sync_disabled" and not e.calls
    e.owner.config["remote_menu_sync"] = True
    with pytest.raises(V2Error):
        await e.service.enable(e.instance, "group", plan["fingerprint"], confirm=False)
    assert not e.calls


async def test_panel_owned_diff_rename_drift_and_disabled_gate(panel_env):
    e = panel_env
    result = await enable(e)
    panel_id = result["panel_id"]
    assert result["state"] == "synced" and len(e.records) == 1
    assert len([c for c in e.calls if c[0] == "POST"]) == 1
    await e.service.sync(e.instance, "group")
    assert len([c for c in e.calls if c[0] != "GET"]) == 1
    e.handlers[0].desc = "updated description"
    await e.service.sync(e.instance, "group")
    assert e.calls[-1][0] == "PUT" and e.calls[-1][1] == "/v2/panels/" + panel_id
    e.records[panel_id]["panel"]["remark"] = "operator changed it"
    with pytest.raises(V2Error) as exc:
        await e.service.sync(e.instance, "group")
    assert exc.value.code == "panel_drift"
    assert e.records[panel_id]["panel"]["remark"] == "operator changed it"
    e.owner.config["remote_menu_sync"] = False
    count = len(e.calls)
    with pytest.raises(V2Error):
        await e.service.sync(e.instance, "group")
    assert len(e.calls) == count


async def test_panel_unknown_create_stays_locked_and_never_replayed(panel_env):
    e = panel_env
    e.modes.append("unknown")
    with pytest.raises(V2Error) as exc:
        await enable(e)
    assert exc.value.phase == "result_unknown" and len(e.records) == 1
    # The ledger retains the write as unknown: sync stays locked and never replays or adopts remotely.
    with pytest.raises(V2Error) as locked:
        await e.service.sync(e.instance, "group")
    assert locked.value.code == "panel_result_unknown"
    state = e.service.state(e.instance, "group")
    assert state["state"] == "unknown" and state["pending"]["op_id"]
    assert sum(method == "POST" for method, _, _ in e.calls) == 1


async def test_external_panels_count_toward_twenty_and_never_adopted(panel_env):
    e = panel_env
    for n in range(20):
        e.records[str(n)] = {"panel_id": str(n), "scope": "c2c", "target_type": "all", "panel": {"items": [], "remark": "astrbot v2"}}
    with pytest.raises(V2Error) as exc:
        await enable(e)
    assert exc.value.code == "panel_limit"
    assert len(e.records) == 20 and all(method == "GET" for method, _, _ in e.calls)


async def test_capacity_no_truncation_and_new_binding_requires_confirmation(panel_env):
    e = panel_env
    for n in range(25):
        e.add("system" + str(n))
    with pytest.raises(V2Error) as exc:
        await enable(e)
    assert exc.value.code == "panel_invalid" and not e.calls
    # Explicitly selecting menu-only is not silent truncation.
    result = await enable(e, menu_only=True)
    assert len(e.records[result["panel_id"]]["panel"]["items"]) == 1


async def test_manual_panel_write_pauses_only_owned_scope_and_serializes_sync(panel_env):
    e = panel_env
    managed = await enable(e)
    owned = managed["panel_id"]
    client = SimpleNamespace(identity=e.instance.identity, check=lambda: None)
    entered, finish = asyncio.Event(), asyncio.Event()
    async def manual():
        entered.set()
        await finish.wait()
        return {"version": 2}
    write = asyncio.create_task(e.service.manual_write(client, owned, manual))
    await entered.wait()
    current = e.service.state(e.instance, "group")
    assert current["state"] == "paused" and current["enabled"] is False
    sync = asyncio.create_task(e.service.sync(e.instance, "group"))
    await asyncio.sleep(0)
    assert not sync.done()
    finish.set()
    assert await write == {"version": 2}
    with pytest.raises(V2Error, match="Confirm management"):
        await sync
    assert sum(method in ("POST", "PUT") for method, _, _ in e.calls) == 1
    # Unmanaged panel IDs are never copied into the ownership table.
    assert await e.service.manual_write(client, "someone-else", lambda: asyncio.sleep(0, result={})) == {}
    assert e.service.state(e.instance, "group")["panel_id"] == owned


async def test_manual_panel_write_refuses_unresolved_managed_result(panel_env):
    e = panel_env
    value = await enable(e)
    current = e.service.state(e.instance, "group")
    current["pending"] = {"kind": "update"}
    e.service._save(robot_key(e.instance.identity.robot), "group", current)
    client = SimpleNamespace(identity=e.instance.identity, check=lambda: None)
    with pytest.raises(V2Error) as pending:
        await e.service.manual_write(client, value["panel_id"], lambda: asyncio.sleep(0))
    assert pending.value.code == "panel_result_unknown"
    assert e.service.state(e.instance, "group")["enabled"] is True



async def test_c2c_all_panel_is_distinct_from_global_custom_menu(panel_env):
    e = panel_env
    plan = e.service.plan(e.instance, "c2c")
    assert not e.calls and not plan["issues"]
    assert plan["payload"]["scope"] == "c2c" and plan["payload"]["target_type"] == "all"
    assert "user_openids" not in plan["payload"]
    with pytest.raises(V2Error) as exc:
        await e.service.enable(e.instance, "c2c", plan["fingerprint"], confirm=True)
    assert exc.value.code == "remote_sync_disabled" and not e.calls
    e.owner.config["remote_menu_sync"] = True
    with pytest.raises(V2Error) as exc:
        await e.service.enable(e.instance, "c2c", plan["fingerprint"], confirm=False)
    assert exc.value.code == "confirmation_required" and not e.calls
    result = await e.service.enable(e.instance, "c2c", plan["fingerprint"], confirm=True)
    assert result["state"] == "synced"
    writes = [(method, path, body) for method, path, body in e.calls if method != "GET"]
    assert len(writes) == 1 and writes[0][:2] == ("POST", "/v2/panels")
    assert writes[0][2]["scope"] == "c2c" and writes[0][2]["target_type"] == "all"
    e.handlers[0].desc = "updated"
    await e.service.sync(e.instance, "c2c")
    assert e.calls[-1][0:2] == ("PUT", "/v2/panels/" + result["panel_id"])
    assert all(path != "/v2/menu" for _, path, _ in e.calls)


@pytest.fixture
def routed_panels(panel_env, monkeypatch):
    from astrbot.core.astrbot_config_mgr import AstrBotConfigManager
    from astrbot.core.platform.message_type import MessageType
    from astrbot.core.star.context import Context
    from astrbot.core.umop_config_router import UmopConfigRouter
    from qq_v2_sdk import RawEnvelope
    from support.payloads import NOW, chat_payload

    from v2.messaging.convert import convert_chat

    e = panel_env
    default = {"wake_prefix": ["/"], "plugin_set": ["*"]}
    router = UmopConfigRouter(None)
    manager = AstrBotConfigManager(default, router, SimpleNamespace(get=lambda *a, **kw: {}))
    manager.abconf_data = {}
    manager.confs["unrelated"] = {"wake_prefix": ["?"], "plugin_set": []}
    context = SimpleNamespace(_config=default, astrbot_config_mgr=manager)
    lookups = []

    def get_config(umo=None):
        if umo is not None:
            lookups.append(umo)
        return Context.get_config(context, umo)

    context.get_config = get_config
    e.owner.context = context
    e.service.catalog_provider = e.service._catalog
    monkeypatch.setattr("v2.panels.collect_catalog", lambda config, scene, **kwargs: collect_catalog(
        config, scene, handlers=e.handlers, plugins=e.plugins,
    ))

    def bind(scene, target, profile):
        event = "GROUP_AT_MESSAGE_CREATE" if scene == "group" else "C2C_MESSAGE_CREATE"
        profile_id = "profile-" + str(len(manager.confs))
        payload = chat_payload(event, message_id=profile_id, target=target,
                               sender=target if scene == "c2c" else "member-one")
        e.owner.messages.observe(convert_chat(e.instance.identity, RawEnvelope(payload, NOW)))
        message_type = MessageType.GROUP_MESSAGE if scene == "group" else MessageType.FRIEND_MESSAGE
        umo = f"{e.instance.identity.platform_id}:{message_type.value}:{target}"
        manager.confs[profile_id] = copy.deepcopy(profile)
        manager.abconf_data[profile_id] = {"name": profile_id, "path": profile_id + ".json"}
        router.umop_to_conf_id[umo] = profile_id
        return umo

    e.bind = bind
    e.lookups = lookups
    return e


@pytest.mark.parametrize("scene", ["group", "c2c"])
async def test_routed_panel_target_prefix_plugin_set_and_conflict_checks(routed_panels, scene):
    from v2 import PLUGIN_NAME
    e = routed_panels
    target = "target/one:openid"
    umo = e.bind(scene, target, {"wake_prefix": ["!"], "plugin_set": [PLUGIN_NAME], "disable_builtin_commands": True})
    plan = e.service.plan(e.instance, scene, target_type="specific", targets=[target])
    assert plan["issues"] == []
    assert [item["name"] for item in plan["payload"]["panel"]["items"]] == ["!v2menu"]
    assert e.lookups == [umo] and not e.calls

    all_plan = e.service.plan(e.instance, scene)
    assert "scope_config_conflict" in all_plan["issues"]

    e.lookups.clear()
    targets = ["target-a", "target-b"]
    profile = {"wake_prefix": ["!"], "plugin_set": [PLUGIN_NAME]}
    umos = [e.bind(scene, t_id, profile) for t_id in targets]
    shared_plan = e.service.plan(e.instance, scene, target_type="specific", targets=targets)
    assert shared_plan["issues"] == [] and e.lookups == umos
    e.owner.config["remote_menu_sync"] = True
    result = await e.service.enable(e.instance, scene, shared_plan["fingerprint"], confirm=True,
                                    target_type="specific", targets=targets)
    record = e.records[result["panel_id"]]
    assert record["scope"] == scene and record["target_type"] == "specific"
    assert record["group_openids" if scene == "group" else "user_openids"] == targets

    for difference in ("prefix", "plugin_set"):
        base_prof = {"wake_prefix": ["!"], "plugin_set": [PLUGIN_NAME, "data.plugins.sample.main"]}
        other = copy.deepcopy(base_prof)
        other["wake_prefix" if difference == "prefix" else "plugin_set"] = ["#"] if difference == "prefix" else [PLUGIN_NAME]
        e.bind(scene, f"conf-a-{difference}", base_prof)
        e.bind(scene, f"conf-b-{difference}", other)
        cat = collect_catalog(base_prof, scene, handlers=e.handlers, plugins=e.plugins)
        shortcut = next(node for node in cat["nodes"] if node["name"] == "plugin")
        key = e.instance.identity.settings_key
        cur_rev = e.settings.get(key)["revision"]
        draft = e.settings.mutate(key, cur_rev, "fixture", operation="save",
                                  patch={"panels": {scene: {"mode": "custom", "selected": [shortcut["id"]]}}})
        bindings = e.service.capture_bindings(e.instance, draft["draft"], confirm=True)
        e.settings.mutate(key, draft["revision"], "fixture", operation="apply", bindings=bindings)
        c_plan = e.service.plan(e.instance, scene, target_type="specific", targets=[f"conf-a-{difference}", f"conf-b-{difference}"])
        assert "scope_config_conflict" in c_plan["issues"]


    from v2.panels import routed_configs
    mgr = e.owner.context.astrbot_config_mgr
    mgr.confs["default"]["plugin_set"] = []
    mgr.confs["default"]["disable_builtin_commands"] = True
    mgr.confs["routed-plat"] = {"wake_prefix": ["#"], "plugin_set": ["*"], "disable_builtin_commands": False}
    mgr.abconf_data["routed-plat"] = {"name": "routed-plat", "path": "routed-plat.json"}
    mgr.ucr.umop_to_conf_id = {f"{e.instance.identity.platform_id}:*:*": "routed-plat", "other-plat:*:*": "unrelated"}
    resolved = routed_configs(e.owner.context, e.instance.identity, scene)
    assert resolved == [mgr.confs["routed-plat"]]


async def test_panel_plan_without_menu_handler_still_returns_v2menu(panel_env):
    e = panel_env
    handlers = [handler for handler in e.handlers if handler.handler_name != "menu"]
    plugins = dict(e.plugins)

    def catalog(instance, scene, target_type, targets):
        return collect_catalog({"wake_prefix": ["/"]}, scene, handlers=handlers, plugins=plugins)

    e.service.catalog_provider = catalog
    plan = e.service.plan(e.instance, "group", menu_only=True)
    assert plan["issues"] == []
    assert plan["payload"]["panel"]["items"][0]["name"] == "/v2menu"
    assert plan["payload"]["panel"]["items"][0]["type"] == "command"
    assert "menu_entry_unavailable" not in "".join(plan["issues"])
    stable = e.service._stable_plan(e.instance, "group", plan["intent"])
    assert stable["fingerprint"] == plan["fingerprint"] == e.service.plan(e.instance, "group", menu_only=True)["fingerprint"]

    def prefixed(instance, scene, target_type, targets):
        return collect_catalog({"wake_prefix": ["!"]}, scene, handlers=handlers, plugins=plugins)

    e.service.catalog_provider = prefixed
    changed = e.service.plan(e.instance, "group", menu_only=True)
    other = e.service.plan(e.instance, "c2c", menu_only=True)
    assert changed["fingerprint"] != plan["fingerprint"]
    assert changed["payload"]["panel"]["items"] == [{"type": "command", "name": "!v2menu", "desc": plan["payload"]["panel"]["items"][0]["desc"], "only_admin": False}]
    assert other["payload"]["scope"] == "c2c" and other["payload"]["panel"]["items"][0]["name"] == "!v2menu"
    assert other["fingerprint"] != changed["fingerprint"]
    assert changed["catalog_version"] != plan["catalog_version"]


async def test_capture_does_not_bind_the_panel_menu_identity(panel_env, monkeypatch):
    e = panel_env

    def catalog(config, scene, **kwargs):
        return collect_catalog(config, scene, handlers=e.handlers, plugins=e.plugins)

    monkeypatch.setattr("v2.panels.collect_catalog", catalog)
    node = next(item for item in catalog({"wake_prefix": ["/"]}, "group")["nodes"] if item["name"] == "plugin")
    settings = copy.deepcopy(DEFAULTS)
    settings["panels"]["group"] = {"mode": "custom", "selected": [PANEL_MENU_ID, node["id"]]}
    settings["panels"]["c2c"] = {"mode": "custom", "selected": [PANEL_MENU_ID]}
    bindings = e.service.capture_bindings(e.instance, settings, confirm=True)
    assert bindings == {node["id"]: node["binding"]}
    settings["panels"]["group"]["selected"] = [PANEL_MENU_ID]
    assert e.service.capture_bindings(e.instance, settings, confirm=True) == {}
    key = e.instance.identity.settings_key
    saved = e.settings.mutate(key, 0, "fixture", operation="save", patch={
        "panels": {"group": {"mode": "custom", "selected": [PANEL_MENU_ID, node["id"]]}},
    })
    e.settings.mutate(key, saved["revision"], "fixture", operation="apply", bindings=bindings)
    plan = e.service.plan(e.instance, "group")
    assert "command_binding_confirmation" not in plan["issues"]
    assert "menu_entry_unavailable_or_ambiguous" not in plan["issues"]
    assert [item["name"] for item in plan["payload"]["panel"]["items"]] == ["/plugin", "/v2menu"]


async def test_export_panel_snapshot_blockers_auth_and_standalone_menu_pins(panel_env, monkeypatch):
    import json

    from v2 import web_api as web_api_mod
    from v2.help import deliver_navigation_menu, load_menu
    from v2.panels import export_panel_snapshot
    from v2.web_api import ControlAPI

    e = panel_env
    e.owner.panels = e.service
    platform_id = e.instance.identity.platform_id
    e.owner.context.get_config = lambda umo=None: {
        "platform": [{"id": platform_id, "type": "qq_official_v2", "appid": e.instance.identity.robot.appid,
                      "secret": "export-secret-must-not-leak", "enable": True, "intents": 0, "shard_mode": "auto"}],
        "wake_prefix": ["/"],
    }

    # Initial clean snapshot is migratable.
    initial = export_panel_snapshot(e.owner, platform_id, e.instance.identity)
    assert initial["schema_version"] == 1 and initial["migratable"] is True
    assert "export-secret-must-not-leak" not in str(initial)

    # Enable group panel -> blocker legacy_scope_enabled until disabled.
    created = await enable(e)
    enabled_snap = export_panel_snapshot(e.owner, platform_id, e.instance.identity)
    assert not enabled_snap["migratable"]
    assert enabled_snap["managed_panels"]["group"]["blockers"] == ["legacy_scope_enabled"]

    # After disabling, settled panel is cleanly migratable even when owner.panels is None.
    e.service.disable(e.instance, "group", confirm=True)
    e.owner.config["webui_enabled"] = True
    settled = export_panel_snapshot(e.owner, platform_id, e.instance.identity)
    assert settled["migratable"] is True
    assert settled["managed_panels"]["group"]["panel_id"] == created["panel_id"]
    assert settled["managed_panels"]["group"]["previous"] and settled["managed_panels"]["group"]["intent"]

    e.owner.panels = None
    assert export_panel_snapshot(e.owner, platform_id, e.instance.identity) == settled

    # Verify unresolved blockers: pending, writing/unknown, manual override, and foreign owner.
    robot = robot_key(e.instance.identity.robot)
    base = e.service.state(e.instance, "group")
    for label, patch, expected_blocker, op_key, op_val in (
        ("writing", {"state": "writing", "pending": {"op_id": "op-w"}}, "unresolved_state", "pending_op_id", "op-w"),
        ("manual", {"state": "paused", "manual": {"op_id": "op-m"}}, "unconfirmed_manual_override", "manual_op_id", "op-m"),
        ("foreign", {"platform_id": "other-instance"}, "foreign_owner", None, None),
    ):
        broken = copy.deepcopy(base)
        broken.update(patch)
        e.owner.messages.db.execute("INSERT OR REPLACE INTO panels VALUES(?,?,?)", (robot, "group", json.dumps(broken)))
        e.owner.messages.db.commit()
        snap = export_panel_snapshot(e.owner, platform_id, e.instance.identity)
        assert not snap["migratable"], label
        assert expected_blocker in snap["managed_panels"]["group"]["blockers"], label
        if op_key:
            assert snap["managed_panels"]["group"][op_key] == op_val, label

    # Restore clean disabled row and verify ControlAPI GET /panels/export + admin auth boundary.
    e.owner.messages.db.execute("INSERT OR REPLACE INTO panels VALUES(?,?,?)", (robot, "group", json.dumps(base)))
    e.owner.messages.db.commit()
    api = ControlAPI(e.owner)
    monkeypatch.setattr(web_api_mod, "request", SimpleNamespace(method="GET", query={"platform_id": platform_id}, _get_current=lambda: None))
    monkeypatch.setattr(web_api_mod, "require_admin", lambda ctx: (_ for _ in ()).throw(V2Error("admin_required", "admin required", status=403)))
    denied = await api.handle("panel_export")
    assert denied.status_code == 403

    monkeypatch.setattr(web_api_mod, "require_admin", lambda ctx: "admin")
    ok = await api.handle("panel_export")
    assert ok.status_code == 200
    body = json.loads(bytes(ok.body))
    assert body["migratable"] is True and body["managed_panels"]["group"]["panel_id"] == created["panel_id"]
    assert "export-secret-must-not-leak" not in bytes(ok.body).decode()

    # load_menu and deliver_navigation_menu filter custom pins when owner.panels is None.
    monkeypatch.setattr("v2.help.collect_catalog", lambda cfg, scene, **kwargs: collect_catalog(cfg, scene, handlers=e.handlers, plugins=e.plugins))
    plugin_node = next(n for n in collect_catalog({"wake_prefix": ["/"]}, "group", handlers=e.handlers, plugins=e.plugins)["nodes"] if n["name"] == "plugin")
    key = e.instance.identity.settings_key
    rev = e.settings.mutate(key, 0, "admin", operation="save", patch={"panels": {"group": {"mode": "custom", "selected": [plugin_node["id"], PANEL_MENU_ID]}}})["revision"]
    e.settings.mutate(key, rev, "admin", operation="apply", bindings={plugin_node["id"]: plugin_node["binding"]})
    fake_client = SimpleNamespace(identity=e.instance.identity)
    page, _, _ = load_menu(e.owner, fake_client, "group", {"wake_prefix": ["/"]}, "home 0", False, markdown=False)
    assert "\nplugin\n" in page["text"] and any(item["id"] == plugin_node["id"] for item in page["items"])

    sent = []
    class FakeTickets:
        def catalog(self, route):
            return collect_catalog({"wake_prefix": ["/"]}, route.scene, handlers=e.handlers, plugins=e.plugins)
        def config(self, route):
            return {"wake_prefix": ["/"], "admins_id": []}
    event = SimpleNamespace(
        route=SimpleNamespace(scene="group"),
        bot=fake_client,
        send=lambda chain: sent.append(chain.chain[0].text),
    )
    async def send_async(chain):
        sent.append(chain.chain[0].text)
    event.send = send_async
    await deliver_navigation_menu(e.owner, event, {"node_command": "/v2menu", "command": "/v2menu kb home 0", "actor": "u1"}, FakeTickets())
    assert sent and 'show="plugin"' in sent[-1]
def test_catalog_marks_no_handler_as_menu_entry():
    handlers, plugins, add, _, _ = fixtures()
    add("v2menu", module="data.plugins.provider.main", method="menu")
    plugins["data.plugins.provider.main"].name = PLUGIN_NAME
    add("extra", module="data.plugins.ext.main", method="menu")
    plugins["data.plugins.ext.main"].name = "astrbot_plugin_qq_official_v2extensions"
    add("plain", module="data.plugins.other.main", method="menu")
    plugins["data.plugins.other.main"].name = "other-plugin"
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    assert not any(node["menu_entry"] for node in catalog["nodes"])
    assert catalog["panel_menu"]["command"] == "/v2menu"
    assert "/v2menu system 0" in render_help(catalog, DEFAULTS, "home 0")["text"]

def _menu_service(host, monkeypatch, settings, configs, *, bindings=None):
    handlers, plugins, _, _, _ = fixtures()
    for module, plugin in plugins.items():
        plugin.module_path = module
        plugin.plugin_id = "fixture-catalog:" + module
    monkeypatch.setattr("v2.commands.star_handlers_registry", HandlerList(handlers))
    seen = {}

    def get_config(umo=None):
        seen["umo"] = umo
        return configs(umo)

    def get(key):
        seen["key"] = key
        return {"applied": copy.deepcopy(settings)}

    def command_bindings(key):
        seen["bindings"] = key
        return dict(bindings or {})

    host.owner.context.get_config = get_config
    stars = list(host.owner.context.get_all_stars())
    host.owner.context.get_all_stars = lambda: [*stars, *plugins.values()]
    host.owner.store = type("Store", (), {"get": staticmethod(get), "command_bindings": staticmethod(command_bindings)})()
    host.owner.panels = None
    return ExtensionService(host), handlers, plugins, seen


def _expected(handlers, plugins, settings, query, *, admin, markdown=False):
    catalog = collect_catalog({"wake_prefix": ["/"], "admins_id": ["user-one"]}, "group", handlers=handlers, plugins=plugins)
    return {"text": render_help(catalog, copy.deepcopy(settings), query, admin=admin, markdown=markdown)["text"], "markdown": markdown}


async def test_menu_page_admin_comes_from_the_verified_source(monkeypatch):
    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    origin = "p:GroupMessage:group-one"

    def configs(umo=None):
        admins = ["user-one"] if umo == origin else []
        return {"wake_prefix": ["/"], "admins_id": admins}

    service, handlers, plugins, seen = _menu_service(host, monkeypatch, DEFAULTS, configs)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    plain = await service.menu_page(ref, "group", "system", {"unified_msg_origin": origin})
    assert plain == _expected(handlers, plugins, DEFAULTS, "system", admin=False)
    assert seen == {"umo": origin, "key": client.identity.settings_key}
    route = SessionRoute(client.identity.robot, "group", "group-one", "user-one")
    source = ReplySource(route, client.identity.generation, "message", "dispatch", None, "index", 100, 101)
    binding = host.binding({"owner_token": token})
    admin_ref = host.reference(client.identity, route, source, "user-one", binding=binding)
    other_ref = host.reference(client.identity, route, source, "other-user", binding=binding)
    admin_page = await service.menu_page(admin_ref, "group", "system", {"unified_msg_origin": origin})
    assert admin_page != plain
    assert admin_page == _expected(handlers, plugins, DEFAULTS, "system", admin=True)
    other_page = await service.menu_page(other_ref, "group", "system", {"unified_msg_origin": origin})
    assert other_page == _expected(handlers, plugins, DEFAULTS, "system", admin=False)
    default_page = await service.menu_page(admin_ref, "group", "system", {})
    assert default_page == _expected(handlers, plugins, DEFAULTS, "system", admin=False)
    markdown = await service.menu_page(admin_ref, "group", "md system", {"unified_msg_origin": origin})
    assert markdown == _expected(handlers, plugins, DEFAULTS, "system", admin=True, markdown=True)
    forced = await service.menu_page(admin_ref, "group", "md system", {"unified_msg_origin": origin, "plain": True})
    assert forced == _expected(handlers, plugins, DEFAULTS, "system", admin=True, markdown=False)


async def test_menu_page_rejects_keyboard_unbound_stale_and_self_reported_admin(monkeypatch):
    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)

    def configs(umo=None):
        return {"wake_prefix": ["/"], "admins_id": []}

    service, _, _, seen = _menu_service(host, monkeypatch, DEFAULTS, configs)
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    with pytest.raises(V2Error) as keyboard:
        await service.menu_page(ref, "group", "kb system", {"unified_msg_origin": "p:GroupMessage:group-one"})
    assert keyboard.value.code == "invalid_params"
    assert "key" not in seen
    def reject_keyboard(*args, **kwargs):
        raise AssertionError("menu_page must not issue a keyboard")

    monkeypatch.setattr("v2.extensions.keyboard.make_keyboard", reject_keyboard)
    await service.menu_page(ref, "group", "system")
    with pytest.raises(V2Error) as missing:
        await service.menu_page({"platform_id": "p", "generation": client.identity.generation}, "group", "")
    assert missing.value.code == "stale_owner"
    with pytest.raises(V2Error) as stale:
        await service.menu_page({**ref, "generation": "previous"}, "group", "")
    assert stale.value.code == "stale_generation"
    with pytest.raises(V2Error) as claimed:
        await service.menu_page(ref, "group", "system", {"admin": True})
    assert claimed.value.code == "invalid_params"
    with pytest.raises(V2Error) as flag:
        await service.menu_page(ref, "group", "", {"plain": 1})
    assert flag.value.code == "invalid_params"
    with pytest.raises(V2Error) as query:
        await service.menu_page(ref, "group", None)
    assert query.value.code == "invalid_params"
    route = SessionRoute(client.identity.robot, "group", "group-one", "user-one")
    source = ReplySource(route, client.identity.generation, "message", "dispatch", None, "index", 100, 101)
    signed = host.reference(client.identity, route, source, "user-one", binding=host.binding({"owner_token": token}))
    with pytest.raises(V2Error) as scene:
        await service.menu_page(signed, "c2c", "system")
    assert scene.value.code == "stale_source"


async def test_menu_page_filters_custom_pins_without_panel_service(monkeypatch):
    host, client = runtime()
    meta, consumer = publish(host)
    token = await bind(host, meta, consumer)
    handlers, plugins, _, _, _ = fixtures()
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    plugin_node = next(n for n in catalog["nodes"] if n["name"] == "plugin")
    sys_node = next(n for n in catalog["nodes"] if n["system"] and not n["group"])
    settings = copy.deepcopy(DEFAULTS)
    settings["panels"]["group"] = {"mode": "custom", "selected": [plugin_node["id"], sys_node["id"]]}

    service, _, _, seen = _menu_service(
        host, monkeypatch, settings, lambda umo=None: {"wake_prefix": ["/"], "admins_id": []},
        bindings={plugin_node["id"]: plugin_node["binding"], sys_node["id"]: "stale-binding"},
    )
    ref = {"platform_id": "p", "generation": client.identity.generation, "owner_token": token}
    home = await service.menu_page(ref, "group", "home 0")
    assert seen["bindings"] == client.identity.settings_key
    assert "\nplugin\n" in home["text"] and "\nhelp\n" not in home["text"]
