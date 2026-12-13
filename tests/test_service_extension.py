"""Command catalog reads stay on the existing catalog JSON and instance binding."""

import inspect
from types import SimpleNamespace
from typing import Protocol

import pytest
from astrbot.api.star import Star, service_contract
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

from v2.client import V2Client
from v2.commands import collect_catalog
from v2.errors import V2Error
from v2.messaging.convert import ReplySource
from v2.models import InstanceKey, RobotKey, SessionRoute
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

    expected_names = {"command_catalog", "menu_page", "send_menu_keyboard", "routed_catalogs", "observed_targets"}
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
    from test_messaging_state import NOW, chat_payload
    from v2.messaging.convert import convert_chat
    from v2.messaging.store import MESSAGE_POLICY_DEFAULTS, MessageStore
    from v2.protocol import RawEnvelope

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
