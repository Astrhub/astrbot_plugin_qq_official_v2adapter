"""QQ event delivery through real AstrBot service handles and the instance event bus."""

import asyncio
import json
import secrets
from types import SimpleNamespace
from typing import Protocol

import pytest
from astrbot.api.star import Star, service_contract
from astrbot.core.star.star import StarMetadata, star_registry
from astrbot.core.utils.plugin_scope import current_plugin_id, plugin_scope
from test_lifecycle import plugin_module as plugin_module
from test_messaging_delivery import receiver as receiver
from test_messaging_state import NOW, chat_payload

from v2.protocol import RawEnvelope
from v2.sdk.ingress import CoreConsumer


@service_contract("test-observer")
class ObserverContract(Protocol):
    """Register the test consumer's binding handshake and event endpoint."""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """Accept only this observer's pending challenge."""
        ...

    async def on_event(self, notice: dict) -> None:
        """Receive one authenticated QQ notice."""
        ...


class Observer:
    def __init__(self, plugin_id):
        self.plugin_id = plugin_id
        self.challenge = secrets.token_urlsafe(24)
        self.notices = asyncio.Queue()
        self.hold = None
        self.finish_on_cancel = False
        self.token = None

    async def accept_binding(self, challenge, token):
        if not challenge or self.challenge != challenge:
            return False
        self.challenge, self.token = None, token
        return True

    async def on_event(self, notice):
        assert current_plugin_id.get() == self.plugin_id
        assert self.token and notice["ref"]["owner_token"] == self.token
        assert json.loads(json.dumps(notice, allow_nan=False)) == notice
        self.notices.put_nowait(notice)
        if self.hold is not None:
            try:
                await self.hold.wait()
            except asyncio.CancelledError:
                if not self.finish_on_cancel:
                    raise


@pytest.fixture
async def observers(receiver):
    owner, instance = receiver
    registry = owner.context.service
    services = owner.plugin_services
    events = await registry.require(owner.fixture_metadata.plugin_id, "qq-events", timeout=0)
    platform = services.runtime.reference(instance.identity)
    consumers, metadata = [], []
    try:
        for name in ("alpha", "beta"):
            plugin = StarMetadata(name=name, author="fixture", star_cls=Star(owner.context))
            observer = Observer(plugin.plugin_id)
            metadata.append(plugin)
            star_registry.append(plugin)
            with plugin_scope(plugin.plugin_id), registry._lifecycle(plugin):
                registry.provide((ObserverContract, observer))
            plugin.initialized = True
            assert not await events.bind(plugin.plugin_id, "test-observer", "wrong challenge")
            assert observer.token is None
            assert await events.bind(plugin.plugin_id, "test-observer", observer.challenge)
            observer.ref = {**platform, "owner_token": observer.token}
            consumers.append(observer)
        yield SimpleNamespace(owner=owner, instance=instance, runtime=services.runtime, events=events,
                              first=consumers[0], second=consumers[1], platform=platform, metadata=metadata)
    finally:
        for plugin in metadata:
            services.revoke_owner(plugin.star_cls)
            registry._remove(plugin)
            star_registry.remove(plugin)


def accept(s, message_id):
    payload = chat_payload(message_id=message_id)
    identity = s.instance.identity
    assert s.owner.inbox.accept(identity.settings_key, RawEnvelope(payload, NOW, "websocket", (0, 1),
                                                                  "session", identity.generation))


async def receive(observer):
    return await asyncio.wait_for(observer.notices.get(), 2)


async def test_fanout_signs_separate_reply_refs_and_keeps_inbox_progress(observers):
    s = observers
    with pytest.raises(RuntimeError, match="binding"):
        await s.events.subscribe(s.platform, ["*"])
    alpha = await s.events.subscribe(s.first.ref, ["GROUP_AT_MESSAGE_CREATE"])
    beta = await s.events.subscribe(s.second.ref, ["*"])
    accept(s, "event-ref")
    assert s.instance.core.step()
    first, second = await asyncio.gather(receive(s.first), receive(s.second))
    assert first["subscription_id"] == alpha and second["subscription_id"] == beta
    assert first["payload"] == second["payload"] and first["payload"]["d"]["id"] == "event-ref"
    first["payload"]["d"].clear()
    assert second["payload"]["d"]["id"] == "event-ref"
    receipt = first["context"]["receipt"]
    assert receipt == second["context"]["receipt"] and first["context"]["shard"] == [0, 1]
    assert first["schema_valid"] and not first["context"]["recovered"]
    for notice, consumer in ((first, s.first), (second, s.second)):
        assert notice["ref"]["owner_token"] == consumer.token
        client = s.runtime.client(notice["ref"])
        assert client.qq._actor == "user-one" and client._source.message_id == "event-ref"
    stripped = dict(first["ref"])
    del stripped["owner_token"]
    for ref in (stripped, {**stripped, "owner_token": s.second.token}):
        with pytest.raises(RuntimeError) as stale:
            s.runtime.client(ref)
        assert stale.value.code == "stale_source"
    progress = await s.events.progress(first["ref"], receipt)
    assert progress["core_state"] == "done" and progress["host_state"] == "pending"
    assert not await s.events.unsubscribe(s.second.ref, alpha)
    assert await s.events.unsubscribe(first["ref"], alpha)
    assert not await s.events.unsubscribe(first["ref"], alpha)
    assert (await s.events.diagnostics(s.platform))["subscriptions"] == 1


async def test_recovered_event_does_not_gain_a_reply_source(observers):
    s = observers
    await s.events.subscribe(s.first.ref, ["*"])
    await s.events.subscribe(s.second.ref, ["*"], include_recovered=True)
    accept(s, "recovered-ref")
    recovered = CoreConsumer(s.instance)
    try:
        assert recovered.step()
        notice = await receive(s.second)
        assert notice["payload"]["d"]["id"] == "recovered-ref" and notice["context"]["recovered"]
        assert notice["ref"] == s.second.ref and s.first.notices.empty()
        with pytest.raises(RuntimeError) as missing_source:
            await s.events.callback_button(notice["ref"], label="确认")
        assert missing_source.value.code == "unsupported"
    finally:
        await recovered.close()


async def test_consumer_gap_and_timeout_do_not_block_another_observer(observers):
    s = observers
    bus = s.instance.client.qq.events
    s.first.hold = asyncio.Event()
    await s.events.subscribe(s.first.ref, ["*"], capacity=1, timeout=0.02)
    slow = next(iter(bus.subscriptions))
    await s.events.subscribe(s.second.ref, ["*"])
    accept(s, "slow-ref")
    assert s.instance.core.step()
    await asyncio.wait_for(slow.queue.join(), 2)
    assert slow.failures == 1
    assert (await receive(s.second))["payload"]["d"]["id"] == "slow-ref"
    for name in ("queued", "overflow"):
        accept(s, name)
        assert s.instance.core.step()
    assert slow.closed and slow.gap == "subscription_gap"
    assert (await receive(s.second))["payload"]["d"]["id"] == "queued"
    assert (await receive(s.second))["payload"]["d"]["id"] == "overflow"
    status = await s.events.diagnostics(s.platform)
    assert status == {"subscriptions": 1, "queued_bytes": 0, "gaps": 1, "failures": 1}


async def test_owner_and_instance_revocation_close_only_their_deliveries(observers):
    s = observers
    bus = s.instance.client.qq.events
    await s.events.subscribe(s.first.ref, ["*"])
    await s.events.subscribe(s.second.ref, ["*"])
    s.first.hold, s.first.finish_on_cancel = asyncio.Event(), True
    accept(s, "in-flight")
    assert s.instance.core.step()
    await asyncio.gather(receive(s.first), receive(s.second))
    worker = next(sub.task for sub in bus.subscriptions if sub.owner is s.metadata[0].star_cls)
    s.owner.plugin_services.revoke_owner(s.metadata[0].star_cls)
    done, _ = await asyncio.wait({worker}, timeout=2)
    assert worker in done and worker.cancelled() and len(bus.subscriptions) == 1
    accept(s, "after-unload")
    assert s.instance.core.step()
    assert (await receive(s.second))["payload"]["d"]["id"] == "after-unload" and s.first.notices.empty()
    with pytest.raises(RuntimeError) as stale:
        await s.events.subscribe(s.first.ref, ["*"])
    assert stale.value.code == "stale_owner"
    s.owner.plugin_services.revoke_instance(s.instance.identity)
    assert not bus.subscriptions and not bus.queued_bytes
    await s.owner.plugin_services.events.close()
    with pytest.raises(RuntimeError) as closed:
        await s.events.subscribe(s.second.ref, ["*"])
    assert closed.value.code == "service_stopped"
