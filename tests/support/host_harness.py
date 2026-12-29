import asyncio
import copy
import importlib
import json
import pkgutil
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from astrbot.core.platform.register import platform_cls_map
from astrbot.core.star.context import Context
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

import v2 as root_v2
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
        Path(self.config_path).write_text(json.dumps(self))


def _alias_v2_modules(package_name):
    modules = [root_v2]
    modules.extend(
        importlib.import_module(info.name)
        for info in pkgutil.walk_packages(root_v2.__path__, root_v2.__name__ + ".")
    )
    prefix_length = len(root_v2.__name__)
    for module in modules:
        suffix = module.__name__[prefix_length:]
        sys.modules[package_name + ".v2" + suffix] = module


_context_tmp_path_factory = None

@pytest.fixture(scope="session")
def plugin_module(tmp_path_factory):
    global _context_tmp_path_factory
    _context_tmp_path_factory = tmp_path_factory
    package_name = "fixture_v2_plugin"
    package = ModuleType(package_name)
    package.__path__ = ["/plugin"]
    sys.modules[package_name] = package
    _alias_v2_modules(package_name)
    module = importlib.import_module(package_name + ".main")
    raw_initialize = module.QQOfficialV2.initialize
    raw_terminate = module.QQOfficialV2.terminate

    async def start_owner(owner):
        metadata = StarMetadata(name=PLUGIN_NAME, author="Astrhub", star_cls=owner)
        owner.fixture_metadata = metadata
        with plugin_scope(metadata.plugin_id), owner.context.service._lifecycle(metadata):
            await raw_initialize(owner)
        metadata.initialized = True
        return owner

    async def terminate_owner(owner):
        metadata = owner.fixture_metadata
        metadata.initialized = False
        owner.context.service._remove(metadata)
        with plugin_scope(metadata.plugin_id), owner.context.service._lifecycle():
            await raw_terminate(owner)

    async def cleanup(owner):
        await terminate_owner(owner)

    module.raw_initialize = raw_initialize
    module.raw_terminate = raw_terminate
    module.start_owner = start_owner
    module.terminate_owner = terminate_owner
    module.cleanup = cleanup
    assert PLATFORM_TYPE not in platform_cls_map
    return module


def context(tmp_path=None, *, tmp_path_factory=None):
    if tmp_path_factory is not None:
        root = tmp_path_factory.mktemp("v2-host")
    elif tmp_path is not None:
        root = Path(tmp_path)
    elif _context_tmp_path_factory is not None:
        root = _context_tmp_path_factory.mktemp("v2-host")
    else:
        raise TypeError("context requires pytest tmp_path or tmp_path_factory")
    value = HostConfig(Path(root) / "config.json", {})
    value.update(platform=[], platform_settings={})
    value.save_config()
    ctx = SimpleNamespace(registered_web_apis=[], get_config=lambda unified_msg_origin=None: value)
    ctx.service = PluginServiceRegistry()
    ctx.get_all_stars = lambda: Context.get_all_stars(ctx)
    ctx.register_web_api = lambda *args: Context.register_web_api(ctx, *args)
    from astrbot.core.platform.manager import PlatformManager
    ctx.platform_manager = PlatformManager(value, asyncio.Queue())
    return ctx
