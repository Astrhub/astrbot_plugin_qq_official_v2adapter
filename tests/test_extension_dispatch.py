import asyncio
import sqlite3
import json
from types import SimpleNamespace

import pytest
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk import RawEnvelope, V2Error
from support.interaction_fixtures import authorization_notice, interaction
from support.host_harness import plugin_module as plugin_module
from support.delivery_fixtures import accept
from support.delivery_fixtures import receiver as receiver
from support.payloads import NOW
from support.extension_fixtures import dispatch as dispatch
from support.delivery_fixtures import streaming as streaming
from v2.extensions.state import ExtensionStore
from support.extension_fixtures import settle
from v2.messaging.store import MessageStore, robot_key
from v2.models import InstanceKey, RobotKey


async def test_ack_lane_preempts_backpressure_and_uses_inner_id_without_chat_identity(dispatch):
    s = dispatch
    await s.instance.http.token()
    for _ in range(6):
        await s.instance.http._slots.acquire()
    s.owner.extension_state.tasks.update(object() for _ in range(32))
    for _ in range(128):
        s.instance._event_queue.put_nowait(None)
    accept(s.owner, s.instance, message_id="blocked-chat")
    frame = interaction(s.config, token="qv2cb.fixture")
    s.owner.inbox.accept(s.instance.identity.settings_key, RawEnvelope(frame, NOW))
    assert s.instance.consumer.step()  # Receives the interaction before the older blocked chat.
    await settle(s)
    assert s.calls == [("PUT", "/interactions/inner-interaction", {"code": 0})]
    record = s.service.records()[0]
    assert record["ack"] == "succeeded" and record["business"] == "rejected"
    assert record["metadata"]["event_id"] == "outer-event" and record["metadata"]["message_id"] == "real-operated-message"
    assert s.owner.messages.db.execute("SELECT count(*) FROM identities").fetchone()[0] == 0
    assert s.owner.inbox.pending(s.instance.identity.settings_key)[0]["payload"]["d"]["id"] == "blocked-chat"
    assert not s.instance.consumer.step()
    for _ in range(6):
        s.instance.http._slots.release()
    assert all(url == "https://api.bot.qq.com/interactions/inner-interaction" for _, url, _ in s.instance.ack_http.session.calls)


@pytest.mark.parametrize("kind,acks", [(11, 1), (12, 1), (13, 0), (16, 0)])
async def test_only_documented_types_ack_and_duplicates_never_execute(dispatch, kind, acks):
    s = dispatch
    # Ticket-lane data keeps the ACK at code 0; a click with no button identity is ACKed 1 like the official adapter.
    payload = interaction(s.config, kind=kind, token="qv2cb.fixture" if kind == 11 else "")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.calls) == acks and s.instance._event_queue.empty()
    assert s.service.records()[0]["ack"] == ("succeeded" if acks else "not_required")


async def test_authorization_notice_is_recorded_without_ack_or_chat_and_does_not_block_delivery(dispatch):
    s = dispatch
    key = s.instance.identity.settings_key
    payload = authorization_notice()
    s.owner.inbox.accept(key, RawEnvelope(payload, NOW))
    assert s.instance.consumer.step()
    await settle(s)
    assert not s.owner.inbox.retained(key) and not s.owner.inbox.pending(key)
    record = s.service.records()[0]
    assert record["ack"] == "not_required" and record["business"] == "typed_notice"
    assert record["metadata"]["interaction_type"] == 20 and record["metadata"]["actor"] is None
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.service.records()) == 1 and s.instance._event_queue.empty()
    assert not s.calls and s.instance.http.session is None and s.instance.ack_http.session is None
    assert s.owner.messages.db.execute("SELECT count(*) FROM identities").fetchone()[0] == 0
    assert s.owner.messages.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0
    accept(s.owner, s.instance, message_id="chat-after-notice")
    assert s.instance.consumer.step()
    chat = s.instance._event_queue.get_nowait()
    assert chat.message_obj.message_id == "chat-after-notice"
    chat.cleanup_temporary_local_files()


async def test_ack_unknown_is_durable_and_not_replayed(dispatch):
    s = dispatch
    s.modes[:] = ["wait"]
    deadline = asyncio.timeout(None)
    s.service.timeout_factory = lambda seconds: deadline
    payload = interaction(s.config, token="qv2cb.fixture")
    assert s.service.accept(payload, NOW)
    await asyncio.wait_for(s.entered.wait(), 2)
    deadline.reschedule(asyncio.get_running_loop().time() - 1)
    await settle(s)
    assert s.entered.is_set() and s.service.records()[0]["ack"] == "unknown"
    assert s.service.records()[0]["business"] == "not_executed"
    s.release.set()
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.calls) == 1
    state_type = type(s.owner.extension_state)
    restarted = state_type(s.owner.messages)
    s.service.state = restarted
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.calls) == 1 and s.service.records()[0]["ack"] == "unknown"
    await restarted.close()


async def test_owned_projection_uses_event_id_and_never_observes_chat_identity(dispatch):
    s = dispatch
    key = s.instance.identity.settings_key
    current = s.owner.store.get(key)
    saved = s.owner.store.mutate(key, current["revision"], "fixture", operation="save", patch={"extensions": {"keyboard_enabled": True, "keyboard_execute": True}})
    s.owner.store.mutate(key, saved["revision"], "fixture", operation="apply")
    accept(s.owner, s.instance)
    assert s.instance.consumer.step()
    chat = s.instance._event_queue.get_nowait()
    chat.cleanup_temporary_local_files()
    identities = [tuple(row) for row in s.owner.messages.db.execute("SELECT * FROM identities")]
    node = {"id": "fixture.command", "binding": "source", "command": "/run", "parameters": [], "group": False, "enabled": True, "permission": [], "menu_entry": False}
    catalog = {"scene": "group", "version": "one", "nodes": [node]}
    s.service.tickets.catalog_provider = lambda route: catalog
    token = s.service.tickets.issue(chat.route, "user-one", node, "/run", "execute", "one")
    with s.owner.messages.transaction():
        s.owner.messages.db.execute("DELETE FROM targets")  # The owned ticket is not a new chat observation.
    payload = interaction(s.config, token=token)
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.service.records()[0]["business"] == "queued", s.service.records()
    projected = s.instance._event_queue.get_nowait()
    assert projected.message_obj.message_id == "" and projected.bot._source.message_id is None
    assert projected.raw_data["derived_from_interaction"] and projected.raw_data["t"] == "INTERACTION_CREATE"
    assert projected.get_extra("qq_source_kind") == "interaction_projection"
    projected.should_call_llm(True)
    assert not projected.call_llm
    projected.set_extra("activated_handlers", [SimpleNamespace(handler_full_name=node["id"]), SimpleNamespace(handler_full_name="unrelated")])
    assert projected.command_admitted and len(projected.get_extra("activated_handlers")) == 1
    await projected.send(MessageChain([Plain("real callback response")]))
    assert s.calls[-1][2]["event_id"] == "outer-event" and "msg_id" not in s.calls[-1][2]
    projected.cleanup_temporary_local_files()
    assert not s.owner.delivery_slots.events
    assert s.service.records()[0]["business"] == "finished_unconfirmed"
    assert identities == [tuple(row) for row in s.owner.messages.db.execute("SELECT * FROM identities")]
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.instance._event_queue.empty() and len(s.calls) == 2


async def test_completed_callback_capacity_does_not_reanimate_old_ack(dispatch):
    from datetime import UTC, datetime
    s = dispatch
    clock = [NOW]
    s.owner.messages.clock = lambda: clock[0]
    s.service.event_capacity = 1
    old = interaction(s.config, kind=12)
    s.service.accept(old, clock[0])
    await settle(s)
    clock[0] += 301
    fresh = interaction(s.config, kind=12, interaction_id="new-interaction", event_id="new-event")
    fresh["d"]["timestamp"] = datetime.fromtimestamp(clock[0], UTC).isoformat()
    s.service.accept(fresh, clock[0])
    await settle(s)
    assert len(s.service.records()) == 1 and len(s.calls) == 2
    with pytest.raises(Exception) as error:
        s.service.accept(old, clock[0])
    assert error.value.code == "interaction_expired" and len(s.calls) == 2

async def test_queued_interaction_past_original_ack_deadline_never_calls_network(dispatch, monkeypatch):
    s = dispatch
    clock = [NOW]
    s.owner.messages.clock = lambda: clock[0]
    entered, resume = asyncio.Event(), asyncio.Event()
    original = s.service.acknowledge
    async def delayed(key, event, code=0):
        entered.set()
        await resume.wait()
        return await original(key, event, code)
    monkeypatch.setattr(s.service, "acknowledge", delayed)
    payload = interaction(s.config, kind=12)
    assert s.service.accept(payload, NOW)
    await asyncio.wait_for(entered.wait(), 2)
    clock[0] += 4
    resume.set()
    await settle(s)
    assert not s.calls
    assert s.service.records()[0]["ack"] == "not_sent"
    assert s.service.records()[0]["business"] == "not_executed"


async def test_token_wait_cannot_extend_ack_deadline(dispatch):
    s = dispatch
    clock = [NOW]
    s.owner.messages.clock = lambda: clock[0]
    original = s.instance.ack_http.token_provider
    async def delayed_token(*, rejected=None):
        token = await original(rejected=rejected)
        clock[0] += 4
        return token
    s.instance.ack_http.token_provider = delayed_token
    assert s.service.accept(interaction(s.config, kind=12), NOW)
    await settle(s)
    assert not s.calls
    record = s.service.records()[0]
    assert record["ack"] == "not_sent" and record["business"] == "not_executed"
    assert record["error"]["code"] == "ack_deadline"


async def test_full_business_pool_still_acks_new_click_and_menu_then_recovers(dispatch, monkeypatch):
    s = dispatch
    active, release, acked, menu_acked = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    started = 0
    async def business(event, token):
        nonlocal started
        started += 1
        if started == 8:
            active.set()
        await release.wait()
        return "finished_unconfirmed"
    original_ack = s.service.acknowledge
    async def ack(key, event, code=0):
        result = await original_ack(key, event, code)
        if event.interaction_id == "overflow" and result:
            acked.set()
        if event.interaction_id == "menu-during-busy" and result:
            menu_acked.set()
        return result
    monkeypatch.setattr(s.service.callbacks, "dispatch", business)
    monkeypatch.setattr(s.service, "acknowledge", ack)
    try:
        for index in range(8):
            assert s.service.accept(interaction(s.config, token="qv2cb.fixture", interaction_id=f"busy-{index}"), NOW)
        await asyncio.wait_for(active.wait(), 2)
        assert len(s.service.business) == 8 and not s.service.intake
        overflow = interaction(s.config, token="qv2cb.fixture", interaction_id="overflow")
        assert s.service.accept(overflow, NOW)
        await asyncio.wait_for(acked.wait(), 2)
        outcome = next(row for row in s.service.records() if row["event_key"] == "interaction:overflow")
        assert outcome["ack"] == "succeeded" and outcome["business"] == "not_executed"
        assert outcome["error"] == {"code": "callback_business_capacity"}
        assert s.service.accept(overflow, NOW)
        assert s.service.accept(interaction(s.config, kind=12, interaction_id="menu-during-busy"), NOW)
        await asyncio.wait_for(menu_acked.wait(), 2)
        # The ACK lane is free even when all eight business slots are occupied.
        assert len([path for method, path, _ in s.calls if method == "PUT"]) == 10
    finally:
        release.set()
        await settle(s)
    assert not s.service.intake and not s.service.business and not s.service.tasks
    assert started == 8
    assert s.service.accept(interaction(s.config, token="qv2cb.fixture", interaction_id="after-release"), NOW)
    await settle(s)
    assert started == 9
    assert s.service.records()[0]["business"] == "finished_unconfirmed"


async def test_dispatch_close_cancels_business_without_replaying_acked_interaction(dispatch, monkeypatch):
    s = dispatch
    active, blocker = asyncio.Event(), asyncio.Event()
    async def business(event, token):
        active.set()
        await blocker.wait()
        return "finished_unconfirmed"
    monkeypatch.setattr(s.service.callbacks, "dispatch", business)
    frame = interaction(s.config, token="qv2cb.fixture", interaction_id="close-busy")
    assert s.service.accept(frame, NOW)
    await asyncio.wait_for(active.wait(), 2)
    await s.service.close()
    assert not s.service.tasks and not s.service.intake and not s.service.business
    record = s.service.records()[0]
    assert record["ack"] == "succeeded" and record["business"] == "unknown"
    assert s.instance._event_queue.empty()
    with pytest.raises(Exception) as error:
        s.service.accept(frame, NOW)
    assert error.value.code == "service_stopped"


async def test_duplicate_interaction_compares_its_button_identity(dispatch):
    s = dispatch
    payload = interaction(s.config, token="qv2cb.first", button_id="confirm")
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert s.service.accept(payload, NOW)  # An identical redelivery stays a silent duplicate.
    await settle(s)
    assert len(s.calls) == 1
    for changed in (interaction(s.config, token="qv2cb.second", button_id="confirm"),
                    interaction(s.config, token="qv2cb.first", button_id="return")):
        with pytest.raises(Exception) as error:
            s.service.accept(changed, NOW)
        assert error.value.code == "extension_event_conflict"
    assert len(s.calls) == 1 and s.instance._event_queue.empty()


async def test_retained_rows_without_button_identity_keep_the_original_scope_check(dispatch):
    s = dispatch
    payload = interaction(s.config, token="qv2cb.first", button_id="confirm")
    assert s.service.accept(payload, NOW)
    await settle(s)
    key = "interaction:inner-interaction"
    with s.owner.messages.transaction():
        row = s.owner.messages.db.execute("SELECT metadata FROM extension_events WHERE event_key=?", (key,)).fetchone()
        metadata = json.loads(row[0])
        metadata.pop("button_id")
        metadata.pop("button_data_digest")
        s.owner.messages.db.execute("UPDATE extension_events SET metadata=? WHERE event_key=?", (json.dumps(metadata), key))
    # A row written before buttons were fingerprinted keeps the original scope comparison.
    changed = interaction(s.config, actor="user-two", token="qv2cb.first", button_id="confirm")
    with pytest.raises(Exception) as error:
        s.service.accept(changed, NOW)
    assert error.value.code == "extension_event_conflict"
    assert s.service.accept(payload, NOW)
    await settle(s)
    assert len(s.calls) == 1 and s.instance._event_queue.empty()


def test_extension_recovery_fences_robot_isolation_and_compaction(tmp_path):
    from qq_v2_sdk import V2Error

    from v2.extensions.state import ExtensionStore, digest
    from v2.messaging.store import MessageStore
    from v2.models import RobotKey

    path = tmp_path / "state"
    robot = RobotKey("a", "production")
    store = MessageStore(path, clock=lambda: 100)
    ext = ExtensionStore(store, capacity=2)
    assert ext.begin(robot, "one", "upload", digest([1])) == (True, None)
    ext.attempt(robot, "one")
    assert ext.begin(robot, "two", "delete", digest([2])) == (True, None)
    store.close()
    store = MessageStore(path, clock=lambda: 50)
    try:
        ext = ExtensionStore(store, capacity=2)
        assert ext.operation(robot, "one")["state"] == "unknown"
        assert ext.operation(robot, "two")["state"] == "not_sent"
        with pytest.raises(V2Error):
            ext.begin(robot, "one", "upload", digest([1]))
        with pytest.raises(V2Error) as error:
            ext.begin(robot, "one", "upload", digest([2]))
        assert error.value.code == "operation_conflict"
        assert ext.begin(RobotKey("b", "production"), "one", "upload", digest([1]))[0]
        assert ext.operation(robot, "one")["updated"] == 100
    finally:
        store.close()

    store2 = MessageStore(tmp_path / "state2", clock=lambda: 100)
    try:
        ext2 = ExtensionStore(store2, capacity=1)
        for op in ("a", "b"):
            ext2.begin(robot, op, "delete", digest([op]))
            ext2.attempt(robot, op)
            ext2.finish(robot, op, "succeeded", result={"ok": True})
        assert ext2.operation(robot, "a")["state"] == "history_evicted"
        with pytest.raises(V2Error):
            ext2.begin(robot, "a", "delete", digest(["a"]))
        assert not ext2.begin(robot, "b", "delete", digest(["b"]))[0]
    finally:
        store2.close()
def test_extension_lanes_recovery_and_secret_free_fences(tmp_path, config):
    identity = InstanceKey.from_config(config)
    store = MessageStore(tmp_path / "messages", clock=lambda: NOW)
    state = ExtensionStore(store, capacity=1)
    state.begin(identity.robot, "ordinary", "management", "digest")
    state.attempt(identity.robot, "ordinary")
    state.begin(identity.robot, "priority", "interaction_ack", "digest")
    state.attempt(identity.robot, "priority")
    state2 = ExtensionStore(store, capacity=1)
    assert state2.operation(identity.robot, "ordinary")["state"] == "unknown"
    assert state2.operation(identity.robot, "priority")["state"] == "unknown"
    with pytest.raises(V2Error):
        state2.begin(identity.robot, "ordinary", "management", "digest")
    store.close()
async def test_extension_disk_error_after_wire_stops_new_mutations(streaming, monkeypatch):
    from qq_v2_sdk import RequestSpec
    s = streaming
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("fixture disk failure")
    monkeypatch.setattr(s.state, "finish", unavailable)
    spec = RequestSpec("production", "POST", "/channels/c/messages", json_body={"content": "fixture"})
    with pytest.raises(V2Error) as error:
        await s.state.execute(s.http, spec, op_id="disk-failure", kind="fixture")
    assert error.value.code == "extension_storage_unavailable" and error.value.phase == "result_unknown"
    assert s.state.operation(s.http.identity.robot, "disk-failure")["state"] == "in_flight"
    with pytest.raises(V2Error):
        await s.state.execute(s.http, spec, op_id="another", kind="fixture")
    assert len(s.calls) == 1
async def test_ack_uses_server_rate_response_without_local_budget(dispatch):
    s = dispatch
    clock = [s.owner.messages.now()]
    s.owner.messages.clock = lambda: clock[0]
    robot = s.service.robot
    other = robot_key(RobotKey("another-app", "production"))
    with s.owner.messages.transaction():
        s.owner.messages.db.executemany("INSERT INTO extension_rates VALUES(?,?,?)",
            [(robot, "interaction_ack", clock[0])] * 49 + [(other, "interaction_ack", clock[0])] * 50)
    for number in (50, 51):
        if number == 51:
            s.modes.append("server_429")
        payload = interaction(s.config, kind=12, interaction_id=f"ack-{number}", event_id=f"event-{number}")
        assert s.service.accept(payload, clock[0])
        await settle(s)
    assert s.calls == [("PUT", "/interactions/ack-50", {"code": 0}),
                       ("PUT", "/interactions/ack-51", {"code": 0})]
    record = next(row for row in s.service.records() if row["metadata"]["interaction_id"] == "ack-51")
    assert record["ack"] == "rejected" and record["business"] == "not_executed"
    assert record["error"]["code"] == "qq_rate_limited"
    assert record["error"]["business_code"] == 50002
    assert record["error"]["retry_after"] == "3" and record["error"]["trace_id"] == "ack-rate-trace"
    clock[0] += 1.01
    assert s.service.accept(interaction(s.config, kind=12, interaction_id="next-window", event_id="next-event"), clock[0])
    await settle(s)
    assert s.calls[-1] == ("PUT", "/interactions/next-window", {"code": 0}) and len(s.calls) == 3
