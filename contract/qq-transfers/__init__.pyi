"""Continue each task with its original owner-bound instance or event ref.

Keep operation_id for status lookup after an uncertain result. Task IDs are
local to the provider and expire on idle, unload, close or successful finish.
An append receipt means queued, not delivered; finish_stream returns the
sender's receipt. Closing releases local resources and does not undo writes.

After complete_upload, pass the returned file_info as media.file_info in a
msg_type=7 message to the upload target. The completion receipt includes ttl,
file_uuid when supplied by QQ, and message_id for a confirmed srv_send_msg send.
"""

from typing import Protocol

from astrbot.api.star import service_contract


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
