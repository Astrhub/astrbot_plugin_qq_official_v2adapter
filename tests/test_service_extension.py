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
from v2.services.group_tools import GroupToolsService, QQGroupTools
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
    assert [contract for contract, _ in pairs] == [
        QQNative, QQOneBot, QQEvents, QQTransfers, QQExtension, QQGroupTools]
    assert [type(impl) for _, impl in pairs] == [
        NativeService, OneBotService, EventService, TransferService, ExtensionService, GroupToolsService]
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
