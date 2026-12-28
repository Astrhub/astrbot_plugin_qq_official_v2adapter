"""Stateful JSON transfers use the existing media handles and delivery ledger."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_sdk_native_writes as native_writes
from qq_v2_sdk import RawEnvelope, V2Error
from test_messaging_state import chat_payload

from v2.client import V2Client
from v2.media.io import BlobPool
from v2.media.service import MediaService
from v2.messaging.convert import convert_chat
from v2.messaging.streaming import StreamingCore
from v2.services import transfers
from v2.services.native import NativeService
from v2.services.transfers import TransferService

native = native_writes.native


class Runtime:
    def __init__(self, client, chat):
        self.clients = {client.identity.platform_id: client}
        self.bindings = {token: SimpleNamespace(token=token, star=object()) for token in ("first", "second")}
        self.sources = {"event": chat}

    def client(self, ref):
        client = self.clients[ref["platform_id"]]
        if client.identity.generation != ref["generation"]:
            raise V2Error("stale_generation", "Stale fixture generation.")
        self.binding(ref)
        if "source" in ref:
            chat = self.sources.get(ref["source"])
            if chat is None:
                raise V2Error("stale_source", "Expired fixture source.")
            return client.bind(chat.route, source=chat.source)
        return client

    def binding(self, ref):
        binding = self.bindings.get(ref["owner_token"])
        if binding is None:
            raise V2Error("stale_owner", "Revoked fixture owner.")
        return binding


class LocalPut:
    max_tasks = 1
    timeout = 5

    def __init__(self):
        self.payloads = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()

    async def put(self, url, *, blob, offset, count, request_seconds):
        self.payloads.append(blob.read(offset, count))
        self.entered.set()
        await self.release.wait()

    async def close(self):
        self.release.set()


@pytest.fixture
async def service(native, tmp_path):
    client = native.client
    identity = client.identity
    now = native.clock[0]
    chat = convert_chat(identity, RawEnvelope(chat_payload("C2C_MESSAGE_CREATE", timestamp=now), now))
    native.store.observe(chat)
    runtime = Runtime(client, chat)
    ref = {"platform_id": identity.platform_id, "generation": identity.generation,
           "owner_token": "first", "source": "event"}
    pool = BlobPool(tmp_path / "transfer-media")
    put = LocalPut()
    media = MediaService(identity, native.http, native.extension, pool, transfer=put)
    core = StreamingCore(client._state.sender, native.extension)
    client._state.sender.media = media
    client._state.streaming = core
    api = TransferService(runtime)
    try:
        yield SimpleNamespace(api=api, runtime=runtime, identity=identity, ref=ref, pool=pool,
                              put=put, native=native, core=core)
    finally:
        await api.close()
        await core.close()
        await media.close()
        pool.close()


def upload(s, *, ref=None, operation_id="upload"):
    return s.api.begin_upload(s.ref if ref is None else ref, "group", "g", "base64://YWI=",
                              name="a.png", operation_id=operation_id)


def stream(s, *, ref=None, operation_id="stream", **options):
    return s.api.begin_stream(s.ref if ref is None else ref, "c2c", "user-one",
                              operation_id=operation_id, **options)


@pytest.mark.parametrize("send", [False, True])
async def test_completed_upload_returns_a_consumable_media_ticket_only_to_its_owner(service, send, caplog):
    caplog.set_level("DEBUG")
    s = service
    start = await upload(s)
    task_id = start["task_id"]
    assert start == {"task_id": task_id, "operation_id": "upload", "part_indices": [1]}
    assert task_id not in ("upload", "task-001") and s.pool.used == 2
    with pytest.raises(V2Error) as incomplete:
        await s.api.complete_upload(s.ref, task_id)
    assert incomplete.value.code == "invalid_part_state"

    await s.api.put_part(s.ref, task_id, 1)
    with pytest.raises(V2Error) as repeated:
        await s.api.put_part(s.ref, task_id, 1)
    assert repeated.value.code == "operation_already_attempted"
    await s.api.finish_part(s.ref, task_id, 1)
    with pytest.raises(V2Error) as denied:
        await s.api.complete_upload({**s.ref, "owner_token": "second"}, task_id, srv_send_msg=send)
    assert denied.value.code == "unknown_transfer" and len(s.native.calls) == 2

    receipt = await s.api.complete_upload(s.ref, task_id, srv_send_msg=send)
    assert receipt == {"task_id": task_id, "operation_id": "upload", "completion_operation_id": "upload:files",
                       "state": "completed", "file_info": "sensitive-file-info", "ttl": 300,
                       **({"message_id": "native-sent"} if send else {})}
    assert receipt["file_info"] not in json.dumps(denied.value.as_dict())
    assert s.put.payloads == [b"ab"] and not s.pool.blobs
    assert [call[1].rsplit("/", 1)[1] for call in s.native.calls] == ["upload_prepare", "upload_part_finish", "files"]
    with pytest.raises(V2Error) as stale:
        await s.api.complete_upload(s.ref, task_id)
    assert stale.value.code == "unknown_transfer"
    if not send:
        media = {"file_info": receipt["file_info"]}
        sent = await NativeService(s.runtime).post_group_message(s.ref, "g", msg_type=7, media=media,
                                                                 operation_id="send-uploaded-file")
        assert sent["id"] == "native-sent"
        assert s.native.calls[-1][:3] == ("POST", "https://api.bot.qq.com/v2/groups/g/messages",
                                         {"msg_type": 7, "media": media})
    assert receipt["file_info"] not in "\n".join(s.native.store.db.iterdump())
    assert receipt["file_info"] not in caplog.text


async def test_owner_revoked_during_merge_cannot_receive_completed_ticket(service, monkeypatch):
    s = service
    task_id = (await upload(s))["task_id"]
    await s.api.put_part(s.ref, task_id, 1)
    await s.api.finish_part(s.ref, task_id, 1)
    request = s.native.http.request

    async def revoke_binding(spec, **kwargs):
        response = await request(spec, **kwargs)
        s.runtime.bindings.pop(s.ref["owner_token"])
        return response

    monkeypatch.setattr(s.native.http, "request", revoke_binding)
    with pytest.raises(V2Error) as withheld:
        await s.api.complete_upload(s.ref, task_id)
    assert withheld.value.code == "transfer_closed" and withheld.value.operation_id == "upload"
    assert "sensitive-file-info" not in json.dumps(withheld.value.as_dict())
    assert not s.pool.blobs and len(s.native.calls) == 3
    retained = s.native.extension.operation(s.identity.robot, "upload:files")
    assert retained["state"] == "succeeded" and retained["result"] == {"ttl": 300, "file_uuid": None}


async def test_upload_rejects_python_file_objects_before_native_prepare(service):
    import io

    s = service
    with io.BytesIO(b"ab") as file:
        with pytest.raises(V2Error) as failure:
            await s.api.begin_upload(s.ref, "group", "g", file)
        assert failure.value.code == "invalid_media_input" and not file.closed
    assert not s.native.calls and not s.pool.blobs


async def test_known_task_ids_do_not_cross_owner_source_or_generation(service):
    s = service
    task_id = (await upload(s))["task_id"]
    with pytest.raises(V2Error) as wrong_owner:
        await s.api.put_part({**s.ref, "owner_token": "second"}, task_id, 1)
    assert wrong_owner.value.code == "unknown_transfer"
    without_source = {k: v for k, v in s.ref.items() if k != "source"}
    with pytest.raises(V2Error) as wrong_source:
        await s.api.close_upload(without_source, task_id)
    assert wrong_source.value.code == "unknown_transfer"
    s.runtime.sources.clear()
    with pytest.raises(V2Error) as expired_source:
        await s.api.finish_part(s.ref, task_id, 1)
    assert expired_source.value.code == "stale_source"

    generation_task = (await upload(s, ref=without_source, operation_id="generation"))["task_id"]
    replacement = replace(s.identity, generation="replacement")
    s.runtime.clients[s.identity.platform_id] = V2Client(replacement)
    with pytest.raises(V2Error) as old_ref:
        await s.api.close_upload(s.ref, task_id)
    assert old_ref.value.code == "stale_generation"
    with pytest.raises(V2Error) as new_ref:
        await s.api.close_upload({**without_source, "generation": "replacement"}, generation_task)
    assert new_ref.value.code == "unknown_transfer"
    s.api.revoke_instance(replacement)
    assert s.pool.used == 4
    s.api.revoke_instance(s.identity)
    assert not s.pool.blobs and not s.put.payloads


@pytest.mark.parametrize("abort", ["close", "cancel", "owner", "instance", "shutdown"])
async def test_abort_while_put_is_running_releases_blob_and_never_repeats(service, abort):
    s = service
    task_id = (await upload(s))["task_id"]
    s.put.release.clear()
    running = asyncio.create_task(s.api.put_part(s.ref, task_id, 1))
    await asyncio.wait_for(s.put.entered.wait(), 2)
    with pytest.raises(V2Error) as busy:
        await s.api.finish_part(s.ref, task_id, 1)
    assert busy.value.code == "transfer_busy"

    if abort == "cancel":
        running.cancel()
    elif abort == "close":
        assert (await s.api.close_upload(s.ref, task_id))["state"] == "closed"
    elif abort == "owner":
        s.api.revoke_owner(s.runtime.binding(s.ref).star)
    elif abort == "instance":
        s.api.revoke_instance(s.identity)
    else:
        await s.api.close()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert not s.pool.blobs and s.put.payloads == [b"ab"]
    assert len(s.native.calls) == 1
    with pytest.raises(V2Error):
        await s.api.put_part(s.ref, task_id, 1)
    with pytest.raises(V2Error):
        await s.api.complete_upload(s.ref, task_id)
    assert all(not call[1].endswith("/files") for call in s.native.calls)


async def test_unload_during_begin_releases_unpublished_upload(service, monkeypatch):
    s = service
    entered = asyncio.Event()
    request = s.native.http.request

    async def blocked(spec, **kwargs):
        await request(spec, **kwargs)
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(s.native.http, "request", blocked)
    preparing = asyncio.create_task(upload(s))
    await asyncio.wait_for(entered.wait(), 2)
    assert s.pool.used == 2
    s.api.revoke_owner(s.runtime.binding(s.ref).star)
    with pytest.raises(asyncio.CancelledError):
        await preparing
    assert not s.pool.blobs and len(s.native.calls) == 1


async def test_full_queue_rejects_one_fragment_without_blocking_finish(service, monkeypatch):
    s = service
    monkeypatch.setattr(transfers, "_QUEUE_SIZE", 2)
    start = await stream(s, input_mode="replace", markdown=False)
    task_id = start["task_id"]
    assert start["mode"] == "native"
    await s.api.append_stream(s.ref, task_id, "a")
    await s.api.append_stream(s.ref, task_id, "ab")
    with pytest.raises(V2Error) as full:
        await s.api.append_stream(s.ref, task_id, "abc")
    assert full.value.code == "stream_queue_full" and not s.native.calls
    result = await s.api.finish_stream(s.ref, task_id)
    assert json.loads(json.dumps(result)) == result
    assert (result["operation_id"], result["message_id"], result["mode"]) == ("stream", "stream-001", "native")
    bodies = [call[2] for call in s.native.calls]
    assert [body["content_raw"] for body in bodies] == ["a", "ab", "ab"]
    assert all(body["msg_id"] == "msg-one" and body["msg_seq"] == 1 for body in bodies)
    assert s.native.store.operation(s.identity.robot, "stream")["state"] == "sent"
    assert not s.core.tasks


async def test_unknown_stream_outcome_is_not_replayed_under_the_same_operation_id(service):
    s = service
    s.native.failure.append(V2Error("fixture_timeout", "No receipt.", phase="result_unknown"))
    for attempt in range(2):
        task_id = (await stream(s))["task_id"]
        await s.api.append_stream(s.ref, task_id, "same")
        with pytest.raises(V2Error) as failure:
            await s.api.finish_stream(s.ref, task_id)
        if attempt == 0:
            assert failure.value.phase == "result_unknown" and failure.value.operation_id == "stream"
        assert len(s.native.calls) == 1 and not s.core.tasks
    assert s.native.store.operation(s.identity.robot, "stream")["state"] == "unknown"


async def test_cancel_finish_does_not_send_a_final_frame_or_leave_waiters(service, monkeypatch):
    s = service
    entered = asyncio.Event()
    request = s.native.http.request

    async def blocked(spec, **kwargs):
        await request(spec, **kwargs)
        entered.set()
        await asyncio.Future()

    monkeypatch.setattr(s.native.http, "request", blocked)
    task_id = (await stream(s))["task_id"]
    await s.api.append_stream(s.ref, task_id, "first")
    finishing = asyncio.create_task(s.api.finish_stream(s.ref, task_id))
    await asyncio.wait_for(entered.wait(), 2)
    with pytest.raises(V2Error) as late:
        await s.api.append_stream(s.ref, task_id, "late")
    assert late.value.code == "stream_finishing"
    with pytest.raises(V2Error) as duplicate:
        await s.api.finish_stream(s.ref, task_id)
    assert duplicate.value.code == "stream_finishing"
    finishing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await finishing
    assert len(s.native.calls) == 1 and not s.core.tasks
    assert s.native.store.operation(s.identity.robot, "stream")["state"] == "unknown"


@pytest.mark.parametrize("abort", ["close", "instance"])
async def test_abort_after_first_frame_does_not_finish_partial_stream(service, monkeypatch, abort):
    s = service
    entered = asyncio.Event()
    request = s.native.http.request

    async def recorded(spec, **kwargs):
        result = await request(spec, **kwargs)
        entered.set()
        return result

    monkeypatch.setattr(s.native.http, "request", recorded)
    task_id = (await stream(s))["task_id"]
    await s.api.append_stream(s.ref, task_id, "partial")
    await asyncio.wait_for(entered.wait(), 2)
    if abort == "close":
        assert (await s.api.close_stream(s.ref, task_id))["state"] == "closed"
    else:
        s.api.revoke_instance(s.identity)
        await s.api.close()
    assert not s.core.tasks and [call[2]["input_state"] for call in s.native.calls] == [1]
    assert s.native.store.operation(s.identity.robot, "stream")["state"] == "unknown"


async def test_revocation_keeps_another_owners_stream_usable(service):
    s = service
    first = (await stream(s))["task_id"]
    other_ref = {**s.ref, "owner_token": "second"}
    second = (await stream(s, ref=other_ref, operation_id=None, use_fallback=True))["task_id"]
    assert first != second
    with pytest.raises(V2Error) as denied:
        await s.api.close_stream(other_ref, first)
    assert denied.value.code == "unknown_transfer"
    s.api.revoke_owner(s.runtime.binding(s.ref).star)
    with pytest.raises(V2Error) as expired:
        await s.api.append_stream(s.ref, first, "unloaded")
    assert expired.value.code == "unknown_transfer"
    await s.api.append_stream(other_ref, second, "kept")
    result = await s.api.finish_stream(other_ref, second)
    assert result["mode"] == "aggregate" and len(s.native.calls) == 1


async def test_idle_expiry_releases_upload_and_aborts_waiting_stream(service, monkeypatch):
    s = service
    monkeypatch.setattr(transfers, "_IDLE_SECONDS", 0)
    upload_id = (await upload(s))["task_id"]
    stream_id = (await stream(s))["task_id"]
    async with asyncio.timeout(2):
        while s.pool.blobs or s.core.tasks:
            await asyncio.sleep(0)
    with pytest.raises(V2Error) as upload_expired:
        await s.api.close_upload(s.ref, upload_id)
    with pytest.raises(V2Error) as stream_expired:
        await s.api.close_stream(s.ref, stream_id)
    assert upload_expired.value.code == stream_expired.value.code == "unknown_transfer"
    assert len(s.native.calls) == 1
