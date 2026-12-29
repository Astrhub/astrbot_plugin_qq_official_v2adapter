import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from astrbot.core.platform import PlatformMetadata
from qq_v2_sdk import RawEnvelope, V2Error
from support.delivery_fixtures import streaming as streaming

from support.payloads import chat_payload
from v2.client import V2Client
from v2.event import V2MessageEvent
from v2.messaging.typing import TypingCore
from v2.messaging.convert import convert_chat


@pytest.fixture
async def typing_events(streaming):
    settings = {}
    core = TypingCore(streaming.sender, settings=lambda: settings)
    client = V2Client(streaming.sender.identity)
    client._state.sender = streaming.sender
    client._state.typing = core

    def event(name="C2C_MESSAGE_CREATE"):
        chat = streaming.observe(name)
        return V2MessageEvent(chat.message, PlatformMetadata("qq_official_v2", "fixture", "test-v2"), client, chat.route)

    try:
        yield SimpleNamespace(event=event, core=core, client=client, settings=settings, wire=streaming)
    finally:
        await core.close()
        await client.close()


@pytest.mark.parametrize("name,enabled", [
    ("GROUP_AT_MESSAGE_CREATE", True), ("GROUP_MESSAGE_CREATE", True),
    ("AT_MESSAGE_CREATE", True), ("MESSAGE_CREATE", True),
    ("DIRECT_MESSAGE_CREATE", True), ("C2C_MESSAGE_CREATE", False),
    ("C2C_MESSAGE_CREATE", None),
])
async def test_automatic_typing_skips_without_side_effects(typing_events, monkeypatch, name, enabled):
    t = typing_events
    if enabled is not None:
        t.settings["typing_enabled"] = enabled
    event = t.event(name)
    explicit = AsyncMock(wraps=event.bot.qq.typing)
    monkeypatch.setattr(event.bot.qq, "typing", explicit)
    tasks = asyncio.all_tasks()
    assert await event.send_typing() is None
    await event.stop_typing()
    explicit.assert_not_called()
    assert asyncio.all_tasks() == tasks and not t.core.jobs
    assert t.wire.http.session is None and not t.wire.calls
    assert t.wire.store.db.execute("SELECT COUNT(*) FROM operations").fetchone()[0] == 0
    assert t.wire.store.db.execute("SELECT COUNT(*) FROM charges").fetchone()[0] == 0
    assert t.wire.store.db.execute("SELECT used FROM sources").fetchone()[0] == 0
    with pytest.raises(V2Error) as error:
        await event.bot.qq.typing(event.route.scene, event.route.target)
    assert error.value.as_dict()["code"] == "unsupported" and error.value.retcode == 1404
    assert not t.core.jobs and t.wire.http.session is None


async def test_automatic_typing_skips_unattached_service(typing_events, monkeypatch):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    t.client._state.typing = None
    explicit = AsyncMock(wraps=event.bot.qq.typing)
    monkeypatch.setattr(event.bot.qq, "typing", explicit)
    assert await event.send_typing() is None
    await event.stop_typing()
    explicit.assert_not_called()
    assert not t.core.jobs and t.wire.http.session is None
    with pytest.raises(V2Error) as error:
        await event.bot.qq.typing(event.route.scene, event.route.target)
    assert error.value.code == "unsupported"


async def test_automatic_typing_reads_current_setting_and_keeps_source_and_lease(typing_events, monkeypatch):
    t = typing_events
    event = t.event()
    explicit = AsyncMock(wraps=event.bot.qq.typing)
    monkeypatch.setattr(event.bot.qq, "typing", explicit)
    assert await event.send_typing() is None
    t.settings["typing_enabled"] = True
    result = await event.send_typing()
    explicit.assert_awaited_once_with("c2c", "user-one")
    assert result["kind"] == "typing" and result["state"] == "notified" and "message_id" not in result
    assert result["expires_at"] == t.wire.clock[0] + 10
    assert t.wire.calls == [("/v2/users/user-one/messages", {
        "msg_type": 6, "input_notify": {"input_type": 1, "input_second": 10},
        "msg_seq": 1, "msg_id": "msg-one",
    })]
    assert await event.send_typing() == result
    t.settings["typing_enabled"] = False
    assert await event.send_typing() is None
    assert explicit.await_count == 2 and len(t.wire.calls) == 1
    await event.stop_typing()
    assert not t.core.jobs
    t.settings["typing_enabled"] = True
    assert await event.send_typing() == result
    assert len(t.wire.calls) == 1
    assert t.wire.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1

    with pytest.raises(V2Error):
        await t.core.start(event.route, None)

@pytest.mark.parametrize("failure,code", [
    ("stopped", "service_stopped"), ("generation", "stale_generation"),
    ("source", "passive_source_required"), ("permission", "permission_denied"),
    ("network", "network_failure"), ("ambiguous", None),
])
async def test_enabled_automatic_typing_propagates_errors(typing_events, monkeypatch, failure, code):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    if failure == "stopped":
        await t.core.close()
    elif failure == "generation":
        await t.client.close()
    elif failure == "source":
        event.bot._source = None
    elif failure == "ambiguous":
        t.wire.modes[:] = ["ambiguous"]
    else:
        async def failed_request(*args, **kwargs):
            raise V2Error(code, "fixture", status=403 if failure == "permission" else 503)
        monkeypatch.setattr(t.wire.http, "request", failed_request)
    with pytest.raises(V2Error) as error:
        if failure == "ambiguous":
            await t.core.start(event.route, event.bot._source)
        else:
            await event.send_typing()
    if code is not None:
        assert error.value.code == code
    if failure == "ambiguous":
        assert error.value.business_code == 50055001 and error.value.phase == "result_unknown"
    await event.stop_typing()
    assert not t.core.jobs
    if failure == "ambiguous":
        from v2.extensions.state import digest
        op_id = "typing-" + digest([event.route.encode(), event.bot._source.message_id, None])
        assert t.wire.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1
        assert t.wire.store.operation(event.route.robot, op_id)["state"] == "unknown"
    else:
        assert not t.wire.calls


@pytest.mark.parametrize("cancel_via", ["caller", "stop_hook"])
async def test_automatic_typing_cancellation_cleans_up_without_replay(typing_events, cancel_via):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    t.wire.modes[:] = ["wait"]
    task = asyncio.create_task(event.send_typing())
    try:
        await asyncio.wait_for(t.wire.entered.wait(), 2)
        if cancel_via == "caller":
            task.cancel()
        else:
            await asyncio.wait_for(event.stop_typing(), 2)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not t.core.jobs and len(t.wire.calls) == 1
        assert t.wire.store.db.execute("SELECT state FROM operations").fetchone()[0] == "unknown"
        await event.stop_typing()
        assert len(t.wire.calls) == 1
    finally:
        t.wire.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_revoked_owned_typing_view_does_not_start_a_notification(typing_events):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    owner = object()
    view = event.bot.qq.with_options(owner=owner)
    t.client._state.revoke_owner(owner)
    with pytest.raises(V2Error) as revoked:
        await view.typing("c2c", "user-one")
    assert revoked.value.code == "stale_owner"
    assert not t.core.jobs and not t.wire.calls
    assert t.wire.store.db.execute("SELECT count(*) FROM operations").fetchone()[0] == 0


async def test_owned_typing_revocation_before_wire_marks_not_sent_without_http(typing_events):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    owner = object()
    view = event.bot.qq.with_options(owner=owner)
    entered, release = asyncio.Event(), asyncio.Event()
    original = t.wire.http.request
    async def queued(spec, *, before_send=None):
        entered.set()
        await release.wait()
        return await original(spec, before_send=before_send)
    t.wire.http.request = queued
    task = asyncio.create_task(view.typing("c2c", "user-one"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        t.client._state.revoke_owner(owner)
        release.set()
        with pytest.raises(V2Error) as revoked:
            await task
        assert revoked.value.code == "stale_owner" and revoked.value.phase == "not_sent"
        assert not t.wire.calls
        assert t.wire.store.db.execute("SELECT state FROM operations").fetchone()[0] == "not_sent"
        assert t.wire.store.db.execute("SELECT used FROM sources").fetchone()[0] == 0
    finally:
        release.set()
        t.wire.http.request = original
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_owned_typing_keeps_valid_and_unowned_shared_work_when_another_owner_revokes(typing_events):
    t = typing_events
    t.settings["typing_enabled"] = True
    event = t.event()
    good, bad = object(), object()
    valid = event.bot.qq.with_options(owner=good)
    invalid = event.bot.qq.with_options(owner=bad)
    entered, release = asyncio.Event(), asyncio.Event()
    original = t.wire.http.request
    async def queued(spec, *, before_send=None):
        entered.set()
        await release.wait()
        return await original(spec, before_send=before_send)
    t.wire.http.request = queued
    work = asyncio.create_task(valid.typing("c2c", "user-one"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        t.client._state.revoke_owner(bad)
        with pytest.raises(V2Error) as revoked:
            await invalid.typing("c2c", "user-one")
        assert revoked.value.code == "stale_owner" and not work.done()
        release.set()
        assert (await work)["state"] == "notified"
        assert (await event.bot.qq.typing("c2c", "user-one"))["state"] == "notified"
        assert len(t.wire.calls) == 1
    finally:
        release.set()
        t.wire.http.request = original
        work.cancel()
        await asyncio.gather(work, return_exceptions=True)


async def test_one_second_typing_survives_fractional_setup_delay(typing_events, monkeypatch):
    t = typing_events
    t.settings["typing_enabled"] = True
    chat = t.wire.observe()
    original = t.wire.http.token

    async def token(*, rejected=None):
        value = await original(rejected=rejected)
        t.wire.clock[0] += 0.05
        return value

    monkeypatch.setattr(t.wire.http, "token", token)
    result = await t.core.start(chat.route, chat.source, seconds=1)
    assert result["state"] == "notified"
    assert [body["input_notify"]["input_second"] for _, body in t.wire.calls] == [1]


async def test_typing_wire_duration_uses_remaining_after_partial_token_wait(typing_events, monkeypatch):
    t = typing_events
    t.settings["typing_enabled"] = True
    chat = t.wire.observe()
    original = t.wire.http.token
    advanced = False

    async def slow_token(*, rejected=None):
        nonlocal advanced
        token = await original(rejected=rejected)
        if not advanced:
            advanced = True
            t.wire.clock[0] += 4
        return token

    monkeypatch.setattr(t.wire.http, "token", slow_token)
    result = await t.core.start(chat.route, chat.source, seconds=10)
    assert result["state"] == "notified"
    body = t.wire.calls[-1][1]
    assert body["input_notify"] == {"input_type": 1, "input_second": 6}


async def test_typing_reencodes_duration_when_lease_ticks_before_send(typing_events, monkeypatch):
    t = typing_events
    t.settings["typing_enabled"] = True
    chat = t.wire.observe()
    original_connected = t.core.sender.connected
    calls = [0]

    def tick_connected(route):
        calls[0] += 1
        if calls[0] == 1:
            t.wire.clock[0] += 1
        return original_connected(route)

    monkeypatch.setattr(t.core.sender, "connected", tick_connected)
    result = await t.core.start(chat.route, chat.source, seconds=10)
    assert result["state"] == "notified" and calls[0] == 2
    assert [body["input_notify"]["input_second"] for _, body in t.wire.calls] == [9]
    assert t.wire.store.operation(chat.route.robot, result["operation_id"])["state"] == "sent"


async def test_typing_wire_401_refresh_sends_once_and_succeeds(typing_events, monkeypatch):
    from v2.extensions.state import digest

    t = typing_events
    t.settings["typing_enabled"] = True
    chat = t.wire.observe()
    t.wire.modes[:] = ["401"]
    original_attempt = t.wire.store.prepare_attempt

    def tick_on_first_attempt(*args, **kwargs):
        result = original_attempt(*args, **kwargs)
        if len(t.wire.calls) == 0:
            t.wire.clock[0] += 3
        return result

    monkeypatch.setattr(t.wire.store, "prepare_attempt", tick_on_first_attempt)
    result = await t.core.start(chat.route, chat.source, seconds=10)
    assert result["state"] == "notified"
    assert len(t.wire.calls) == 2
    bodies = [body for _, body in t.wire.calls]
    assert [b["input_notify"]["input_second"] for b in bodies] == [10, 7]
    assert bodies[0]["msg_id"] == bodies[1]["msg_id"] == "msg-one"
    op_id = "typing-" + digest([chat.route.encode(), chat.source.message_id, None])
    assert t.wire.store.operation(chat.route.robot, op_id)["state"] == "sent"
    assert t.wire.store.db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 2


async def test_typing_expiry_after_token_wait_keeps_not_sent(typing_events, monkeypatch):
    from qq_v2_sdk import RawEnvelope
    from support.payloads import chat_payload
    from v2.extensions.state import digest
    from v2.messaging.convert import convert_chat

    t = typing_events
    t.settings["typing_enabled"] = True
    chat = t.wire.observe()
    original = t.wire.http.token

    async def slow_token(**kwargs):
        token = await original(**kwargs)
        t.wire.clock[0] += 10
        return token

    monkeypatch.setattr(t.wire.http, "token", slow_token)
    with pytest.raises(V2Error) as error:
        await t.core.start(chat.route, chat.source, seconds=10)
    assert error.value.code == "typing_expired" and error.value.phase == "not_sent"
    assert not t.wire.calls
    op_id = "typing-" + digest([chat.route.encode(), chat.source.message_id, None])
    assert t.wire.store.operation(chat.route.robot, op_id)["state"] == "not_sent"
    assert t.wire.store.db.execute("SELECT used FROM sources").fetchone()[0] == 0

    async def failing_token(**kwargs):
        raise V2Error("network_failure", "token unreachable", status=503, phase="result_unknown")

    monkeypatch.setattr(t.wire.http, "token", failing_token)
    chat2 = convert_chat(t.wire.sender.identity, RawEnvelope(chat_payload("C2C_MESSAGE_CREATE", message_id="msg-two"), t.wire.clock[0]))
    t.wire.store.observe(chat2)
    with pytest.raises(V2Error) as token_error:
        await t.core.start(chat2.route, chat2.source, seconds=10)
    assert token_error.value.code == "network_failure" and token_error.value.phase == "not_sent"
    assert not t.wire.calls
    op_id2 = "typing-" + digest([chat2.route.encode(), chat2.source.message_id, None])
    assert t.wire.store.operation(chat2.route.robot, op_id2)["state"] == "not_sent"
    assert t.wire.store.db.execute("SELECT coalesce(sum(used),0) FROM sources").fetchone()[0] == 0
    assert t.wire.store.db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0


async def test_typing_is_one_passive_notification_with_no_fabricated_id(streaming):
    s = streaming
    typing = TypingCore(s.sender, settings=lambda: {"typing_enabled": True})
    chat = s.observe()
    try:
        result = await typing.start(chat.route, chat.source, seconds=10)
        assert result["kind"] == "typing" and "message_id" not in result
        assert s.calls[0][1]["input_notify"] == {"input_type": 1, "input_second": 10}
        assert s.calls[0][1]["msg_type"] == 6 and s.calls[0][1]["msg_id"] == "msg-one"
        await typing.stop(chat.route, source=chat.source)
        await typing.start(chat.route, chat.source, seconds=10)
        assert len(s.calls) == 1 and s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1
        with pytest.raises(V2Error):
            await typing.start(chat.route, None)
    finally:
        await typing.close()
    assert not typing.jobs


async def test_typing_checks_fixed_deadline_after_token_wait(streaming, monkeypatch):
    s = streaming
    typing = TypingCore(s.sender, settings=lambda: {"typing_enabled": True})
    chat = s.observe()
    original = s.http.token

    async def slow_token(**kwargs):
        token = await original(**kwargs)
        s.clock[0] += 10
        return token

    monkeypatch.setattr(s.http, "token", slow_token)
    try:
        with pytest.raises(V2Error) as error:
            await typing.start(chat.route, chat.source, seconds=10)
        assert error.value.code == "typing_expired" and error.value.phase == "not_sent" and not s.calls
        assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 0
        from v2.extensions.state import digest
        op_id = "typing-" + digest([chat.route.encode(), chat.source.message_id, None])
        assert s.store.operation(chat.route.robot, op_id)["state"] == "not_sent"
        async def failing_token(**kwargs):
            raise V2Error("network_failure", "token unreachable", status=503, phase="result_unknown")

        monkeypatch.setattr(s.http, "token", failing_token)
        chat2 = convert_chat(s.sender.identity, RawEnvelope(chat_payload("C2C_MESSAGE_CREATE", message_id="msg-two"), s.clock[0]))
        s.store.observe(chat2)
        with pytest.raises(V2Error) as token_error:
            await typing.start(chat2.route, chat2.source, seconds=10)
        assert token_error.value.code == "network_failure" and token_error.value.phase == "not_sent"
        assert not s.calls
        op_id2 = "typing-" + digest([chat2.route.encode(), chat2.source.message_id, None])
        assert s.store.operation(chat2.route.robot, op_id2)["state"] == "not_sent"
        assert s.store.db.execute("SELECT coalesce(sum(used),0) FROM sources").fetchone()[0] == 0
        assert s.store.db.execute("SELECT count(*) FROM attempts").fetchone()[0] == 0
    finally:
        await typing.close()


async def test_typing_stop_cancels_owned_wire_and_preserves_unknown(streaming):
    s = streaming
    typing = TypingCore(s.sender, settings=lambda: {"typing_enabled": True})
    chat = s.observe()
    s.modes[:] = ["wait"]
    task = asyncio.create_task(typing.start(chat.route, chat.source))
    await asyncio.wait_for(s.entered.wait(), 2)
    await typing.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not typing.jobs and len(s.calls) == 1
    assert s.store.db.execute("SELECT state FROM operations").fetchone()[0] == "unknown"


async def test_typing_ambiguous_business_failure_does_not_refund(streaming):
    s = streaming
    chat = s.observe()
    s.modes[:] = ["ambiguous"]
    typing = TypingCore(s.sender, settings=lambda: {"typing_enabled": True})
    try:
        with pytest.raises(V2Error) as error:
            await typing.start(chat.route, chat.source)
        assert error.value.business_code == 50055001 and error.value.phase == "result_unknown"
        assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1
        assert s.store.db.execute("SELECT state FROM operations").fetchone()[0] == "unknown"
    finally:
        await typing.close()
