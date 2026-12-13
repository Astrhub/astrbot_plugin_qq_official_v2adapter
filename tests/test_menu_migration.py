"""Plain v2menu stays on the extension; the provider keeps the keyboard bridge and menu_page checks."""

import copy
import inspect
from types import SimpleNamespace

import pytest
from astrbot.core.provider.register import llm_tools
from astrbot.core.star.filter.button_action import ButtonActionFilter
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.star_handler import star_handlers_registry
from test_lifecycle import plugin_module as plugin_module
from test_service_extension import bind, publish, runtime
from test_settings_commands import fixtures

from v2.commands import collect_catalog
from v2.errors import V2Error
from v2.help import render_help
from v2.messaging.convert import ReplySource
from v2.models import SessionRoute
from v2.services.extension import ExtensionService, QQExtension
from v2.settings import DEFAULTS


class HandlerList(list):
    def get_handler_by_full_name(self, name):
        for handler in self:
            if handler.handler_full_name == name:
                return handler
        return None


def test_menu_page_matches_the_contract():
    declaration = vars(QQExtension)["menu_page"]
    assert inspect.iscoroutinefunction(declaration) and declaration.__doc__
    assert inspect.signature(ExtensionService.menu_page) == inspect.signature(declaration)
    assert "admin" not in inspect.signature(declaration).parameters


def test_provider_menu_bridge_is_keyboard_only(plugin_module):
    module = plugin_module.__name__
    owned = [handler for handler in star_handlers_registry if handler.handler_module_path == module]
    menu = next(handler for handler in owned if handler.handler_name == "menu")
    assert any(isinstance(item, CommandFilter) and item.command_name == "v2menu" for item in menu.event_filters)
    assert any(type(item).__name__ == "V2Only" for item in menu.event_filters)
    assert any(type(item).__name__ == "MenuKeyboard" for item in menu.event_filters)
    assert any(handler.handler_name == "owned_button" and any(isinstance(item, ButtonActionFilter)
               for item in handler.event_filters) for handler in owned)
    assert not any(tool.name.startswith("qq_v2_") for tool in llm_tools.func_list)

    def message(text):
        return SimpleNamespace(get_message_str=lambda: text, get_platform_name=lambda: "qq_official_v2")

    keyboard = plugin_module.MenuKeyboard()
    assert keyboard.filter(message("v2menu kb"), {}) is True
    assert keyboard.filter(message("v2menu  kb home 0"), {}) is True
    assert keyboard.filter(message("v2menu"), {}) is False
    assert keyboard.filter(message("v2menu system"), {}) is False
    assert keyboard.filter(message("v2menu md system"), {}) is False
    assert keyboard.filter(message("v2menu kbhome"), {}) is False
    assert plugin_module.V2Only().filter(message("v2menu system"), {}) is True


async def test_provider_menu_handler_sends_only_keyboard_queries(plugin_module, monkeypatch):
    calls = []

    async def fake_send(owner, event, query):
        calls.append(query)

    monkeypatch.setattr(plugin_module, "send_help", fake_send)
    owner = plugin_module.QQOfficialV2.__new__(plugin_module.QQOfficialV2)
    await owner.menu(SimpleNamespace(), "system")
    await owner.menu(SimpleNamespace(), "md system")
    await owner.menu(SimpleNamespace(), "")
    await owner.menu(SimpleNamespace(), "kb home 0")
    assert calls == ["kb home 0"]


def test_menu_entry_stays_on_the_provider_handler():
    handlers, plugins, add, _, _ = fixtures()
    ext_md, _ = add("extra", module="data.plugins.ext.main", method="menu")
    plugins["data.plugins.ext.main"].name = "astrbot_plugin_qq_official_v2extensions"
    other_md, _ = add("plain", module="data.plugins.other.main", method="menu")
    plugins["data.plugins.other.main"].name = "other-plugin"
    catalog = collect_catalog({"wake_prefix": ["/"]}, "group", handlers=handlers, plugins=plugins)
    entries = {node["id"] for node in catalog["nodes"] if node["menu_entry"]}
    fixture_menu = next(node["id"] for node in catalog["nodes"] if node["name"] == "v2menu")
    assert entries == {fixture_menu}
    assert ext_md.handler_full_name not in entries
    assert other_md.handler_full_name not in entries


def _menu_service(host, monkeypatch, settings, configs):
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

    def filter_pins(instance, value, catalog):
        seen["pins"] = True
        page = copy.deepcopy(value)
        page["title"] = "过滤后的菜单"
        return page

    host.owner.context.get_config = get_config
    stars = list(host.owner.context.get_all_stars())
    host.owner.context.get_all_stars = lambda: [*stars, *plugins.values()]
    host.owner.store = type("Store", (), {"get": staticmethod(get)})()
    host.owner.panels = type("Panels", (), {"filter_pins": staticmethod(filter_pins)})()
    return ExtensionService(host), handlers, plugins, seen


def _expected(handlers, plugins, settings, query, *, admin, markdown=False):
    catalog = collect_catalog({"wake_prefix": ["/"], "admins_id": ["user-one"]}, "group", handlers=handlers, plugins=plugins)
    page_settings = copy.deepcopy(settings)
    page_settings["title"] = "过滤后的菜单"
    return {"text": render_help(catalog, page_settings, query, admin=admin, markdown=markdown)["text"], "markdown": markdown}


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
    assert seen == {"umo": origin, "key": client.identity.settings_key, "pins": True}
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
