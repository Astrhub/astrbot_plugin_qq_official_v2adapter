"""Owned local blob multipart upload handles for native and service transfers."""

import hashlib
import math

from qq_v2_sdk import text_id
from qq_v2_sdk.api.media import file_type
from qq_v2_sdk.identifiers import child_operation_id

from ..errors import V2Error

__all__ = ("NativeUploadHandle",)


class NativeUploadHandle:
    """An owned local blob and one QQ upload task; close also on cancellation."""

    def __init__(self, view, route, prepared, parent_id, response):
        self.view, self.route, self.prepared = view, route, prepared
        self.parent_id, self.response = parent_id, response
        self.media = view._client._state.sender.media
        self.upload_id = text_id(response.get("upload_id"))
        block = response.get("block_size")
        if not isinstance(block, str) or not block.isdecimal() or not 1 <= int(block) <= 200_000_000:
            raise V2Error("invalid_upload_response", "QQ returned an invalid block size.", phase="result_unknown", status=502)
        self.block = int(block)
        parts = response.get("parts")
        count = math.ceil(prepared.blob.size / self.block)
        if not isinstance(parts, list) or not 1 <= count <= 1024 or len(parts) != count:
            raise V2Error("invalid_upload_response", "QQ returned an incomplete part list.", phase="result_unknown", status=502)
        from .io import media_url
        base = parts[0].get("index") if isinstance(parts[0], dict) else None
        if type(base) is not int or base not in (0, 1):
            raise V2Error("invalid_upload_response", "QQ part index must start at 0 or 1.", phase="result_unknown", status=502)
        for position, part in enumerate(parts):
            actual = min(self.block, prepared.blob.size - position * self.block)
            if (not isinstance(part, dict) or type(part.get("index")) is not int or part["index"] != base + position
                    or part.get("block_size") not in (str(self.block), str(actual))):
                raise V2Error("invalid_upload_response", "QQ part indices or sizes are inconsistent.", phase="result_unknown", status=502)
            media_url(part.get("presigned_url"), upload=True)
        self.parts = parts
        self.index_base = base
        config = response.get("upload_config", {})
        if not isinstance(config, dict):
            raise V2Error("invalid_upload_response", "QQ upload_config must be an object.", phase="result_unknown", status=502)

        def bounded(name, default):
            # The service path accepts any server-issued non-negative integer; mirror it exactly.
            value = config.get(name, default)
            if type(value) is not int or value < 0:
                raise V2Error("invalid_upload_response", f"QQ upload_config {name} is invalid.", phase="result_unknown", status=502)
            return value
        self.retry_timeout = bounded("retry_timeout", 300)  # 0 disables retry waiting, as in the service path.
        self.retry_delay = bounded("retry_delay", 1)
        self.put_done, self.finish_done = set(), set()
        self.closed = False

    def _position(self, index):
        self.view._check()
        self.media.check(self.route)
        if self.closed or self.prepared.closed or self.prepared.binding != self.media.binding(self.route):
            raise V2Error("stale_generation", "The owned upload task is no longer valid.", status=409)
        if type(index) is not int or not self.index_base <= index < self.index_base + len(self.parts):
            raise V2Error("invalid_part_index", "Use a server-issued upload part index.")
        return index - self.index_base

    async def put_part(self, index: int):
        """PUT one server-issued part without QQ authentication or redirect following."""
        position = self._position(index)
        if index in self.put_done:
            raise V2Error("operation_already_attempted", "This part was already uploaded.")
        part = self.parts[position]
        actual = min(self.block, self.prepared.blob.size - position * self.block)
        from ..extensions.state import digest
        key = digest([self.route.robot.appid, self.route.scene, self.route.target, self.parent_id, self.upload_id])
        op = "media-" + hashlib.sha256(self.parent_id.encode()).hexdigest()[:40]
        def check():
            self._position(index)
        try:
            await self.media._put_part(self.route, self.prepared, part, index=position, block=self.block,
                actual=actual, key=key, op=op, parent_op=self.parent_id, upload_id=self.upload_id,
                config={"retry_timeout": self.retry_timeout, "retry_delay": self.retry_delay},
                deadline=self.media.clock() + (self.retry_timeout or self.media.transfer.timeout), check=check)
            self.put_done.add(index)
        except BaseException:
            self.close()
            raise

    async def finish_part(self, index: int):
        """Confirm exactly the original server index after its PUT."""
        position = self._position(index)
        if index not in self.put_done or index in self.finish_done:
            raise V2Error("invalid_part_state", "A part must be PUT once before confirmation.")
        actual = min(self.block, self.prepared.blob.size - position * self.block)
        md5 = hashlib.md5()
        try:
            async for chunk in self.prepared.blob.chunks(position * self.block, actual):
                md5.update(chunk)
            method = self.view.post_group_upload_part_finish if self.route.scene == "group" else self.view.post_c2c_upload_part_finish
            await method(self.route.target, self.upload_id, index, str(actual), md5.hexdigest(),
                         operation_id=child_operation_id(self.parent_id, f"finish:{index}"))
            self.finish_done.add(index)
        except BaseException:
            self.close()
            raise

    async def complete(self, *, srv_send_msg=False):
        """Merge the fully confirmed upload and optionally record one real message."""
        self.media.check(self.route)
        if len(self.finish_done) != len(self.parts):
            raise V2Error("invalid_part_state", "All parts must be PUT and confirmed before merge.")
        method = self.view.post_group_file if self.route.scene == "group" else self.view.post_c2c_file
        try:
            return await method(self.route.target, file_type(self.media_kind), None, srv_send_msg,
                                file_name=self.prepared.input.name, upload_id=self.upload_id,
                                operation_id=child_operation_id(self.parent_id, "files"))
        finally:
            self.close()

    @property
    def media_kind(self):
        return {"image": 1, "video": 2, "record": 3, "file": 4}[self.prepared.kind]

    def close(self):
        if not self.closed:
            self.closed = True
            self.response = None
            self.parts = ()
            self.prepared.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.close()
