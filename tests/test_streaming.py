import asyncio
import pytest
from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk import V2Error
from support.delivery_fixtures import chains, streaming

from v2.messaging.store import robot_key



@pytest.mark.parametrize("mode,values,wire", [("append", ["hello", " world"], ["hello", " world", ""]),
                                           ("replace", ["hello", "hello world"], ["hello", "hello world", "hello world"])])
async def test_native_fragments_share_real_id_sequence_and_one_quota(streaming, mode, values, wire):
    s = streaming
    chat = s.observe()
    result = await s.core.send(chat.route, chains(*values), source=chat.source, input_mode=mode, operation_id="one-stream")
    assert result["message_id"] == "real-stream-id" and result["mode"] == "native" and result["remain_msg_len"] == 0
    assert [path for path, _ in s.calls] == ["/v2/users/user-one/stream_messages"] * 3
    bodies = [body for _, body in s.calls]
    assert [b["index"] for b in bodies] == [0, 1, 2]
    assert [b["input_state"] for b in bodies] == [1, 1, 10]
    assert [b["content_raw"] for b in bodies] == wire
    assert "stream_msg_id" not in bodies[0] and all(b["stream_msg_id"] == "real-stream-id" for b in bodies[1:])
    assert all(b["msg_seq"] == 1 and b["msg_id"] == "msg-one" and "is_wakeup" not in b for b in bodies)
    assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1
    assert s.store.operation(chat.route.robot, "one-stream")["state"] == "sent"
    audit = s.store.delivery_audit(chat.route.robot)
    parent = next(op for op in audit["operations"] if op["lane"] == "send")
    assert parent["attempts"] == 3 and parent["retry_count"] == 0
    assert audit["retry_count_total"] == 0
    assert all(url == "https://api.bot.qq.com/v2/users/user-one/stream_messages" for method, url, _ in s.http.session.calls if url.endswith("stream_messages"))


async def test_c2c_stream_keeps_first_fragment_ref_idx_for_the_ledger(streaming):
    s = streaming
    chat = s.observe()
    # Only the final frame omits ext_info.ref_idx; the ledger must still bind the bot's own ref.
    s.modes.extend(["ok", "ok", "no-ref"])
    result = await s.core.send(chat.route, chains("hello", " world"), source=chat.source, input_mode="append", operation_id="stream-ref")
    assert result["state"] == "sent" and result["ref_idx"] == "REFIDX_stream"
    assert s.store.db.execute("SELECT from_self FROM refs WHERE message_id='real-stream-id'").fetchone()[0] == 1
    assert s.store.is_self_reference(chat.route, "REFIDX_stream")

async def test_legacy_frame_rate_rows_do_not_delay_stream(streaming):
    s = streaming
    robot = robot_key(s.sender.identity.robot)
    with s.store.transaction():
        s.store.db.executemany("INSERT INTO extension_rates VALUES(?,?,?)",
            [(robot, "stream_frames", s.clock[0])] * 50)
    started = s.clock[0]
    chat = s.observe()
    result = await s.core.send(chat.route, chains("frame"), source=chat.source)
    assert result["state"] == "sent" and s.clock[0] == started
    assert len(s.calls) == 2


@pytest.mark.parametrize("failure", ["format", "prefix", "exception", "expired"])
async def test_partial_failure_is_unknown_and_never_refunded_or_replayed(streaming, failure):
    s = streaming
    chat = s.observe()
    async def generator():
        yield MessageChain([Plain("prefix")])
        if failure == "format":
            yield MessageChain([Plain("changed")]).use_markdown(True)
        elif failure == "prefix":
            yield MessageChain([Plain("replaced")])
        elif failure == "expired":
            s.clock[0] += 3601
            yield MessageChain([Plain("late")])
        else:
            raise RuntimeError("private provider detail must not be echoed")
    with pytest.raises(V2Error) as error:
        await s.core.send(chat.route, generator(), source=chat.source, input_mode="replace", operation_id="failed")
    assert error.value.phase == "result_unknown" and "private provider" not in str(error.value)
    assert len(s.calls) == 1
    assert s.store.operation(chat.route.robot, "failed")["state"] == "unknown"
    assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1
    with pytest.raises(V2Error):
        await s.core.send(chat.route, chains("prefix"), source=chat.source, input_mode="replace", operation_id="failed")
    assert len(s.calls) == 1 and not s.core.tasks


@pytest.mark.parametrize("error_index", [0, 1, 2])
async def test_missing_id_at_each_fragment_keeps_unknown(streaming, error_index):
    s = streaming
    chat = s.observe()
    s.modes[:] = ["ok"] * error_index + ["missing"]
    with pytest.raises(V2Error):
        await s.core.send(chat.route, chains("a", "b"), source=chat.source, operation_id="unknown")
    assert len(s.calls) == error_index + 1
    assert s.store.operation(chat.route.robot, "unknown")["state"] == "unknown"
    assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1


@pytest.mark.parametrize("status", ["401", "429"])
@pytest.mark.parametrize("frame", [0, 1, 2])
async def test_definite_rejection_retry_uses_same_fragment(streaming, status, frame):
    s = streaming
    chat = s.observe()
    s.modes[:] = ["ok"] * frame + [status, "ok"]
    await s.core.send(chat.route, chains("one", "two"), source=chat.source)
    assert s.calls[frame][1] == s.calls[frame + 1][1]
    audit = s.store.delivery_audit(chat.route.robot)
    parent = next(op for op in audit["operations"] if op["lane"] == "send")
    assert parent["attempts"] == 4 and parent["retry_count"] == 1
    assert audit["retry_count_total"] == 1
    assert s.store.db.execute("SELECT used FROM sources").fetchone()[0] == 1


async def test_aggregate_fallback_and_empty_generator(streaming):
    s = streaming
    chat = s.observe("GROUP_AT_MESSAGE_CREATE")
    assert s.core.mode(chat.route) == "aggregate"
    result = await s.core.send(chat.route, chains("hello", " world"), source=chat.source)
    assert result["mode"] == "aggregate" and len(s.calls) == 1
    assert s.calls[0][1]["content"] == "hello world"
    with pytest.raises(V2Error) as error:
        await s.core.send(chat.route, chains("", ""), source=chat.source)
    assert error.value.code == "stream_empty" and len(s.calls) == 1


async def test_cancelled_middle_frame_keeps_unknown_and_closes_generator(streaming):
    s = streaming
    chat = s.observe()
    closed = []
    async def generator():
        try:
            yield MessageChain([Plain("first")])
            yield MessageChain([Plain("second")])
        finally:
            closed.append(True)
    s.modes[:] = ["ok", "wait"]
    task = asyncio.create_task(s.core.send(chat.route, generator(), source=chat.source, operation_id="cancelled"))
    await asyncio.wait_for(s.entered.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed == [True] and not s.core.tasks
    assert s.store.operation(chat.route.robot, "cancelled")["state"] == "unknown"


async def test_confirmed_stream_result_survives_generator_cleanup_failure(streaming):
    s = streaming
    chat = s.observe()
    class Generator:
        count = 0
        def __aiter__(self):
            return self
        async def __anext__(self):
            self.count += 1
            if self.count > 1:
                raise StopAsyncIteration
            return MessageChain([Plain("confirmed")])
        async def aclose(self):
            raise RuntimeError("private cleanup detail")
    result = await s.core.send(chat.route, Generator(), source=chat.source, operation_id="sent-with-warning")
    assert result["state"] == "sent" and result["message_id"] == "real-stream-id"
    assert result["cleanup_error"] == "generator_close_failed" and "private" not in str(result)
    assert s.store.operation(chat.route.robot, "sent-with-warning")["state"] == "sent"
    assert not s.core.tasks and len(s.calls) == 2
@pytest.mark.parametrize("slot", [0, 1, 2])
async def test_stream_timeouts_at_every_fragment_remain_unknown(streaming, slot):
    s = streaming
    chat = s.observe()
    deadline = asyncio.timeout(None)
    s.core.timeout_factory = lambda seconds: deadline
    s.modes[:] = ["ok"] * slot + ["wait"]
    task = asyncio.create_task(s.core.send(chat.route, chains("first", "second"), source=chat.source, operation_id="timeout-stream"))
    await asyncio.wait_for(s.entered.wait(), 2)
    deadline.reschedule(asyncio.get_running_loop().time() - 1)
    with pytest.raises(V2Error) as error:
        await task
    assert error.value.phase == "result_unknown"
    assert s.store.operation(chat.route.robot, "timeout-stream")["state"] == "unknown"
    assert len(s.calls) == slot + 1 and not s.core.tasks


async def test_stream_generation_rotation_stops_continuations(streaming):
    s = streaming
    chat = s.observe()
    def rotated():
        raise V2Error("stale_generation", "Fixture rotated.")
    async def changed():
        yield from_here("first")
        s.sender.guard = rotated
        yield from_here("second")
    def from_here(text):
        from astrbot.core.message.components import Plain
        from astrbot.core.message.message_event_result import MessageChain
        return MessageChain([Plain(text)])
    with pytest.raises(V2Error) as error:
        await s.core.send(chat.route, changed(), source=chat.source, operation_id="rotated")
    assert error.value.code == "stale_generation" and error.value.phase == "result_unknown"
    assert len(s.calls) == 1
