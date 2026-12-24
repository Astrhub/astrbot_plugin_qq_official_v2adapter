import copy
import json
from types import SimpleNamespace

import pytest
from astrbot.core.star.filter.command import CommandFilter, GreedyStr
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.filter.platform_adapter_type import (
    PlatformAdapterType,
    PlatformAdapterTypeFilter,
)
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata
from qq_v2_sdk import V2Error

from v2.commands import (
    PANEL_MENU_DESCRIPTION,
    PANEL_MENU_ID,
    collect_catalog,
    layout_preview,
    official_length,
    panel_preview,
    validate_panel_payload,
)
from v2.settings import (
    DEFAULTS,
    SettingsStore,
    effective_layout,
    merge_patch,
    validate_settings,
)


def test_draft_apply_conflict_recovery(tmp_path):
    path = tmp_path / "config.db"
    first, second = SettingsStore(path), SettingsStore(path)
    try:
        before = first.get("a")
        assert before["revision"] == 0
        saved = first.mutate("a", 0, "alice", operation="save", patch={"title": "changed"})
        assert saved["draft"]["title"] == "changed" and saved["applied"]["title"] != "changed"
        with pytest.raises(V2Error) as exc:
            second.mutate("a", 0, "bob", operation="save", patch={"title": "lost"})
        assert exc.value.code == "config_conflict"
        applied = first.mutate("a", 1, "alice", operation="apply")
        assert applied["applied"]["title"] == "changed" and applied["remote_state"] == "not_implemented"
        assert first.get("different-robot")["revision"] == 0
        first.close()
        first = SettingsStore(path)
        assert first.get("a")["applied_revision"] == 1
        current = first.mutate("a", 1, "alice", operation="save", patch={"title": "new"})
        current = first.mutate("a", current["revision"], "alice", operation="discard")
        assert current["draft"]["title"] == "changed"
        current = first.mutate("a", current["revision"], "alice", operation="restore", restore_revision=2)
        assert current["draft"]["title"] == "new"
        for n in range(25):
            current = first.mutate("a", current["revision"], "alice", operation="save", patch={"title": str(n)})
        assert len(first.versions("a")) == 20
        first.db.execute("UPDATE settings SET draft='bad' WHERE key='a'")
        first.db.commit()
        with pytest.raises(V2Error) as exc:
            first.get("a")
        assert exc.value.code == "settings_corrupt"
    finally:
        first.close()
        second.close()



@pytest.mark.parametrize("operation", ["defaults", "restore"])
def test_menu_recovery_keeps_applied_runtime_policy(tmp_path, operation):
    store = SettingsStore(tmp_path / "config.db")
    try:
        store.apply_runtime_policy("a", 0, "alice", {"panel_writes": True})
        store.mutate("a", 1, "alice", operation="save",
                     patch={"title": "old menu", "extensions": {"ticket_ttl": 45}})
        policy = {"typing_enabled": True, "media_max_bytes": 8000000, "stream_timeout": 75,
                  "panel_writes": False}
        store.apply_runtime_policy("a", 2, "alice", policy)
        store.mutate("a", 3, "alice", operation="save",
                     patch={"title": "current menu", "extensions": {"ticket_ttl": 200}})
        restored = store.mutate("a", 4, "alice", operation=operation, restore_revision=2)
        draft = restored["draft"]
        assert draft["title"] == ("old menu" if operation == "restore" else DEFAULTS["title"])
        assert draft["extensions"]["ticket_ttl"] == (45 if operation == "restore" else DEFAULTS["extensions"]["ticket_ttl"])
        assert policy.items() <= draft["extensions"].items()
        active = store.mutate("a", restored["revision"], "alice", operation="apply")
        assert policy.items() <= active["applied"]["extensions"].items()
    finally:
        store.close()


def test_runtime_policy_applies_without_applying_command_draft(tmp_path):
    store = SettingsStore(tmp_path / "config.db")
    try:
        saved = store.mutate("a", 0, "alice", operation="save", patch={"title": "pending command"})
        before = store.get("a")
        applied = store.apply_runtime_policy(
            "a", saved["revision"], "alice",
            {"media_max_bytes": 12345, "typing_enabled": True, "future_runtime_option": None,
             "keyboard_enabled": True, "ticket_ttl": None},
        )
        assert applied["draft"]["title"] == "pending command"
        assert applied["applied"]["title"] != "pending command"
        assert applied["draft"]["extensions"]["media_max_bytes"] == 12345
        assert applied["applied"]["extensions"]["typing_enabled"] is True
        assert "future_runtime_option" not in applied["draft"]["extensions"]
        assert "future_runtime_option" not in applied["applied"]["extensions"]
        for key in ("keyboard_enabled", "ticket_ttl"):
            assert applied["draft"]["extensions"][key] == before["draft"]["extensions"][key]
            assert applied["applied"]["extensions"][key] == before["applied"]["extensions"][key]
        assert applied["state"] == "draft"
        with pytest.raises(V2Error) as error:
            store.apply_runtime_policy("a", saved["revision"], "bob", {"typing_enabled": True})
        assert error.value.code == "config_conflict"
    finally:
        store.close()

@pytest.mark.parametrize("patch", [{"schema_version": 3}, {"layout": {"home": {"page_size": 0}}},
                                     {"layout": {"home": {"columns": 6}}}, {"layout": {"home": {"style": "<script>"}}},
                                     {"title": ""}, {"layout": {"home": {"show_description": 1}}}])
def test_settings_reject_missing_and_invalid(patch):
    with pytest.raises(V2Error):
        validate_settings(merge_patch(DEFAULTS, patch))


def fixtures():
    handlers, plugins = [], {}

    def add(name, *, module="astrbot.builtin_stars.builtin_commands.main", method=None, parent=None, group=False):
        async def fn(self, event):
            raise AssertionError("metadata reads must never execute a command")
        method = method or name
        md = StarHandlerMetadata(EventType.AdapterMessageEvent, module + "_" + method, method, module, fn, [], "description")
        command = CommandGroupFilter(name, parent_group=parent) if group else CommandFilter(name, alias={name + "alias"}, handler_md=md,
                          parent_command_names=parent.get_complete_command_names() if parent else None)
        if parent:
            parent.add_sub_command_filter(command)
        md.event_filters = [command]
        handlers.append(md)
        plugins[module] = SimpleNamespace(name=module, activated=True,
                                           star_cls=object(), reserved=module.startswith("astrbot.builtin_stars."))
        return md, command

    add("help")
    parent_md, parent = add("admin", group=True)
    parent_md.event_filters.append(PermissionTypeFilter(PermissionType.ADMIN))
    child_md, child = add("child", parent=parent)
    child.handler_params = {"required_optional": int | None, "default": 3, "token": "do-not-leak", "rest": GreedyStr}
    add("plugin", module="data.plugins.sample.main")
    return handlers, plugins, add, child_md, child


def test_catalog_groups_permissions_params_and_rename():
    handlers, plugins, add, child_md, child = fixtures()
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    node = next(n for n in catalog["nodes"] if n["id"] == child_md.handler_full_name)
    assert node["name"] == "admin child" and node["parent"]
    assert node["permission"] == ["admin"]
    assert node["parameters"][0]["required"] is True
    assert node["parameters"][-1]["greedy"] and not node["parameters"][-1]["required"]
    assert "do-not-leak" not in json.dumps(catalog)
    assert node["parameters"][1]["default"] == 3
    selected = copy.deepcopy(DEFAULTS)
    selected["panels"]["group"] = {"mode": "custom", "selected": [child_md.handler_full_name]}
    child.command_name = "renamed"
    child._cmpl_cmd_names = None
    new_catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    preview = panel_preview(new_catalog, selected)
    assert preview["slots"] == 2 and preview["items"][0]["name"] == "/admin renamed"
    assert not preview["publishable"]
    assert new_catalog["version"] != catalog["version"]
    child_md.enabled = False
    assert panel_preview(collect_catalog({}, "group", handlers=handlers, plugins=plugins), selected)["issues"]


def test_catalog_respects_platform_plugin_builtin_and_conflicts():
    handlers, plugins, add, _, _ = fixtures()
    md, _ = add("restricted", module="data.plugins.restricted.main")
    md.event_filters.append(PlatformAdapterTypeFilter(PlatformAdapterType.QQOFFICIAL))
    add("help", module="data.plugins.conflict.main")
    catalog = collect_catalog({}, "group", handlers=handlers, plugins=plugins)
    assert next(n for n in catalog["nodes"] if n["id"] == md.handler_full_name)["reasons"] == ["platform_filter_mismatch"]
    assert all(not n["enabled"] for n in catalog["nodes"] if n["name"] == "help")
    filtered = collect_catalog({"plugin_set": [], "disable_builtin_commands": True}, "group", handlers=handlers, plugins=plugins)
    assert all(not n["enabled"] for n in filtered["nodes"])


def test_default_selection_counts_pins_and_does_not_truncate():
    handlers, plugins, add, _, _ = fixtures()
    for n in range(22):
        add(f"system{n}")
    for n in range(110):
        add(f"plugin{n}", module=f"data.plugins.p{n}.main")
    add("averylongcommand")
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    preview = panel_preview(catalog, DEFAULTS)
    assert preview["slots"] == 27
    assert "panel_items_over_20" in preview["issues"]
    assert any(i["name"] == "/averylongcommand" for i in preview["items"])
    assert not any(i["name"] == "/plugin109" for i in preview["items"])
    settings = copy.deepcopy(DEFAULTS)
    settings["layout"]["home"].update(page_size=21, columns=1)
    all_ids = []
    first = layout_preview(catalog, settings)
    for page in range(first["pages"]):
        current = layout_preview(catalog, settings, page=page)
        assert len(current["items"]) + 4 <= 5
        all_ids.extend(n["id"] for n in current["items"])
    assert len(all_ids) == len(set(all_ids)) == first["total"]
    settings["scene_overrides"] = {"group": {"home": {"columns": 5}}}
    settings["node_overrides"] = {"x": {"page_size": 3}}
    layout, sources = effective_layout(settings, "group", "home", "x")
    assert layout["columns"] == 5 and layout["page_size"] == 3
    assert sources["columns"] == "scene" and sources["page_size"] == "node"


@pytest.mark.parametrize("change", ["count", "name", "desc", "targets", "scene", "total"])
def test_official_panel_limits(change):
    payload = {"scope": "group", "panel": {"items": [{"type": "command", "name": "七个汉字正好哦"}]}}
    assert validate_panel_payload(payload)
    existing = 0
    if change == "count":
        payload["panel"]["items"] *= 21
    if change == "name":
        payload["panel"]["items"][0]["name"] += "多"
    if change == "desc":
        payload["panel"]["items"][0]["desc"] = "中" * 16
    if change == "targets":
        payload.update(target_type="specific", user_openids=["user"])
    if change == "scene":
        payload.update(scope="channel", target_type="specific")
    if change == "total":
        existing = 20
    with pytest.raises(V2Error):
        validate_panel_payload(payload, existing_panels=existing)


def test_panel_menu_identity_is_stable_without_a_handler():
    handlers, plugins, _, _, _ = fixtures()
    assert all(plugin.name != "astrbot_plugin_qq_official_v2extensions" for plugin in plugins.values())
    without = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    menu = without["panel_menu"]
    assert menu["kind"] == "panel_menu" and menu["executable"] is False and "binding" not in menu
    assert menu["scene"] == "group" and menu["command"] == "/v2menu" and menu["id"] == PANEL_MENU_ID
    assert menu["description"] == PANEL_MENU_DESCRIPTION and menu["enabled"] is True and menu["issue"] is None
    assert menu["id"] not in {node["id"] for node in without["nodes"]}
    assert not any(node["menu_entry"] for node in without["nodes"])
    repeated = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    assert repeated["panel_menu"] == menu and repeated["version"] == without["version"]
    prefixed = collect_catalog({"wake_prefix": ["!"]}, "c2c", handlers=handlers, plugins=plugins)
    assert prefixed["panel_menu"]["id"] == PANEL_MENU_ID
    assert prefixed["panel_menu"]["scene"] == "c2c" and prefixed["panel_menu"]["command"] == "!v2menu"
    assert prefixed["version"] != without["version"]
    longer = collect_catalog({"wake_prefix": ["!!!!!!!!!"]}, "group", handlers=handlers, plugins=plugins)
    assert longer["panel_menu"]["enabled"] is False and longer["panel_menu"]["id"] == PANEL_MENU_ID
    assert longer["panel_menu"]["issue"] == f"name_too_long:{PANEL_MENU_ID}"
    preview = panel_preview(without, DEFAULTS)
    assert "menu_entry_unavailable_or_ambiguous" not in preview["issues"]
    assert preview["items"][-1]["id"] == PANEL_MENU_ID
    assert preview["items"][-1]["name"] == "/v2menu"
    assert [item["name"] for item in preview["items"]].count("/v2menu") == 1
    desc = preview["items"][-1]["desc"]
    assert PANEL_MENU_DESCRIPTION.startswith(desc) and official_length(desc) <= 30
    assert desc == PANEL_MENU_DESCRIPTION or official_length(PANEL_MENU_DESCRIPTION[:len(desc) + 1]) > 30
    blocked = panel_preview(longer, DEFAULTS)
    assert f"name_too_long:{PANEL_MENU_ID}" in blocked["issues"]
    assert all(item["id"] != PANEL_MENU_ID for item in blocked["items"])
    c2c = panel_preview(prefixed, DEFAULTS)
    assert c2c["items"][-1]["name"] == "!v2menu" and c2c["items"][-1]["id"] == PANEL_MENU_ID
    assert "menu_entry_unavailable_or_ambiguous" not in c2c["issues"]


def test_panel_writes_legacy_normalization_and_standalone_bindings(tmp_path):
    from v2.commands import capture_bindings, filter_pins
    from v2.models import InstanceKey, RobotKey

    legacy = copy.deepcopy(DEFAULTS)
    legacy["extensions"].pop("panel_writes")
    before = copy.deepcopy(legacy)
    normalized = validate_settings(legacy)
    assert legacy == before
    assert normalized["extensions"]["panel_writes"] is False

    with_roots = copy.deepcopy(legacy)
    with_roots["extensions"]["media_roots"] = ["/unused"]
    before_roots = copy.deepcopy(with_roots)
    normalized_roots = validate_settings(with_roots)
    assert with_roots == before_roots
    assert "media_roots" not in normalized_roots["extensions"]
    assert normalized_roots["extensions"]["panel_writes"] is False

    store = SettingsStore(tmp_path / "bindings.db")
    try:
        saved = store.mutate("k", 0, "alice", operation="save", patch={"title": "pending"})
        applied = store.apply_runtime_policy("k", saved["revision"], "alice", {"panel_writes": True})
        assert applied["applied"]["extensions"]["panel_writes"] is True
        assert applied["applied"]["title"] == DEFAULTS["title"]
        with pytest.raises(V2Error) as null_err:
            store.validate_runtime_policy("k", applied["revision"], {"panel_writes": None})
        assert null_err.value.code == "invalid_settings"
        with pytest.raises(V2Error) as type_err:
            store.validate_runtime_policy("k", applied["revision"], {"panel_writes": "yes"})
        assert type_err.value.code == "invalid_settings"

        handlers, plugins, _, _, _ = fixtures()
        context = SimpleNamespace(get_config=lambda umo=None: {"wake_prefix": ["/"]}, get_all_stars=lambda: list(plugins.values()))
        identity = InstanceKey("k", RobotKey("app"))
        # Key stored bindings match identity.settings_key.
        cat = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
        plugin_node = next(n for n in cat["nodes"] if n["name"] == "plugin")
        custom = copy.deepcopy(DEFAULTS)
        custom["panels"]["group"] = {"mode": "custom", "selected": [plugin_node["id"], PANEL_MENU_ID]}

        with pytest.raises(V2Error) as unconfirmed:
            capture_bindings(context, store, identity, custom, confirm=False, catalog_fn=lambda *a, **kw: cat)
        assert unconfirmed.value.code == "command_binding_confirmation"

        bindings = capture_bindings(context, store, identity, custom, confirm=True, catalog_fn=lambda *a, **kw: cat)
        assert bindings == {plugin_node["id"]: plugin_node["binding"]}
        key = identity.settings_key
        s_rev = store.mutate(key, 0, "alice", operation="save", patch={"panels": custom["panels"]})["revision"]
        store.mutate(key, s_rev, "alice", operation="apply", bindings=bindings)
        assert store.command_bindings(key) == bindings

        kept = filter_pins(store, key, custom, cat)
        assert kept["panels"]["group"]["selected"] == [plugin_node["id"]]
        drifted = copy.deepcopy(cat)
        drifted["nodes"] = [{**n, "binding": "drifted"} if n["id"] == plugin_node["id"] else n for n in cat["nodes"]]
        assert filter_pins(store, key, custom, drifted)["panels"]["group"]["selected"] == []
    finally:
        store.close()
