import asyncio
import builtins
import importlib
import json
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from astrbot.core.platform.register import (
    platform_cls_map,
    platform_registry,
    register_platform_adapter,
    unregister_platform_adapters_by_module,
)
from astrbot.core.star.context import Context
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope
from host_display import display_service
from test_onboarding import HostConfig

from v2 import PLATFORM_TYPE, PLUGIN_NAME
from v2.connection_config import INTENT_BOOL_FIELDS


@pytest.fixture
def plugin_module(monkeypatch):
    package = ModuleType("fixture_v2_plugin")
    package.__path__ = ["/plugin"]
    monkeypatch.setitem(sys.modules, package.__name__, package)
    original = builtins.__import__

    def guarded(name, globals=None, locals=None, fromlist=(), level=0):
        if (globals or {}).get("__name__", "").startswith(package.__name__):
            assert not any(part in name for part in ("qqofficial", "qqoffice_expand", "aiocqhttp", "qqbot_agent_sdk"))
        return original(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", guarded)
    module = importlib.import_module(package.__name__ + ".main")
    initialize = module.QQOfficialV2.initialize
    terminate = module.QQOfficialV2.terminate

    async def initialize_in_scope(owner):
        metadata = StarMetadata(name=PLUGIN_NAME, author="Astrhub", star_cls=owner)
        owner.fixture_metadata = metadata
        with plugin_scope(metadata.plugin_id), owner.context.service._lifecycle(metadata):
            await initialize(owner)
        metadata.initialized = True

    async def terminate_in_scope(owner):
        metadata = owner.fixture_metadata
        metadata.initialized = False
        owner.context.service._remove(metadata)
        with plugin_scope(metadata.plugin_id), owner.context.service._lifecycle():
            await terminate(owner)

    monkeypatch.setattr(module.QQOfficialV2, "initialize", initialize_in_scope)
    monkeypatch.setattr(module.QQOfficialV2, "terminate", terminate_in_scope)
    assert PLATFORM_TYPE not in platform_cls_map
    yield module
    for name in list(sys.modules):
        if name.startswith(package.__name__ + "."):
            sys.modules.pop(name)
    from astrbot.core.provider.register import llm_tools
    from astrbot.core.star.star import star_map, star_registry
    from astrbot.core.star.star_handler import star_handlers_registry
    star_map.pop(module.__name__, None)
    star_registry[:] = [m for m in star_registry if m.module_path != module.__name__]
    llm_tools.func_list[:] = [tool for tool in llm_tools.func_list
        if getattr(tool.handler, "__module__", None) != module.__name__ and tool.handler_module_path != module.__name__]
    for h in list(star_handlers_registry):
        if h.handler_module_path == module.__name__:
            star_handlers_registry.remove(h)


def context():
    value = HostConfig(Path(tempfile.mkdtemp(prefix="v2-host-")) / "config.json", {})
    value.update(platform=[], platform_settings={})
    value.save_config()
    ctx = SimpleNamespace(registered_web_apis=[], get_config=lambda unified_msg_origin=None: value)
    ctx.service = PluginServiceRegistry()
    ctx.get_all_stars = lambda: Context.get_all_stars(ctx)
    ctx.register_web_api = lambda *args: Context.register_web_api(ctx, *args)
    from astrbot.core.platform.manager import PlatformManager
    ctx.platform_manager = PlatformManager(value, asyncio.Queue())
    return ctx


async def test_import_activation_and_init_failure_ownership(plugin_module):
    ctx = context()
    sentinel = object()
    ctx.registered_web_apis.append((f"/{PLUGIN_NAME}/config", sentinel, ["GET"], "another owner"))
    owner = plugin_module.QQOfficialV2(ctx, {})
    with pytest.raises(RuntimeError) as exc:
        await owner.initialize()
    assert exc.value.code == "route_conflict"
    assert owner.stopping and owner.store.closed and not owner.instances
    assert PLATFORM_TYPE not in platform_cls_map
    assert ctx.registered_web_apis == [(f"/{PLUGIN_NAME}/config", sentinel, ["GET"], "another owner")]
    await owner.terminate()


async def test_initialization_failure_discards_staged_services(plugin_module, monkeypatch):
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    provide = ctx.service.provide

    def fail_after_provide(*registrations):
        provide(*registrations)
        raise RuntimeError("fixture registration failed")

    monkeypatch.setattr(ctx.service, "provide", fail_after_provide)
    with pytest.raises(RuntimeError, match="fixture registration failed"):
        await owner.initialize()
    assert not ctx.service.probe(owner.fixture_metadata.plugin_id, "qq-native")
    assert owner.stopping and owner.store.closed and PLATFORM_TYPE not in platform_cls_map


async def test_registration_uses_bundled_qq_logo(plugin_module):
    owner = plugin_module.QQOfficialV2(context(), {})
    await owner.initialize()
    try:
        metadata = next(item for item in platform_registry if item.name == PLATFORM_TYPE)
        assert metadata.logo_path == "assets/qq.png"
        logo = Path(plugin_module.__file__).parent / metadata.logo_path
        assert logo.is_file()
        assert logo.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        await owner.terminate()


async def test_platform_form_uses_chinese_labels_without_changing_config(plugin_module):
    baseline = await display_service(SimpleNamespace(astrbot_config={})).get_astrbot_config()
    sandbox_metadata = dict(baseline["metadata"]["platform_group"]["metadata"]["platform"]["items"]["is_sandbox"])
    owner = plugin_module.QQOfficialV2(context(), {})
    await owner.initialize()
    try:
        data = await display_service(SimpleNamespace(astrbot_config={})).get_astrbot_config()
        platform_meta = data["metadata"]["platform_group"]["metadata"]["platform"]
        items = platform_meta["items"]
        assert items["is_sandbox"] == sandbox_metadata and items["is_sandbox"]["type"] == "bool"
        for key in ("environment", "transport", "intents", "shard", "shard_mode"):
            assert items[key]["invisible"] is True
        for name in INTENT_BOOL_FIELDS:
            assert items[name]["type"] == "bool" and not items[name].get("invisible")
        translations = data["platform_i18n_translations"]
        for lang in ("zh-CN", "en-US"):
            fields = translations[lang]["platform_group"]["platform"][PLATFORM_TYPE]
            for name in INTENT_BOOL_FIELDS:
                assert fields[name]["description"] and fields[name]["hint"]
                text = f"{fields[name]['description']} {fields[name]['hint']}"
                for token in ("PUBLIC_GUILD_MESSAGES", "INTERACTION", "GROUP_AND_C2C_EVENT", "DIRECT_MESSAGE", "1<<"):
                    assert token not in text
        template = platform_meta["config_template"][PLATFORM_TYPE]
        if "logo_token" in items:
            assert items["logo_token"]["invisible"] is True
        else:
            assert template["logo_url"] == f"/api/v1/logos/platform/{PLATFORM_TYPE}"
        assert "onebot" not in items and "onebot" not in platform_meta["config_template"][PLATFORM_TYPE]
        assert platform_meta["config_template"][PLATFORM_TYPE]["shard_mode"] == "auto"
        assert "shard" not in platform_meta["config_template"][PLATFORM_TYPE]
    finally:
        await owner.terminate()


async def test_registration_collision_does_not_unregister_other_owner(plugin_module):
    class Other:
        pass
    register_platform_adapter(PLATFORM_TYPE, "fixture other")(Other)
    owner = plugin_module.QQOfficialV2(context(), {})
    try:
        with pytest.raises(ValueError):
            await owner.initialize()
        assert platform_cls_map[PLATFORM_TYPE] is Other and owner.store.closed
    finally:
        unregister_platform_adapters_by_module(Other.__module__)


async def test_startup_hooks_leave_platform_loading_to_host(plugin_module, config, caplog, capture_astrbot_logs):
    ctx = context()
    ctx.get_config()["platform"].append(config)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    try:
        ctx.get_registered_star = lambda name: owner.fixture_metadata
        manager = ctx.platform_manager
        # Another adapter can be present before the host reaches the QQ configuration.
        manager.platform_insts.append(SimpleNamespace(meta=lambda: SimpleNamespace(id="early", name="early")))
        attempts = []

        class CodedFailure(RuntimeError):
            code = "fixture_failure"

        async def fail_load(item):
            attempts.append(item["id"])
            if len(attempts) == 1:
                raise CodedFailure(item["secret"])
            raise RuntimeError(item["secret"])

        manager.load_platform = fail_load
        await owner.catalog_loaded(owner.fixture_metadata)
        assert attempts == []
        assert any("deferred platform restore" in record.getMessage() for record in caplog.records)
        await owner.host_ready()
        assert owner.catalog_ready and attempts == []

        ctx.get_config()["platform"].append(dict(config, id="disabled", enable=False))
        await owner.catalog_loaded(owner.fixture_metadata)
        assert attempts == [config["id"]]
        messages = [record.getMessage() for record in caplog.records]
        assert any(config["id"] in message and "fixture_failure" in message for message in messages)
        assert config["secret"] not in caplog.text

        await owner.catalog_loaded(owner.fixture_metadata)
        assert attempts == [config["id"], config["id"]]
        messages = [record.getMessage() for record in caplog.records]
        assert any(config["id"] in message and "RuntimeError" in message for message in messages)
        assert config["secret"] not in caplog.text
    finally:
        await owner.terminate()


async def test_plugin_loaded_after_host_start_restores_without_start_hook(plugin_module, config):
    ctx = context()
    ctx.get_config()["platform"].append(config)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    try:
        ctx.get_registered_star = lambda name: owner.fixture_metadata
        manager = ctx.platform_manager
        manager.platform_insts.append(SimpleNamespace(meta=lambda: SimpleNamespace(id="webchat", name="webchat")))
        attempts = []

        async def load_platform(item):
            attempts.append(item["id"])

        manager.load_platform = load_platform
        await owner.catalog_loaded(owner.fixture_metadata)
        assert not owner.catalog_ready and attempts == [config["id"]]
    finally:
        await owner.terminate()


async def test_constructor_ignores_unknown_settings_fields(plugin_module, config):
    config["id"] = "unknown-settings-fields"
    owner = plugin_module.QQOfficialV2(context(), {})
    await owner.initialize()
    try:
        models = importlib.import_module(plugin_module.__package__ + ".v2.models")
        key = models.InstanceKey.from_config(config).settings_key
        owner.store.mutate(key, 0, "fixture", operation="save", patch={"title": "test"})
        stored = owner.store.get(key)
        for name in ("draft", "applied"):
            stored[name]["extensions"].update(
                typing_enabled=True, management_writes=True, future_option={"ignored": True}
            )
            stored[name]["future_top_level"] = True
            stored[name]["layout"]["home"]["future_layout_field"] = True
            stored[name]["scene_overrides"]["future_scene"] = {}
            stored[name]["panels"]["future_scene"] = {}
            stored[name]["panels"]["group"]["future_panel_field"] = True
        with owner.store.db:
            owner.store.db.execute(
                "UPDATE settings SET draft=?, applied=? WHERE key=?",
                (json.dumps(stored["draft"]), json.dumps(stored["applied"]), key),
            )

        instance = owner.adapter_class(config, {}, asyncio.Queue())

        assert instance.local_settings["extensions"]["typing_enabled"] is True
        assert "management_writes" not in instance.local_settings["extensions"]
        assert "future_option" not in instance.local_settings["extensions"]
        assert "future_top_level" not in instance.local_settings
        assert "future_layout_field" not in instance.local_settings["layout"]["home"]
        assert "future_scene" not in instance.local_settings["scene_overrides"]
        assert "future_scene" not in instance.local_settings["panels"]
        assert "future_panel_field" not in instance.local_settings["panels"]["group"]
        assert instance in owner.instances
        raw = owner.store.db.execute("SELECT draft, applied FROM settings WHERE key=?", (key,)).fetchone()
        assert all(json.loads(body)["extensions"]["management_writes"] for body in raw)
        assert all(json.loads(body)["extensions"]["future_option"] == {"ignored": True} for body in raw)
        assert all(json.loads(body)["future_top_level"] for body in raw)
    finally:
        await owner.terminate()


async def test_constructor_failure_has_no_owned_instance(plugin_module, config):
    config["id"] = "constructor-failure-fixture"
    owner = plugin_module.QQOfficialV2(context(), {})
    await owner.initialize()
    try:
        with pytest.raises(RuntimeError):
            owner.adapter_class({**config, "secret": ""}, {}, asyncio.Queue())
        assert not owner.instances
        models = importlib.import_module(plugin_module.__package__ + ".v2.models")
        key = models.InstanceKey.from_config(config).settings_key
        owner.store.mutate(key, 0, "fixture", operation="save", patch={"title": "test"})
        owner.store.db.execute("UPDATE settings SET applied='broken' WHERE key=?", (key,))
        owner.store.db.commit()
        with pytest.raises(RuntimeError) as exc:
            owner.adapter_class(config, {}, asyncio.Queue())
        assert exc.value.code == "settings_corrupt" and not owner.instances
    finally:
        await owner.terminate()


@pytest.mark.parametrize("count", [1, 2, 10, 50, 100])
async def test_multi_instance_and_event_cleanup(plugin_module, config, count, monkeypatch, qq_reject_server):
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
    from astrbot.core.platform.message_session import MessageSession
    from astrbot.core.platform.message_type import MessageType
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    try:
        from test_transport_http import MappedSession
        http_module = importlib.import_module(plugin_module.__package__ + ".v2.transport.http")
        monkeypatch.setattr(http_module.HTTPTransport, "_make_session", lambda self: MappedSession(qq_reject_server[0]))
        for index in range(count):
            cfg = {**config, "id": f"instance{index}", "appid": f"app{index}"}
            ctx.get_config()["platform"].append(cfg)
            owner.adapter_class(cfg, {}, asyncio.Queue())
        assert len(owner.instances) == count
        instance = next(iter(owner.instances))
        with pytest.raises(RuntimeError) as exc:
            owner.adapter_class(dict(instance.config), {}, asyncio.Queue())
        assert exc.value.code == "duplicate_receiver"
        failures = await asyncio.gather(*(asyncio.create_task(i.run()) for i in owner.instances), return_exceptions=True)
        assert all(isinstance(e, RuntimeError) and e.code == "qq_api_error" for e in failures)
        assert len(qq_reject_server[1]) == count
        assert all(i.http.session.closed and i.ingress.worker.done() for i in owner.instances)
        module = importlib.import_module(plugin_module.__package__ + ".v2.models")
        route = module.SessionRoute(instance.identity.robot, "group", "group", "user")
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.self_id = "observed-bot-id"
        msg.sender = MessageMember("user")
        msg.message_str = "fixture"
        msg.message = []
        msg.message_id = "actual-message"
        msg.group_id = "group"
        msg.session_id = route.encode()
        msg.raw_message = {"id": "outer-event", "d": {"id": "actual-message"}}
        event = instance.create_event(msg)
        assert event.bot.api is event.bot and event.qq is event.bot.qq
        assert event.get_platform_name() == PLATFORM_TYPE
        assert event.raw_data["id"] == "outer-event"
        message_chain = MessageChain()
        assert instance.sender.closed and instance.consumer.task.done()
        assert instance.streaming.closed and instance.typing.closed and not instance.typing.jobs
        assert instance.media.closed and not instance.media.tasks
        assert await event.send_typing() is None
        await event.stop_typing()
        for operation, expected in ((lambda: event.send(message_chain), "service_stopped"),
                                    (lambda: event.send_streaming(None), "service_stopped"),
                                    (lambda: event.bot.qq.typing(event.route.scene, event.route.target), "service_stopped"),
                                    (lambda: instance.send_by_session(event.session, message_chain), "service_stopped")):
            with pytest.raises(RuntimeError) as exc:
                await operation()
            assert exc.value.code == expected
        assert not event._has_send_oper and len(qq_reject_server[1]) == count
        other_session = MessageSession("another", msg.type, route.encode())
        with pytest.raises(RuntimeError) as exc:
            await instance.send_by_session(other_session, message_chain)
        assert exc.value.code == "identity_mismatch"
        await owner.terminate()
        assert not owner.instances and owner.store.closed and not ctx.registered_web_apis
        with pytest.raises(RuntimeError) as exc:
            await event.bot.get_status()
        assert exc.value.code == "stale_generation"
        await owner.terminate()
    finally:
        await owner.terminate()


async def test_plugin_shutdown_survives_management_cancellation(plugin_module):
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    entered, release = asyncio.Event(), asyncio.Event()
    async def slow_close():
        entered.set()
        await release.wait()
    owner.onboarding = SimpleNamespace(close=slow_close)
    caller = asyncio.create_task(owner.terminate())
    try:
        await entered.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert owner.stopping and not ctx.registered_web_apis
        release.set()
        await owner.terminate()
        assert owner.store.closed and owner.inbox.closed and not owner.instances
        assert PLATFORM_TYPE not in platform_cls_map and owner._termination.done()
    finally:
        release.set()
        await owner.terminate()


async def test_instance_shutdown_survives_reload_cancellation(plugin_module, config):
    ctx = context()
    ctx.get_config()["platform"].append(dict(config))
    owner = plugin_module.QQOfficialV2(ctx, {})
    await owner.initialize()
    instance = owner.adapter_class(ctx.get_config()["platform"][0], {}, asyncio.Queue())
    entered, release = asyncio.Event(), asyncio.Event()
    class Session:
        closed = False
        async def close(self):
            entered.set()
            await release.wait()
            self.closed = True
    session = Session()
    instance.http._factory = lambda: session
    instance.http.start()
    caller = asyncio.create_task(instance.terminate())
    try:
        await entered.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        release.set()
        await instance.terminate()
        assert session.closed and instance.ingress.stopped and not owner.instances
        assert instance._resource_closing.done() and instance._termination.done()
        assert not owner.stopping and platform_cls_map[PLATFORM_TYPE] is owner.adapter_class
        with pytest.raises(RuntimeError) as exc:
            await instance.get_client().get_status()
        assert exc.value.code == "stale_generation"
    finally:
        release.set()
        await owner.terminate()
