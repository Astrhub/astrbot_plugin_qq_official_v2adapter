"""Instance references and reverse service bindings against the AstrBot registry."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Protocol

import pytest
from astrbot.api.star import Star, service_contract
from astrbot.core.star.plugin_service import PluginServiceRegistry
from astrbot.core.star.star import StarMetadata
from astrbot.core.utils.plugin_scope import current_plugin_id, plugin_scope
from qq_v2_sdk import RequestSpec, V2Error
from qq_v2_sdk.api.groups import GroupReads
from qq_v2_sdk.transport.http import HTTPResult
from test_messaging_send import sending as sending

from v2.client import V2Client
from v2.extensions.events import EventReplySource
from v2.extensions.management import Management
from v2.extensions.state import ExtensionStore
from v2.messaging.convert import ReplySource
from v2.messaging.store import MessageStore
from v2.messaging.streaming import StreamingCore
from v2.models import InstanceKey, RobotKey, SessionRoute
from v2.profiles.service import Profiles
from v2.profiles.store import ProfileStore
from v2.services.runtime import Runtime
from v2.services.transfers import TransferService


@service_contract("receiver")
class Receiver(Protocol):
    async def accept_binding(self, challenge: str, token: str) -> bool: ...


class Consumer:
    def __init__(self):
        self.pending = set()
        self.tokens = []
        self.scope = None

    async def accept_binding(self, challenge, token):
        self.scope = current_plugin_id.get()
        if challenge not in self.pending:
            return False
        self.pending.remove(challenge)
        self.tokens.append(token)
        return True


class Instance:
    def __init__(self, client):
        self.client = client
        self.identity = client.identity


@pytest.fixture
def runtime():
    stars = []
    context = SimpleNamespace(service=PluginServiceRegistry(), get_all_stars=lambda: stars)
    instances = {Instance(V2Client(InstanceKey(name, RobotKey("app")))) for name in ("p", "q")}
    return Runtime(SimpleNamespace(context=context, instances=instances, stopping=False))


def publish(runtime, name="consumer", receiver=None):
    context = runtime.owner.context
    meta = StarMetadata(author="fixture", name=name, star_cls=Star(context))
    consumer = receiver or Consumer()
    with plugin_scope(meta.plugin_id), context.service._lifecycle(meta):
        context.service.provide((Receiver, consumer))
    meta.initialized = True
    context.get_all_stars().append(meta)
    return meta, consumer


async def bind(runtime, meta, consumer, challenge):
    consumer.pending.add(challenge)
    assert await runtime.bind(meta.plugin_id, "receiver", challenge) is True
    return consumer.tokens[-1]


async def test_reverse_challenge_confirms_only_the_registered_initialized_star(runtime):
    meta, consumer = publish(runtime)
    other, second = publish(runtime, "other")
    with plugin_scope("fixture/qq-provider"):
        first_token = await bind(runtime, meta, consumer, "first")
        second_token = await bind(runtime, other, second, "second")
        assert await runtime.bind(meta.plugin_id, "receiver", "first") is False
        assert await runtime.bind(meta.plugin_id, "absent", "missing") is False
        assert await bind(runtime, meta, consumer, "another") == first_token
    assert consumer.scope == meta.plugin_id and second.scope == other.plugin_id
    assert first_token != second_token
    ref = {"owner_token": first_token}
    binding = runtime.binding(ref)
    assert binding.star is meta.star_cls and binding.plugin_id == meta.plugin_id
    assert binding.token == first_token and binding.service_id == "receiver"
    assert binding.handle is await runtime.owner.context.service.require(meta.plugin_id, "receiver", timeout=0)
    with pytest.raises(V2Error, match="live consumer"):
        runtime.binding({"plugin_id": meta.plugin_id, "owner": meta.star_cls})
    meta.initialized = False
    with pytest.raises(V2Error, match="live consumer"):
        runtime.binding(ref)
    assert await runtime.bind(meta.plugin_id, "receiver", "no") is False
    runtime.revoke_owner(meta.star_cls)
    assert runtime.binding({"owner_token": second_token}).star is other.star_cls


async def test_ticket_index_is_not_a_service_credential_and_cannot_follow_reload(runtime):
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "button")
    binding = runtime.binding({"owner_token": token})
    ticket_id = binding.ticket_id
    assert runtime.binding_for_ticket(meta.plugin_id, "receiver", ticket_id) is binding
    assert token != ticket_id and token not in repr(binding)
    for plugin_id, service_id, index in (("fixture/other", "receiver", ticket_id),
                                         (meta.plugin_id, "other", ticket_id), (meta.plugin_id, "receiver", token)):
        with pytest.raises(V2Error):
            runtime.binding_for_ticket(plugin_id, service_id, index)
    with pytest.raises(V2Error):
        runtime.client({**runtime.list_instances()[0], "owner_token": ticket_id})
    meta.initialized = False
    with pytest.raises(V2Error):
        runtime.binding_for_ticket(meta.plugin_id, "receiver", ticket_id)
    runtime.revoke_owner(meta.star_cls)
    runtime.owner.context.service._remove(meta)
    runtime.owner.context.get_all_stars().remove(meta)
    new, other = publish(runtime)
    await bind(runtime, new, other, "replacement")
    with pytest.raises(V2Error):
        runtime.binding_for_ticket(new.plugin_id, "receiver", ticket_id)


async def test_registration_replacement_during_challenge_cannot_install_the_old_token(runtime):
    entered, release = asyncio.Event(), asyncio.Event()

    class Paused(Consumer):
        async def accept_binding(self, challenge, token):
            accepted = await super().accept_binding(challenge, token)
            entered.set()
            await release.wait()
            return accepted

    meta, first = publish(runtime, receiver=Paused())
    registry = runtime.owner.context.service
    first.pending.add("old")
    pending = asyncio.create_task(runtime.bind(meta.plugin_id, "receiver", "old"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert await runtime.bind(meta.plugin_id, "receiver", "racing") is False
        with pytest.raises(V2Error):
            runtime.binding({"owner_token": first.tokens[0]})
        registry._remove(meta)
        replacement = Consumer()
        with plugin_scope(meta.plugin_id), registry._lifecycle(meta):
            registry.provide((Receiver, replacement))
    finally:
        release.set()
        accepted = await pending
    assert accepted is False
    assert await bind(runtime, meta, replacement, "new") != first.tokens[0]
    with pytest.raises(V2Error):
        runtime.binding({"owner_token": first.tokens[0]})


@pytest.mark.parametrize("interaction", [False, True])
async def test_private_origins_survive_json_but_not_owner_or_generation_substitution(runtime, interaction):
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "first")
    other, second = publish(runtime, "other")
    other_token = await bind(runtime, other, second, "second")
    plain, peer = json.loads(json.dumps(runtime.list_instances()))
    identity = runtime.client(plain).identity
    route = SessionRoute(identity.robot, "group", "001", "002")
    if interaction:
        source = EventReplySource(route, identity.generation, "dispatch", "click", 100, 101)
    else:
        source = ReplySource(route, identity.generation, "message", "dispatch", None, "index", 100, 101)
    private = json.loads(json.dumps(runtime.reference(identity, route, source, "002",
        binding=runtime.binding({"owner_token": token}))))
    view = runtime.client(private)
    assert view._source == source and view._route == route and view.qq._actor == "002"
    assert token not in private["source"] and view._source.expires == source.expires
    signature, _, payload = private["source"].partition(".")
    claims = json.loads(payload)
    changed_fields = {"route": ["c2c", "other", None], "actor": "other", "event_id": "another-dispatch",
                      "sent_at": 500, "received_at": 600}
    changed_fields.update({"interaction_id": "another-click"} if interaction else
                          {"message_id": "another-message", "ref_idx": "another-index"})
    for key, changed in changed_fields.items():
        replacement = json.dumps({**claims, key: changed}, separators=(",", ":"))
        with pytest.raises(V2Error) as tampered:
            runtime.client(dict(private, source=signature + "." + replacement))
        assert tampered.value.code == "stale_source"
    assert runtime.client(plain)._source is None and runtime.client(plain).qq._actor is None
    for forged in (dict(plain, source=private["source"]), dict(private, owner_token=other_token),
                   dict(peer, source=private["source"], owner_token=token), dict(private, generation="old"),
                   dict(plain, source="message"), dict(plain, actor="002"), dict(plain, route=route.encode())):
        with pytest.raises(V2Error):
            runtime.client(forged)
    public = runtime.reference(identity, route, source, "002")
    assert runtime.client(dict(public, owner_token=other_token))._source == source
    raw = runtime.client(public)
    meta.initialized = False
    with pytest.raises(V2Error) as stale:
        view.check()
    assert stale.value.code == "stale_owner"
    raw.check()
    instance = next(i for i in runtime.owner.instances if i.identity == identity)
    runtime.owner.instances.remove(instance)
    replacement = Instance(V2Client(InstanceKey(identity.platform_id, identity.robot)))
    runtime.owner.instances.add(replacement)
    with pytest.raises(V2Error) as replay:
        runtime.client({**public, "generation": replacement.identity.generation})
    assert replay.value.code == "stale_source"
    with pytest.raises(V2Error) as stopped:
        raw.check()
    assert stopped.value.code == "stale_generation"
    assert runtime.client(peer).identity.platform_id == "q"
    with pytest.raises(V2Error):
        runtime.client(public)


async def test_other_instance_fanout_cannot_evict_an_open_stream_source(runtime, sending):
    peer = runtime.client(runtime.list_instances()[0]).identity
    route = SessionRoute(peer.robot, "group", "busy")
    instance = Instance(sending.client)
    runtime.owner.instances.add(instance)
    chat, _ = sending.observe()
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "stream")
    binding = runtime.binding({"owner_token": token})
    ref = runtime.reference(instance.identity, chat.route, chat.source, chat.message.sender.user_id, binding=binding)
    ledger = ExtensionStore(sending.store)
    streaming = StreamingCore(sending.core, ledger)
    sending.client._state.streaming = streaming
    transfers = TransferService(runtime)
    try:
        stream = await transfers.begin_stream(ref, chat.route.scene, chat.route.target, use_fallback=True, markdown=False)
        await transfers.append_stream(ref, stream["task_id"], "still open")
        peer_source = replace(chat.source, generation=peer.generation, route=route, message_id="peer-source")
        peer_ref = runtime.reference(peer, route, peer_source, "busy-user", binding=binding)
        with pytest.raises(V2Error) as foreign:
            sending.store.check_source(chat.route, runtime.client(peer_ref)._source)
        assert foreign.value.code == "identity_mismatch"
        result = await transfers.finish_stream(json.loads(json.dumps(ref)), stream["task_id"])
        assert result["state"] == "sent" and result["msg_seq"] == 1
        assert len(sending.calls) == 1 and sending.calls[0][1]["msg_id"] == chat.source.message_id
        sending.clock[0] = chat.source.expires + 1
        restored = runtime.client(ref)._source
        with pytest.raises(V2Error) as expired:
            sending.store.check_source(chat.route, restored)
        assert expired.value.code == "reply_expired"
    finally:
        await transfers.close()
        await streaming.close()
        await ledger.close()


@pytest.mark.parametrize("action,params,with_profiles", [
    ("get_group_shut_list", {}, False),
    ("set_group_kick_members", {"user_ids": ["001"]}, False),
    ("set_group_kick", {"user_id": "001"}, False),
    ("set_group_ban", {"user_id": "001", "duration": 0}, False),
    ("get_group_member_info", {"user_id": "001"}, False),
    ("get_group_member_list", {}, False),
    ("get_group_member_info", {"user_id": "001"}, True),
    ("get_group_member_list", {}, True),
])
async def test_onebot_final_wire_guard_includes_consumer(runtime, tmp_path, action, params, with_profiles):
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "first")
    client = runtime.client({**runtime.list_instances()[0], "owner_token": token})
    calls = []

    async def request(spec, *, before_send):
        calls.append(spec.path)
        meta.initialized = False
        before_send()
        pytest.fail("A revoked consumer reached the business request")

    http = SimpleNamespace(identity=client.identity, check=lambda: None, request=request)
    store = MessageStore(tmp_path / "messages.db")
    ledger = ExtensionStore(store)
    profiles = ProfileStore(tmp_path / "profiles.db")
    service = Profiles(client.identity, profiles, GroupReads(client.identity, http, RequestSpec))
    manager = Management(client.identity, http, ledger, store)
    client._state.management = manager
    if with_profiles:
        client._state.profiles = service
    try:
        with pytest.raises(V2Error) as error:
            await client.call_action(action, group_id="group", **params)
        assert (error.value.code, error.value.phase) == ("stale_owner", "not_sent")
        assert len(calls) == 1
    finally:
        await manager.close()
        await service.close()
        profiles.close()
        await ledger.close()
        store.close()


@pytest.mark.parametrize("operation", ["get_member", "refresh_roster"])
async def test_service_profile_view_keeps_its_guard_across_shared_refresh(runtime, tmp_path, operation):
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "profiles")
    client = runtime.client({**runtime.list_instances()[0], "owner_token": token})
    paths = []

    async def request(spec, *, before_send):
        paths.append(spec.path)
        runtime.revoke_owner(meta.star_cls)
        before_send()
        pytest.fail("The shared profile read lost its consumer guard")

    store = ProfileStore(tmp_path / "profiles.db")
    http = SimpleNamespace(request=request)
    profiles = Profiles(client.identity, store, GroupReads(client.identity, http, RequestSpec))
    client._state.profiles = profiles
    view = client.qq.profiles
    try:
        with pytest.raises(V2Error) as stale:
            if operation == "get_member":
                await view.get_member("g", "001", mode="refresh")
            else:
                await view.refresh_roster("g")
        assert stale.value.code == "stale_owner" and len(paths) == 1
        with pytest.raises(V2Error, match="live consumer"):
            view.diagnostics()
    finally:
        await profiles.close()
        store.close()


@pytest.mark.parametrize("confirmed", [True, False])
async def test_unload_after_management_wire_keeps_actual_write_outcome(runtime, tmp_path, confirmed):
    meta, consumer = publish(runtime)
    token = await bind(runtime, meta, consumer, "write")
    client = runtime.client({**runtime.list_instances()[0], "owner_token": token})

    async def request(spec, *, before_send):
        before_send()
        runtime.revoke_owner(meta.star_cls)
        data = {"remove_members_result": "success"} if confirmed else {}
        return HTTPResult(data, 200, None)

    http = SimpleNamespace(identity=client.identity, check=lambda: None, request=request)
    store = MessageStore(tmp_path / "messages.db")
    ledger = ExtensionStore(store)
    manager = Management(client.identity, http, ledger, store)
    client._state.management = manager
    try:
        write = client.call_action("set_group_kick", group_id="g", user_id="001", _qq_operation_id="kick")
        if confirmed:
            assert await write == {"state": "succeeded", "removed": ["001"]}
        else:
            with pytest.raises(V2Error) as unknown:
                await write
            assert unknown.value.phase == "result_unknown"
        assert ledger.operation(client.identity.robot, "kick")["state"] == ("succeeded" if confirmed else "unknown")
    finally:
        await manager.close()
        await ledger.close()
        store.close()
