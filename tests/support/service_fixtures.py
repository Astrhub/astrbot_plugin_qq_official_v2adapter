from types import SimpleNamespace
from typing import Protocol

from astrbot.api.star import Star, service_contract
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import plugin_scope

from v2.client import V2Client
from v2.models import InstanceKey, RobotKey
from v2.services.runtime import Runtime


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
