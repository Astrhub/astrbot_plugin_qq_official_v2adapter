import asyncio
import builtins
import copy
import importlib
import json
import sys
import tempfile
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from astrbot.core.platform.register import platform_cls_map
from astrbot.core.star.context import Context
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

from v2 import PLATFORM_TYPE, PLUGIN_NAME


class HostConfig(dict):
    def __init__(self, path, config):
        super().__init__({"platform": [copy.deepcopy(config)], "other_setting": "preserve"})
        self.config_path, self.saves, self.fail = str(path), 0, False
        self.save_config()

    def save_config(self):
        if self.fail:
            raise OSError("simulated disk full")
        self.saves += 1
        from pathlib import Path
        Path(self.config_path).write_text(json.dumps(self))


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
