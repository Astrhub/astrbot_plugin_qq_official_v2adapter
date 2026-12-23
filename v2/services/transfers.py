"""Owned JSON handles over the native multipart and streaming services."""

import asyncio
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Protocol
from uuid import uuid4

from astrbot.api.star import service_contract
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk import V2Error, text_id
from qq_v2_sdk.identifiers import child_operation_id

from ..media.upload_handle import NativeUploadHandle
from ..models import InstanceKey

_IDLE_SECONDS = 120
_MAX_TRANSFERS = 32
_QUEUE_SIZE = 8


@service_contract("qq-transfers")
class QQTransfers(Protocol):
    """Use the same bound instance or event reference throughout each transfer."""

    async def begin_upload(self, ref: dict, scene: str, target: str, file: str, *, kind: str = "image",
                           name: str = "upload", operation_id: str | None = None) -> dict:
        """Prepare a local path or base64 string; return task_id, operation_id and part_indices."""
        ...

    async def put_part(self, ref: dict, task_id: str, index: int) -> dict:
        """Upload the data for one server-issued part index."""
        ...

    async def finish_part(self, ref: dict, task_id: str, index: int) -> dict:
        """Confirm one previously uploaded part."""
        ...

    async def complete_upload(self, ref: dict, task_id: str, *, srv_send_msg: bool = False) -> dict:
        """Return file_info and ttl to the upload owner, with message_id if QQ sent the file."""
        ...

    async def close_upload(self, ref: dict, task_id: str) -> dict:
        """Release local upload resources without merging or replaying the upload."""
        ...

    async def begin_stream(self, ref: dict, scene: str, target: str, *, input_mode: str = "append",
                           use_fallback: bool = False, markdown: bool | None = None,
                           operation_id: str | None = None) -> dict:
        """Open one bounded text stream and return its task_id and operation_id."""
        ...

    async def append_stream(self, ref: dict, task_id: str, text: str) -> dict:
        """Queue text without waiting for delivery; a full queue rejects the fragment."""
        ...

    async def finish_stream(self, ref: dict, task_id: str) -> dict:
        """Finish the stream once and wait for the native delivery receipt."""
        ...

    async def close_stream(self, ref: dict, task_id: str) -> dict:
        """Abort local streaming; previously attempted frames are not undone or replayed."""
        ...


@dataclass(repr=False)
class _Transfer:
    identity: InstanceKey
    token: str
    star: object
    source: str | None
    operation_id: str
    task_id: str = field(default_factory=lambda: uuid4().hex)
    timer: asyncio.TimerHandle | None = None
    worker: asyncio.Task | None = None

    def receipt(self, **fields):
        return {"task_id": self.task_id, "operation_id": self.operation_id, **fields}

    def stop_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


@dataclass(repr=False)
class _Upload(_Transfer):
    handle: NativeUploadHandle | None = None

    def release(self):
        if self.handle is not None:
            self.handle.close()
            self.handle = None


@dataclass(repr=False)
class _Stream(_Transfer):
    # The extra slot lets finish signal EOF even when all data slots are occupied.
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(_QUEUE_SIZE + 1))
    finishing: bool = False

    async def chains(self, markdown):
        while (text := await self.queue.get()) is not None:
            yield MessageChain().message(text).use_markdown(markdown)


class TransferService:
    def __init__(self, runtime):
        self._runtime = runtime
        self._jobs: dict[str, _Transfer] = {}
        self._workers: set[asyncio.Task] = set()
        self._closed = False

    def _resolve(self, ref):
        client = self._runtime.client(ref)
        binding = self._runtime.binding(ref)
        if self._closed:
            raise V2Error("service_stopped", "The transfer service is closed.", status=503)
        return client, binding

    def _new(self, kind, ref, client, binding, operation_id):
        operation_id = uuid4().hex if operation_id is None else text_id(operation_id)
        if len(self._jobs) >= _MAX_TRANSFERS or len(self._workers) >= _MAX_TRANSFERS:
            raise V2Error("transfer_capacity", "Too many open transfers.", status=429)
        if any(job.identity == client.identity and job.operation_id == operation_id for job in self._jobs.values()):
            raise V2Error("operation_conflict", "This operation already has an open transfer.", status=409,
                          operation_id=operation_id)
        job = kind(client.identity, binding.token, binding.star, ref.get("source"), operation_id)
        self._jobs[job.task_id] = job
        return job

    def _get[T: _Transfer](self, ref, task_id, kind: type[T]) -> T:
        client, binding = self._resolve(ref)
        job = self._jobs.get(text_id(task_id))
        if (not isinstance(job, kind) or job.identity != client.identity or job.token != binding.token
                or job.star is not binding.star or job.source != ref.get("source")):
            raise V2Error("unknown_transfer", "No such live transfer for this reference.", status=404)
        return job

    def _check_live(self, job):
        if self._jobs.get(job.task_id) is not job:
            raise V2Error("transfer_closed", "The transfer was closed while its native operation was running.",
                          status=409, phase="result_unknown", operation_id=job.operation_id)

    def _arm(self, job):
        job.stop_timer()
        job.timer = asyncio.get_running_loop().call_later(_IDLE_SECONDS, self._retire, job)

    def _start(self, job, coro):
        task = asyncio.create_task(coro)
        job.worker = task
        self._workers.add(task)
        task.add_done_callback(self._worker_done)
        return task

    def _worker_done(self, task):
        self._workers.discard(task)
        if not task.cancelled():
            # An abandoned stream has no waiter; its exception remains available until expiry.
            task.exception()

    def _retire(self, job):
        if self._jobs.pop(job.task_id, None) is None:
            return
        job.stop_timer()
        task = job.worker
        if task is not None and not task.done():
            if not task.cancelling():
                task.cancel()
            if isinstance(job, _Upload):
                task.add_done_callback(lambda _: job.release())
        elif isinstance(job, _Upload):
            job.release()

    async def _abort(self, job):
        worker = job.worker
        self._retire(job)
        if worker is not None and not worker.done():
            await asyncio.wait((worker,))
        return job.receipt(state="closed")

    async def _upload_step(self, ref, job, method, *args, **kwargs):
        if job.worker is not None:
            raise V2Error("transfer_busy", "An upload step is already running.", status=409,
                          operation_id=job.operation_id)
        job.stop_timer()
        try:
            result = await self._start(job, method(*args, **kwargs))
            try:
                self._get(ref, job.task_id, _Upload)
            except V2Error:
                self._retire(job)
                raise V2Error("transfer_closed", "The upload step completed after its binding changed; do not replay it.",
                              status=409, phase="partial", operation_id=job.operation_id) from None
            return result
        except V2Error as exc:
            if exc.operation_id is None:
                exc.operation_id = job.operation_id
            if exc.phase == "result_unknown":
                self._retire(job)
            raise
        except BaseException:
            self._retire(job)
            raise
        finally:
            job.worker = None
            if job.handle is None or job.handle.closed:
                self._retire(job)
            elif job.task_id in self._jobs:
                self._arm(job)

    async def begin_upload(self, ref: dict, scene: str, target: str, file: str, *, kind: str = "image",
                           name: str = "upload", operation_id: str | None = None) -> dict:
        """Prepare one owned native upload without exposing its signed URLs."""
        client, binding = self._resolve(ref)
        if not all(type(value) is str for value in (scene, target, file, kind, name)) or scene not in ("group", "c2c"):
            raise V2Error("invalid_media_input", "Provide string media parameters and a group or C2C target.")
        text_id(target)
        view = client.qq.with_options(owner=binding.star)
        job = self._new(_Upload, ref, client, binding, operation_id)

        async def prepare():
            job.handle = await view.begin_upload(scene, target, file, kind=kind, name=name,
                                                 operation_id=job.operation_id)
            return job.receipt(part_indices=[part["index"] for part in job.handle.parts])

        return await self._upload_step(ref, job, prepare)

    async def put_part(self, ref: dict, task_id: str, index: int) -> dict:
        """PUT exactly one part through the owned native handle."""
        job = self._get(ref, task_id, _Upload)
        await self._upload_step(ref, job, job.handle.put_part, index)
        return job.receipt(index=index, state="uploaded")

    async def finish_part(self, ref: dict, task_id: str, index: int) -> dict:
        """Confirm exactly one part through the owned native handle."""
        job = self._get(ref, task_id, _Upload)
        await self._upload_step(ref, job, job.handle.finish_part, index)
        return job.receipt(index=index, state="confirmed")

    async def complete_upload(self, ref: dict, task_id: str, *, srv_send_msg: bool = False) -> dict:
        """Return the native media ticket to the verified owner after a successful merge."""
        job = self._get(ref, task_id, _Upload)
        if type(srv_send_msg) is not bool:
            raise V2Error("invalid_request", "srv_send_msg must be a boolean.")
        result = await self._upload_step(ref, job, job.handle.complete, srv_send_msg=srv_send_msg)
        fields = {"file_info": result["file_info"], "ttl": result["ttl"],
                  "completion_operation_id": child_operation_id(job.operation_id, "files")}
        if isinstance(result.get("file_uuid"), str):
            fields["file_uuid"] = result["file_uuid"]
        if srv_send_msg:
            fields["message_id"] = result["id"]
        return job.receipt(state="completed", **fields)

    async def close_upload(self, ref: dict, task_id: str) -> dict:
        """Abort and release this upload without merging it."""
        return await self._abort(self._get(ref, task_id, _Upload))

    async def begin_stream(self, ref: dict, scene: str, target: str, *, input_mode: str = "append",
                           use_fallback: bool = False, markdown: bool | None = None,
                           operation_id: str | None = None) -> dict:
        """Start one native consumer of the task's bounded text queue."""
        client, binding = self._resolve(ref)
        if (not all(type(value) is str for value in (scene, target, input_mode)) or input_mode not in ("append", "replace")
                or type(use_fallback) is not bool or (markdown is not None and type(markdown) is not bool)):
            raise V2Error("invalid_stream", "Use a string scene and target, append or replace mode, and boolean options.")
        view = client.qq.with_options(owner=binding.star)
        mode = view.streaming_mode(scene, target, use_fallback=use_fallback)
        job = self._new(_Stream, ref, client, binding, operation_id)

        async def send():
            try:
                async with aclosing(job.chains(markdown)) as chains:
                    return await view.send_streaming(scene, target, chains, input_mode=input_mode,
                                                     use_fallback=use_fallback, operation_id=job.operation_id)
            except V2Error as exc:
                if exc.operation_id is None:
                    exc.operation_id = job.operation_id
                raise

        self._start(job, send())
        self._arm(job)
        return job.receipt(mode=mode)

    async def append_stream(self, ref: dict, task_id: str, text: str) -> dict:
        """Accept one bounded fragment, rejecting backpressure before enqueueing."""
        job = self._get(ref, task_id, _Stream)
        if job.finishing:
            raise V2Error("stream_finishing", "Stream input is closed.", status=409, operation_id=job.operation_id)
        if job.worker.done():
            self._retire(job)
            job.worker.result()
            raise V2Error("stream_closed", "The stream consumer has stopped.", status=409, operation_id=job.operation_id)
        if type(text) is not str or len(text) > 4096:
            raise V2Error("invalid_stream", "Provide a text fragment of at most 4096 characters.")
        try:
            text.encode("utf-8")
        except UnicodeEncodeError:
            raise V2Error("invalid_stream", "The text fragment must be valid UTF-8.") from None
        if job.queue.qsize() >= _QUEUE_SIZE:
            raise V2Error("stream_queue_full", "This fragment was not queued.", status=429, operation_id=job.operation_id)
        job.queue.put_nowait(text)
        self._arm(job)
        return job.receipt(state="queued")

    async def finish_stream(self, ref: dict, task_id: str) -> dict:
        """Drain accepted fragments and return the shared sender's final receipt."""
        job = self._get(ref, task_id, _Stream)
        if job.finishing:
            raise V2Error("stream_finishing", "Stream input is closed.", status=409, operation_id=job.operation_id)
        job.finishing = True
        job.stop_timer()
        job.queue.put_nowait(None)
        try:
            result = await job.worker
            self._check_live(job)
            fields = ("message_id", "mode", "state", "msg_seq", "index", "remain_msg_len", "ref_idx",
                      "timestamp", "wire_started", "delivery", "trace_id")
            return job.receipt(**{key: result[key] for key in fields if key in result})
        finally:
            self._retire(job)

    async def close_stream(self, ref: dict, task_id: str) -> dict:
        """Stop the consumer without implicitly finishing or resending the stream."""
        return await self._abort(self._get(ref, task_id, _Stream))

    def revoke_owner(self, star):
        """Invalidate the unloading Star's handles before its next service call."""
        for job in tuple(self._jobs.values()):
            if job.star is star:
                self._retire(job)

    def revoke_instance(self, identity):
        """Invalidate only handles belonging to the stopped platform generation."""
        for job in tuple(self._jobs.values()):
            if job.identity == identity:
                self._retire(job)

    async def close(self):
        """Invalidate all handles and wait for outstanding native work to unwind."""
        self._closed = True
        for job in tuple(self._jobs.values()):
            self._retire(job)
        if self._workers:
            await asyncio.wait(tuple(self._workers))
