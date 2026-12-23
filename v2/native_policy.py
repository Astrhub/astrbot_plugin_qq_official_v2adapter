"""Host policy methods that keep adapter validation and ledger semantics."""

from copy import deepcopy
from typing import Any
from uuid import uuid4

from qq_v2_sdk import (
    RequestSpec,
    V2Error,
    media_url,
    not_ready,
    official_tuwen_card,
    text_id,
)
from qq_v2_sdk.api.group_admin import ids, partial_blacklist, removal_result, timestamp
from qq_v2_sdk.api.guild_admin import (
    mute_batch_response,
    mute_fields,
    patch_fields,
    permission_fields,
    role_fields,
)
from qq_v2_sdk.api.material import IMAGE_CONTENT_TYPES, MAX_IMAGE_BYTES, hex_digest
from qq_v2_sdk.api.media import NativeMediaMixin, file_type, filename
from qq_v2_sdk.api.menus import panel_body, returned_field
from qq_v2_sdk.api.messages import fields, source_fields
from qq_v2_sdk.api.reads import page_cursor, page_limit, segment
from qq_v2_sdk.identifiers import child_operation_id

from .media.upload_handle import NativeUploadHandle

__all__ = ("NativeHostPolicy",)


class _FileBodyCapture(NativeMediaMixin):
    """Capture the SDK-validated file upload request without sending it."""

    def __init__(self):
        self.captured = None

    async def _native_write(self, method, path, body, **kwargs):
        self.captured = (method, path, body, kwargs)
        return body


def _file_receipt(data):
    if (not isinstance(data, dict) or not isinstance(data.get("file_info"), str) or not data["file_info"]
            or type(data.get("ttl")) is not int or data["ttl"] < 0):
        raise V2Error("invalid_upload_response", "QQ did not return usable file_info.", status=502, phase="result_unknown")


class NativeHostPolicy:
    _client: Any
    _options: Any
    _check: Any
    _operation_id: Any
    _schedule: Any
    with_options: Any

    @property
    def http(self):
        return self._client._state.http

    @property
    def identity(self):
        return self._client.identity

    @property
    def options(self):
        return self._options

    async def _native_read(self, path, *, params=None, json_body=None):
        self._check()
        http = self._client._state.http
        if http is None:
            raise not_ready()
        result = await http.request(RequestSpec(self._client.identity.robot.environment, "GET", path,
                                                params=params, json_body=json_body), before_send=self._check)
        self._check()
        return result.data

    async def get_group_announces(self, group_openid: str, cursor: str | None = None,
                                  limit: int | None = None) -> dict:
        """Read one group announcement page, preserving the official next_cursor."""
        params = {}
        if cursor is not None:
            params["cursor"] = page_cursor(cursor)
        if limit is not None:
            params["limit"] = page_limit(limit, 50)
        return await self._native_read(f"/v2/groups/{segment(group_openid)}/announces", params=params)

    async def _native_send(self, scene, target, path, body, *, operation_id=None, file_image=None):
        self._check()
        sender = self._client._state.sender
        if sender is None:
            raise not_ready()
        source_fields(body)
        route = self._client.route_for(scene, target)
        prepared = None
        if file_image is not None:
            from .media.types import MediaInput
            if sender.media is None:
                raise not_ready()
            prepared = await sender.media.prepare(route, MediaInput("image", file_image, "image"))
        try:
            return await sender.send_native(route, path, body, operation_id=self._operation_id(operation_id),
                                            prepared=prepared, guard=self._check)
        except BaseException:
            if prepared is not None:
                prepared.close()
            raise

    async def _native_write(self, method, path, body, *, kind, operation_id=None, scene=None, target=None,
                            params=None, allow_message=False, allow_panel=False, response_check=None):
        self._check()
        state = self._client._state
        if state.extension_state is None or state.http is None or state.sender is None:
            raise not_ready()
        if allow_panel:
            if state.management is None:
                raise not_ready()
            state.management.check(panel=True)
        elif not allow_message:
            manager = state.management
            if manager is None:
                raise not_ready()
            manager.check()
        route = self._client.route_for(scene, target) if scene is not None and (allow_message or kind.startswith("recall_") or kind == "patch_guild_message") else None
        if route is not None:
            state.sender.check(route, None)
        op_id = self._operation_id(operation_id) or uuid4().hex
        op_id = text_id(op_id)
        captured = []
        def validate(result):
            captured.append(result)
            if response_check is not None:
                response_check(result)
            if kind == "create_dms":
                if not isinstance(result, dict) or not isinstance(result.get("guild_id"), str):
                    raise V2Error("invalid_native_response", "QQ returned no usable DM guild ID.", phase="result_unknown", status=502)
                return {"guild_id": result["guild_id"]}
            if kind == "upload_prepare":
                if not isinstance(result, dict) or not isinstance(result.get("upload_id"), str) or not result["upload_id"]:
                    raise V2Error("invalid_upload_response", "QQ returned no upload task ID.", phase="result_unknown", status=502)
                return {"upload_id": result["upload_id"]}
            if kind == "media_image_prepare":
                if (not isinstance(result, dict) or not isinstance(result.get("upload_id"), str) or not result["upload_id"]
                        or not isinstance(result.get("presigned_url"), str) or not result["presigned_url"]):
                    raise V2Error("invalid_upload_response", "QQ returned no usable media image upload task.", phase="result_unknown", status=502)
                return {"upload_id": result["upload_id"]}  # The presigned URL is transient and never persisted.
            if kind == "media_image_complete":
                if (not isinstance(result, dict) or not isinstance(result.get("image_id"), str) or not result["image_id"]
                        or not isinstance(result.get("url"), str) or not result["url"].startswith("qqbot-media://")
                        or type(result.get("ttl")) is not int or result["ttl"] < 0):
                    raise V2Error("invalid_upload_response", "QQ returned no usable media image reference.", phase="result_unknown", status=502)
                return {"image_id": result["image_id"], "url": result["url"], "ttl": result["ttl"]}  # preview_url stays transient.
            if kind == "upload_files":
                if (not isinstance(result, dict) or not isinstance(result.get("file_info"), str) or not result["file_info"]
                        or type(result.get("ttl")) is not int or result["ttl"] < 0):
                    raise V2Error("invalid_upload_response", "QQ did not return a usable file_info.", phase="result_unknown", status=502)
                return {"file_uuid": result.get("file_uuid") if isinstance(result.get("file_uuid"), str) else None, "ttl": result["ttl"]}
            if kind == "create_panel":
                return {"state": "succeeded", "panel_id": text_id(result["panel_id"])}
            if kind in {"update_panel", "put_menu"}:
                return {"state": "succeeded", "version": result["version"]}
            if result not in (None, {}) and not isinstance(result, dict):
                raise V2Error("invalid_native_response", "QQ returned an invalid mutation result.", phase="result_unknown", status=502)
            return {"state": "succeeded"}
        def before_send():
            self._check()
            if allow_panel:
                state.management.check(panel=True)
            elif not allow_message:
                state.management.check()
            if route is not None:
                state.sender.check(route, None)
        await state.extension_state.execute(state.http,
            RequestSpec(self._client.identity.robot.environment, method, path, params=params, json_body=body),
            op_id=op_id, kind=kind, validate=validate, before_send=before_send,
            context={"scene": scene, "target": target} if scene is not None else {})
        if not captured:
            raise V2Error("operation_result_not_retained", "The native mutation result is not safely reconstructible; do not replay.",
                          status=410, operation_id=op_id)
        return captured[0]

    async def _native_file(self, scene, target, value, url, srv_send_msg, *, file_name=None,
                           upload_id=None, file_data=None, operation_id=None):
        capture = _FileBodyCapture()
        method_fn = NativeMediaMixin.post_group_file if scene == "group" else NativeMediaMixin.post_c2c_file
        await method_fn(capture, target, value, url, srv_send_msg,
                        file_name=file_name, upload_id=upload_id, file_data=file_data,
                        operation_id=operation_id)
        if capture.captured is None or capture.captured[0] != "POST":
            raise V2Error("invalid_request", "Direct file upload did not produce a POST request.")
        method, path, body, _ = capture.captured
        if srv_send_msg:
            self._check()
            sender = self._client._state.sender
            if sender is None:
                raise not_ready()
            return await sender.send_native(self._client.route_for(scene, target), path, body,
                                            operation_id=self._operation_id(operation_id), response_check=_file_receipt,
                                            guard=self._check)
        return await self._native_write(method, path, body, kind="upload_files", operation_id=operation_id,
                                        scene=scene, target=target, allow_message=True)

    async def _native_prepare(self, scene, target, value, file_size, file_name, md5, sha1, md5_10m, *, operation_id=None):
        file_type(value)
        filename(file_name)
        if (isinstance(file_size, bool) or not isinstance(file_size, (int, str)) or not str(file_size).isdecimal()
                or not 1 <= int(file_size) <= 200_000_000):
            raise V2Error("invalid_file_size", "QQ file_size must be 1..200000000 bytes.")
        for name, digest, width in (("md5", md5, 32), ("sha1", sha1, 40), ("md5_10m", md5_10m, 32)):
            if not isinstance(digest, str) or len(digest) != width or any(c not in "0123456789abcdefABCDEF" for c in digest):
                raise V2Error("invalid_hash", f"Invalid {name} checksum.")
        path = ("/v2/groups/" if scene == "group" else "/v2/users/") + segment(target) + "/upload_prepare"
        body = {"file_type": value, "file_size": str(file_size), "file_name": file_name,
                "md5": md5, "sha1": sha1, "md5_10m": md5_10m}
        return await self._native_write("POST", path, body, kind="upload_prepare", operation_id=operation_id,
                                        scene=scene, target=target, allow_message=True)

    async def _native_part_finish(self, scene, target, upload_id, part_index, block_size, md5, *, operation_id=None):
        text_id(upload_id)
        if type(part_index) is not int or part_index < 0 or isinstance(block_size, bool) or not isinstance(block_size, (int, str)) or not str(block_size).isdecimal() or int(block_size) <= 0:
            raise V2Error("invalid_part_index", "Use a server-issued nonnegative part index and actual byte count.")
        if not isinstance(md5, str) or len(md5) != 32 or any(c not in "0123456789abcdefABCDEF" for c in md5):
            raise V2Error("invalid_hash", "Part MD5 is invalid.")
        path = ("/v2/groups/" if scene == "group" else "/v2/users/") + segment(target) + "/upload_part_finish"
        body = {"upload_id": upload_id, "part_index": part_index, "block_size": str(block_size), "md5": md5}
        return await self._native_write("POST", path, body, kind="upload_part_finish", operation_id=operation_id,
                                        scene=scene, target=target, allow_message=True)

    async def _panel_write(self, panel_id, method, path, body, *, kind, operation_id=None, response_check=None):
        self._check()
        state = self._client._state
        if state.extension_state is None or state.http is None or state.sender is None or state.management is None:
            raise not_ready()
        state.management.check(panel=True)
        body = deepcopy(body)
        op_id = text_id(self._operation_id(operation_id) or uuid4().hex)
        from .extensions.state import digest
        mutation = ({"op_id": op_id, "kind": kind, "binding": digest([method, path, None, body]),
                     "method": method, "path": path, "panel_id": panel_id,
                     "panel": body["panel"] if kind == "update_panel" else None} if panel_id is not None else None)
        async def write():
            return await self._native_write(method, path, body, kind=kind, operation_id=op_id,
                                            allow_panel=True, response_check=response_check)
        if state.panels is not None:
            return await state.panels.manual_write(self._client, panel_id, write, mutation=mutation)
        async with state.extension_state.panel_lock(self._client.identity.robot):
            self._check()
            return await write()

    async def post_group_message(self, group_openid: str, msg_type: int = 0, content: str | None = None,
                                 embed: dict | None = None, ark: dict | None = None, message_reference: dict | None = None,
                                 media: dict | None = None, msg_id: str | None = None, msg_seq: int | None = None,
                                 event_id: str | None = None, markdown: dict | None = None, keyboard: dict | None = None,
                                 *, card: dict | None = None, operation_id: str | None = None) -> dict:
        """Send an exact group body; caller-supplied sources are resolved by QQ."""
        if type(msg_type) is not int or msg_type not in (0, 2, 7, 8):
            raise V2Error("invalid_message", "Group msg_type must be 0, 2, 7 or 8.")
        if msg_type == 8:
            if any(item is not None for item in (content, embed, ark, media, markdown)):
                raise V2Error("invalid_message", "Image-text cards cannot mix content, Markdown or media.")
            card = official_tuwen_card(card)
        elif card is not None:
            raise V2Error("invalid_message", "card is only valid for msg_type=8.")
        body = fields(msg_type=msg_type, content=content, embed=embed, ark=ark, message_reference=message_reference,
                      media=media, msg_id=msg_id, msg_seq=msg_seq, event_id=event_id, markdown=markdown,
                      keyboard=keyboard, card=card)
        return await self._native_send("group", group_openid,
            f"/v2/groups/{segment(group_openid)}/messages", body, operation_id=operation_id)

    async def post_c2c_message(self, openid: str, msg_type: int = 0, content: str | None = None,
                               embed: dict | None = None, ark: dict | None = None, message_reference: dict | None = None,
                               media: dict | None = None, msg_id: str | None = None, msg_seq: int | None = None,
                               event_id: str | None = None, markdown: dict | None = None, keyboard: dict | None = None,
                               *, is_wakeup: bool | None = None, input_notify: dict | None = None, card: dict | None = None,
                               operation_id: str | None = None) -> dict:
        """Send exact C2C fields including input status and wakeup semantics."""
        if type(msg_type) is not int or msg_type not in (0, 2, 6, 7, 8):
            raise V2Error("invalid_message", "C2C msg_type must be 0, 2, 6, 7 or 8.")
        if msg_type == 8:
            if any(item is not None for item in (content, embed, ark, media, markdown, input_notify)):
                raise V2Error("invalid_message", "Image-text cards cannot mix content, Markdown or media.")
            card = official_tuwen_card(card)
        elif card is not None:
            raise V2Error("invalid_message", "card is only valid for msg_type=8.")
        body = fields(msg_type=msg_type, content=content, embed=embed, ark=ark, message_reference=message_reference,
                      media=media, msg_id=msg_id, msg_seq=msg_seq, event_id=event_id, markdown=markdown,
                      keyboard=keyboard, is_wakeup=is_wakeup, input_notify=input_notify, card=card)
        return await self._native_send("c2c", openid, f"/v2/users/{segment(openid)}/messages", body, operation_id=operation_id)

    async def post_c2c_stream_message(self, openid: str, content_raw: str, index: int,
                                      *, input_mode: str = "append", input_state: int = 1, content_type: str = "text",
                                      msg_id: str | None = None, event_id: str | None = None, msg_seq: int | None = None,
                                      stream_msg_id: str | None = None, is_wakeup: bool | None = None,
                                      operation_id: str | None = None) -> dict:
        """Write exactly one native fragment; partial streams are never restarted."""
        if type(index) is not int or index < 0 or type(input_state) is not int or input_state not in (1, 10):
            raise V2Error("invalid_stream", "Stream index or state is invalid.")
        if input_mode not in ("append", "replace") or content_type not in ("text", "markdown") or not isinstance(content_raw, str):
            raise V2Error("invalid_stream", "Native stream mode, format or content is invalid.")
        if index > 0 and stream_msg_id is None or index == 0 and stream_msg_id is not None:
            raise V2Error("invalid_stream", "Only continuation fragments carry a stream_msg_id.")
        if stream_msg_id is not None:
            text_id(stream_msg_id)
        body = fields(input_mode=input_mode, input_state=input_state, index=index, content_type=content_type,
                      content_raw=content_raw, msg_id=msg_id, event_id=event_id, msg_seq=msg_seq,
                      stream_msg_id=stream_msg_id, is_wakeup=is_wakeup)
        return await self._native_send("c2c", openid,
            f"/v2/users/{segment(openid)}/stream_messages", body, operation_id=operation_id)

    async def post_message(self, channel_id: str, content: str | None = None, embed: dict | None = None,
                           ark: dict | None = None, message_reference: dict | None = None, image: str | None = None,
                           file_image=None, msg_id: str | None = None, event_id: str | None = None,
                           markdown: dict | None = None, keyboard: dict | None = None,
                           *, operation_id: str | None = None) -> dict:
        """Send a channel JSON body or one owned multipart image."""
        if image is not None:
            media_url(image)
        body = fields(content=content, embed=embed, ark=ark, message_reference=message_reference, image=image,
                      msg_id=msg_id, event_id=event_id, markdown=markdown, keyboard=keyboard)
        if image is not None and file_image is not None:
            raise V2Error("invalid_message", "Choose one image source.")
        return await self._native_send("channel", channel_id,
            f"/channels/{segment(channel_id)}/messages", body, operation_id=operation_id, file_image=file_image)

    async def post_keyboard_message(self, channel_id: str, keyboard: dict | None = None,
                                    markdown: dict | None = None, *, operation_id: str | None = None) -> dict:
        """Send an explicit channel keyboard payload."""
        body = fields(keyboard=keyboard, markdown=markdown)
        return await self._native_send("channel", channel_id,
            f"/channels/{segment(channel_id)}/messages", body, operation_id=operation_id)

    async def on_interaction_result(self, interaction_id: str, code: int, *, operation_id: str | None = None):
        """ACK one non-managed native interaction through the shared owner."""
        self._check()
        if self._client._state.extensions is None:
            raise not_ready()
        return await self._client._state.extensions.reply_interaction(interaction_id, code,
            operation_id=self._operation_id(operation_id), guard=self._check)

    async def post_dms(self, guild_id: str, content: str | None = None, embed: dict | None = None,
                       ark: dict | None = None, message_reference: dict | None = None, image: str | None = None,
                       file_image=None, msg_id: str | None = None, event_id: str | None = None,
                       markdown: dict | None = None, keyboard: dict | None = None,
                       *, operation_id: str | None = None) -> dict:
        """Send into a known DM guild ID without inferring a user OpenID."""
        if file_image is not None:
            raise V2Error("unsupported_media", "DM supports documented image URLs, not local multipart images.")
        if image is not None:
            media_url(image)
        body = fields(content=content, embed=embed, ark=ark, message_reference=message_reference, image=image,
                      msg_id=msg_id, event_id=event_id, markdown=markdown, keyboard=keyboard)
        return await self._native_send("dm", guild_id, f"/dms/{segment(guild_id)}/messages", body, operation_id=operation_id)

    async def recall_group_message(self, group_openid: str, message_id: str, *, operation_id: str | None = None):
        """Recall an explicitly scoped group message."""
        return await self._native_write("DELETE", f"/v2/groups/{segment(group_openid)}/messages/{segment(message_id)}",
                                        None, kind="recall_group_message", operation_id=operation_id, scene="group", target=group_openid)

    async def recall_c2c_message(self, openid: str, message_id: str, *, operation_id: str | None = None):
        """Recall an explicitly scoped C2C message."""
        return await self._native_write("DELETE", f"/v2/users/{segment(openid)}/messages/{segment(message_id)}",
                                        None, kind="recall_c2c_message", operation_id=operation_id, scene="c2c", target=openid)

    async def recall_message(self, channel_id: str, message_id: str, hidetip: bool = False,
                             *, operation_id: str | None = None):
        """Recall a channel message with the official hidetip switch."""
        if type(hidetip) is not bool:
            raise V2Error("invalid_params", "hidetip must be a boolean.")
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/messages/{segment(message_id)}",
            None, kind="recall_message", operation_id=operation_id, scene="channel", target=channel_id,
            params={"hidetip": str(hidetip).lower()})

    async def recall_dms(self, guild_id: str, message_id: str, hidetip: bool = False,
                         *, operation_id: str | None = None):
        """Recall a DM message without guessing its original target."""
        if type(hidetip) is not bool:
            raise V2Error("invalid_params", "hidetip must be a boolean.")
        return await self._native_write("DELETE", f"/dms/{segment(guild_id)}/messages/{segment(message_id)}",
            None, kind="recall_dms", operation_id=operation_id, scene="dm", target=guild_id,
            params={"hidetip": str(hidetip).lower()})

    async def patch_guild_message(self, channel_id: str, patch_msg_id: str, msg_id: str | None = None,
                                  event_id: str | None = None, markdown: dict | None = None,
                                  keyboard: dict | None = None, *, operation_id: str | None = None):
        """Patch a channel message using the SDK 1.2.1 compatible endpoint."""
        body = source_fields(fields(msg_id=msg_id, event_id=event_id, markdown=markdown, keyboard=keyboard))
        return await self._native_write("PATCH", f"/channels/{segment(channel_id)}/messages/{segment(patch_msg_id)}",
            body, kind="patch_guild_message", operation_id=operation_id, scene="channel", target=channel_id)

    async def post_group_file(self, group_openid: str, file_type: int, url: str | None = None,
                              srv_send_msg: bool = False, *, file_name: str | None = None,
                              upload_id: str | None = None, file_data: bytes | None = None,
                              operation_id: str | None = None) -> dict:
        """Upload QQ group media by URL, upload_id, or direct base64 bytes."""
        return await self._native_file("group", group_openid, file_type, url, srv_send_msg,
                                       file_name=file_name, upload_id=upload_id, file_data=file_data,
                                       operation_id=operation_id)

    async def post_c2c_file(self, openid: str, file_type: int, url: str | None = None,
                            srv_send_msg: bool = False, *, file_name: str | None = None,
                            upload_id: str | None = None, file_data: bytes | None = None,
                            operation_id: str | None = None) -> dict:
        """Upload QQ C2C media by URL, upload_id, or direct base64 bytes."""
        return await self._native_file("c2c", openid, file_type, url, srv_send_msg,
                                       file_name=file_name, upload_id=upload_id, file_data=file_data,
                                       operation_id=operation_id)

    async def begin_upload(self, scene: str, target: str, file: str, *, kind="image", name="upload",
                           operation_id: str | None = None) -> NativeUploadHandle:
        """Own one local file and return a task with explicit PUT/finish steps."""
        from .media.types import MediaInput
        self._check()
        if scene not in {"group", "c2c"} or self._client._state.sender is None or self._client._state.sender.media is None:
            raise not_ready()
        route = self._client.route_for(scene, target)
        parent_id = text_id(self._operation_id(operation_id) or uuid4().hex)
        media = self._client._state.sender.media
        prepared = await media.prepare(route, MediaInput(kind, file, name))
        try:
            if prepared.blob is None:
                raise V2Error("invalid_media_input", "External URLs use the direct files endpoint; no local download is attempted.")
            work = self.with_options(owner=self._options.owner)
            hashes = prepared.blob.hashes()
            method = work.post_group_upload_prepare if scene == "group" else work.post_c2c_upload_prepare
            response = await method(target, file_type({"image": 1, "video": 2, "record": 3, "file": 4}[prepared.kind]),
                                    str(prepared.blob.size), prepared.input.name, hashes["md5"], hashes["sha1"],
                                    hashes["md5_10m"], operation_id=child_operation_id(parent_id, "prepare"))
            return NativeUploadHandle(work, route, prepared, parent_id, response)
        except BaseException:
            prepared.close()
            raise

    async def post_media_image_prepare(self, file_name: str, file_size: int, content_type: str,
                                       md5: str, sha1: str, *, operation_id: str | None = None) -> dict:
        """Register one platform image upload; the presigned PUT travels outside QQ APIs."""
        filename(file_name)
        if type(file_size) is not int or not 1 <= file_size <= MAX_IMAGE_BYTES:
            raise V2Error("invalid_file_size", "Platform image size must be 1..10485760 bytes.")
        if content_type not in IMAGE_CONTENT_TYPES:
            raise V2Error("invalid_media_type", "Platform images accept png, jpeg, gif or webp content types.")
        hex_digest(md5, "md5", 32)
        hex_digest(sha1, "sha1", 40)
        body = fields(file_name=file_name, file_size=file_size, content_type=content_type, md5=md5, sha1=sha1)
        return await self._native_write("POST", "/v2/media-images/prepare", body, kind="media_image_prepare",
                                        operation_id=operation_id, allow_message=True)

    async def post_media_image_complete(self, upload_id: str, md5: str, *, operation_id: str | None = None) -> dict:
        """Finish one upload and receive the qqbot-media reference; preview_url stays transient."""
        text_id(upload_id)
        hex_digest(md5, "md5", 32)
        body = fields(upload_id=upload_id, md5=md5)
        return await self._native_write("POST", "/v2/media-images/complete", body, kind="media_image_complete",
                                        operation_id=operation_id, allow_message=True)

    async def delete_media_image(self, image_id: str, *, operation_id: str | None = None) -> dict:
        """Delete one image and release its quota slot."""
        text_id(image_id)
        return await self._native_write("DELETE", f"/v2/media-images/{segment(image_id)}/delete", None,
                                        kind="media_image_delete", operation_id=operation_id, allow_message=True)

    async def set_group_restrict_chat_setting(self, group_openid: str, members: list[dict], *, operation_id=None) -> dict | None:
        """Apply at most twenty explicit mute changes, without requiring member GET permission."""
        if not isinstance(members, list) or not 1 <= len(members) <= 20:
            raise V2Error("invalid_members", "Mute at most 20 explicit members.")
        normalized = []
        for row in members:
            if not isinstance(row, dict) or row.get("op") not in ("add", "update", "del"):
                raise V2Error("invalid_members", "Each mute needs add, update or del.")
            member = text_id(row.get("member_openid"))
            if row.get("op") != "del":
                timestamp(row.get("mute_expire_at"))
            elif "mute_expire_at" in row and row["mute_expire_at"] != "":
                timestamp(row["mute_expire_at"])
            normalized.append({**row, "member_openid": member})
        if len({row["member_openid"] for row in normalized}) != len(normalized):
            raise V2Error("invalid_members", "A member may only occur once per batch.")
        return await self._native_write("POST", f"/v2/groups/{segment(group_openid)}/restrict_chat_setting",
                                        {"members": normalized}, kind="group_restrict_chat", operation_id=operation_id,
                                        scene="group", target=group_openid)

    async def batch_remove_group_members(self, group_openid: str, member_openids: list[str],
                                         *, operation_id=None) -> dict:
        """Remove at most twenty members in one QQ call; a blacklist change is a separate request."""
        members = ids(member_openids)
        return await self._native_write("POST", f"/v2/groups/{segment(group_openid)}/batch_remove_members",
            {"member_openids": members},
            kind="batch_remove_members", scene="group", target=group_openid, operation_id=operation_id,
            response_check=removal_result)

    async def set_group_member_blacklist(self, group_openid: str, op: str, member_openids: list[str],
                                         *, operation_id=None) -> dict:
        """Change an explicit group blacklist without kicking members first."""
        if op not in ("add", "del"):
            raise V2Error("invalid_operation", "Blacklist action must be add or del.")
        members = ids(member_openids)
        return await self._native_write("POST", f"/v2/groups/{segment(group_openid)}/member_blacklist",
            {"op": op, "member_openids": members}, kind="group_member_blacklist", scene="group",
            target=group_openid, operation_id=operation_id, response_check=lambda data: partial_blacklist(data, members))

    async def approve_group_join_request(self, group_openid: str, member_openid: str, op: str,
                                         join_request_id: str | None = None, reject_reason: str | None = None,
                                         add_to_member_blacklist: bool | None = None, *, operation_id=None) -> dict | None:
        """Submit the official approval fields without inventing an application flag."""
        if op not in ("approve", "decline") or (op == "approve" and (reject_reason is not None or add_to_member_blacklist is not None)):
            raise V2Error("invalid_approval", "Only decline accepts a rejection reason or blacklist flag.")
        if join_request_id is not None:
            text_id(join_request_id)
        if reject_reason is not None and (not isinstance(reject_reason, str) or len(reject_reason) > 200):
            raise V2Error("invalid_approval", "Rejection reason exceeds its bounded length.")
        if add_to_member_blacklist is not None and type(add_to_member_blacklist) is not bool:
            raise V2Error("invalid_approval", "Blacklist flag must be boolean.")
        body = {"op": op, **({"join_request_id": join_request_id} if join_request_id is not None else {}),
                **({"reject_reason": reject_reason} if reject_reason is not None else {}),
                **({"add_to_member_blacklist": add_to_member_blacklist} if add_to_member_blacklist is not None else {})}
        return await self._native_write("POST", f"/v2/groups/{segment(group_openid)}/approval_join_request/{segment(member_openid)}",
            body, kind="approve_group_join_request", scene="group", target=group_openid, operation_id=operation_id)

    async def create_channel(self, guild_id: str, name: str, type: int, sub_type: int,
                             *, operation_id=None, **fields) -> dict:
        """Create one channel with every documented optional field, including zero."""
        if (not isinstance(name, str) or not name or type is None or not isinstance(type, int) or isinstance(type, bool) or type < 0
                or not isinstance(sub_type, int) or isinstance(sub_type, bool) or sub_type < 0):
            raise V2Error("invalid_channel", "Channel name, type and subtype are required.")
        if fields.keys() - {"position", "parent_id", "private_type", "private_user_ids", "speak_permission", "application_id"}:
            raise V2Error("invalid_channel", "Unknown channel creation field.")
        return await self._native_write("POST", f"/guilds/{segment(guild_id)}/channels",
            {"name": name, "type": type, "sub_type": sub_type, **fields}, kind="create_channel", operation_id=operation_id,
            scene="channel", target=guild_id)

    async def update_channel(self, channel_id: str, *, operation_id=None, **fields) -> dict:
        """Update only the official channel fields without truthy filtering."""
        body = patch_fields(fields, {"name", "position", "parent_id", "private_type", "speak_permission"})
        return await self._native_write("PATCH", f"/channels/{segment(channel_id)}", body,
            kind="update_channel", operation_id=operation_id, scene="channel", target=channel_id)

    async def delete_channel(self, channel_id: str, *, operation_id=None) -> dict | None:
        """Delete one explicit channel via the write ledger."""
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}", None,
            kind="delete_channel", operation_id=operation_id, scene="channel", target=channel_id)

    async def get_delete_member(self, guild_id: str, user_id: str, add_blacklist: bool = False,
                                delete_history_msg_days: int = 0, *, operation_id=None) -> dict | None:
        """Remove a guild member; the SDK's historical get name is a real DELETE."""
        if type(add_blacklist) is not bool or type(delete_history_msg_days) is not int or delete_history_msg_days not in (0, -1, 3, 7, 15, 30):
            raise V2Error("invalid_member_removal", "Supply a boolean and a documented history day range.")
        return await self._native_write("DELETE", f"/guilds/{segment(guild_id)}/members/{segment(user_id)}",
            {"add_blacklist": add_blacklist, "delete_history_msg_days": delete_history_msg_days},
            kind="delete_guild_member", operation_id=operation_id, scene="guild", target=guild_id)

    async def delete_guild_member(self, guild_id: str, user_id: str, add_blacklist=False,
                                  delete_history_msg_days=0, *, operation_id=None):
        """Alias the historic SDK removal name without a second implementation."""
        return await self.get_delete_member(guild_id, user_id, add_blacklist, delete_history_msg_days,
                                            operation_id=operation_id)

    async def mute_all(self, guild_id: str, mute_end_timestamp: str | None = None,
                       mute_seconds: str | None = None, *, operation_id=None) -> dict | None:
        """Mute a guild with explicit absolute or relative seconds."""
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/mute",
            mute_fields(mute_end_timestamp, mute_seconds), kind="mute_all", operation_id=operation_id,
            scene="guild", target=guild_id)

    async def cancel_mute_all(self, guild_id: str, *, operation_id=None) -> dict | None:
        """Cancel guild-wide mute without touching another guild."""
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/mute",
            {"mute_end_timestamp": "0", "mute_seconds": "0"}, kind="cancel_mute_all",
            operation_id=operation_id, scene="guild", target=guild_id)

    async def mute_member(self, guild_id: str, user_id: str, mute_end_timestamp: str | None = None,
                          mute_seconds: str | None = None, *, operation_id=None) -> dict | None:
        """Mute one guild member with a documented time value."""
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/members/{segment(user_id)}/mute",
            mute_fields(mute_end_timestamp, mute_seconds), kind="mute_guild_member",
            operation_id=operation_id, scene="guild", target=guild_id)

    async def mute_multi_member(self, guild_id: str, user_ids: list[str], mute_end_timestamp: str | None = None,
                                mute_seconds: str | None = None, *, operation_id=None) -> dict | None:
        """Mute an explicit bounded guild member list in one request."""
        body = {**mute_fields(mute_end_timestamp, mute_seconds), "user_ids": ids(user_ids, 5000)}
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/mute", body,
            kind="mute_multi_member", operation_id=operation_id, scene="guild", target=guild_id,
            response_check=lambda data: mute_batch_response(data, body["user_ids"]))

    async def cancel_mute_multi_member(self, guild_id: str, user_ids: list[str], *, operation_id=None) -> dict | None:
        """Unmute explicit guild members without silently splitting the batch."""
        body = {"user_ids": ids(user_ids, 5000), "mute_end_timestamp": "0", "mute_seconds": "0"}
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/mute", body,
            kind="cancel_mute_multi_member", operation_id=operation_id, scene="guild", target=guild_id,
            response_check=lambda data: mute_batch_response(data, body["user_ids"]))

    async def create_guild_role(self, guild_id: str, *, operation_id=None, **fields) -> dict:
        """Create one guild role using official role fields."""
        return await self._native_write("POST", f"/guilds/{segment(guild_id)}/roles", role_fields(fields),
            kind="create_guild_role", operation_id=operation_id, scene="guild", target=guild_id)

    async def update_guild_role(self, guild_id: str, role_id: str, *, operation_id=None, **fields) -> dict:
        """Modify one guild role with a complete explicit patch."""
        return await self._native_write("PATCH", f"/guilds/{segment(guild_id)}/roles/{segment(role_id)}", role_fields(fields),
            kind="update_guild_role", operation_id=operation_id, scene="guild", target=guild_id)

    async def delete_guild_role(self, guild_id: str, role_id: str, *, operation_id=None) -> dict | None:
        """Delete one explicit guild role."""
        return await self._native_write("DELETE", f"/guilds/{segment(guild_id)}/roles/{segment(role_id)}", None,
            kind="delete_guild_role", operation_id=operation_id, scene="guild", target=guild_id)

    async def create_guild_role_member(self, guild_id: str, role_id: str, user_id: str,
                                       channel_id: str | None = None, *, operation_id=None) -> dict | None:
        """Bind a guild role, including an optional channel context."""
        body = {"channel": {"id": text_id(channel_id)} if channel_id is not None else None}
        return await self._native_write("PUT", f"/guilds/{segment(guild_id)}/members/{segment(user_id)}/roles/{segment(role_id)}",
            body, kind="create_guild_role_member", operation_id=operation_id, scene="guild", target=guild_id)

    async def delete_guild_role_member(self, guild_id: str, role_id: str, user_id: str,
                                       channel_id: str | None = None, *, operation_id=None) -> dict | None:
        """Unbind a guild role without inferring a channel."""
        body = {"channel": {"id": text_id(channel_id)} if channel_id is not None else None}
        return await self._native_write("DELETE", f"/guilds/{segment(guild_id)}/members/{segment(user_id)}/roles/{segment(role_id)}",
            body, kind="delete_guild_role_member", operation_id=operation_id, scene="guild", target=guild_id)

    async def update_channel_user_permissions(self, channel_id: str, user_id: str, add=None, remove=None,
                                              *, operation_id=None) -> dict | None:
        """Update an explicit user's channel permission bitmap."""
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/members/{segment(user_id)}/permissions",
            permission_fields(add, remove), kind="update_channel_user_permissions", operation_id=operation_id,
            scene="channel", target=channel_id)

    async def update_channel_role_permissions(self, channel_id: str, role_id: str, add=None, remove=None,
                                              *, operation_id=None) -> dict | None:
        """Update an explicit role's channel permission bitmap."""
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/roles/{segment(role_id)}/permissions",
            permission_fields(add, remove), kind="update_channel_role_permissions", operation_id=operation_id,
            scene="channel", target=channel_id)

    async def post_permission_demand(self, guild_id: str, channel_id: str, api_identify: dict, desc: str,
                                     *, operation_id=None) -> dict:
        """Request the exact guild API authorization description and channel."""
        if not isinstance(api_identify, dict) or not api_identify or not isinstance(desc, str) or not desc:
            raise V2Error("invalid_permission", "API identity and nonempty purpose are required.")
        return await self._native_write("POST", f"/guilds/{segment(guild_id)}/api_permission/demand",
            {"channel_id": text_id(channel_id), "api_identify": api_identify, "desc": desc},
            kind="post_permission_demand", operation_id=operation_id, scene="guild", target=guild_id)

    async def create_announce(self, guild_id: str, channel_id: str, message_id: str, *, operation_id=None) -> dict:
        """Set a message announcement in the specified guild."""
        return await self._native_write("POST", f"/guilds/{segment(guild_id)}/announces",
            {"channel_id": text_id(channel_id), "message_id": text_id(message_id)}, kind="create_announce",
            operation_id=operation_id, scene="guild", target=guild_id)

    async def create_recommend_announce(self, guild_id: str, announces_type: int,
                                        recommend_channels: list[dict], *, operation_id=None) -> dict:
        """Replace only the explicitly supplied recommended channel list."""
        if type(announces_type) is not int or announces_type not in (0, 1) or not isinstance(recommend_channels, list) or len(recommend_channels) > 3:
            raise V2Error("invalid_announce", "Use a documented announcement type and at most three channels.")
        return await self._native_write("POST", f"/guilds/{segment(guild_id)}/announces",
            {"announces_type": announces_type, "recommend_channels": recommend_channels},
            kind="create_recommend_announce", operation_id=operation_id, scene="guild", target=guild_id)

    async def delete_announce(self, guild_id: str, message_id: str = "all", *, operation_id=None) -> dict | None:
        """Delete an exact announcement ID or the official all marker."""
        return await self._native_write("DELETE", f"/guilds/{segment(guild_id)}/announces/{segment(message_id)}", None,
            kind="delete_announce", operation_id=operation_id, scene="guild", target=guild_id)

    async def put_pin(self, channel_id: str, message_id: str, *, operation_id=None) -> dict | None:
        """Pin a channel message."""
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/pins/{segment(message_id)}", None,
            kind="put_pin", operation_id=operation_id, scene="channel", target=channel_id)

    async def delete_pin(self, channel_id: str, message_id: str, *, operation_id=None) -> dict | None:
        """Unpin a channel message."""
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/pins/{segment(message_id)}", None,
            kind="delete_pin", operation_id=operation_id, scene="channel", target=channel_id)

    async def put_reaction(self, channel_id: str, message_id: str, emoji_type: int,
                           emoji_id: str, *, operation_id=None) -> dict | None:
        """Add an official channel reaction."""
        if type(emoji_type) is not int or emoji_type not in (1, 2):
            raise V2Error("invalid_emoji", "Emoji type must be 1 or 2.")
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/messages/{segment(message_id)}/reactions/{emoji_type}/{segment(emoji_id)}",
            None, kind="put_reaction", operation_id=operation_id, scene="channel", target=channel_id)

    async def delete_reaction(self, channel_id: str, message_id: str, emoji_type: int,
                              emoji_id: str, *, operation_id=None) -> dict | None:
        """Remove an official channel reaction."""
        if type(emoji_type) is not int or emoji_type not in (1, 2):
            raise V2Error("invalid_emoji", "Emoji type must be 1 or 2.")
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/messages/{segment(message_id)}/reactions/{emoji_type}/{segment(emoji_id)}",
            None, kind="delete_reaction", operation_id=operation_id, scene="channel", target=channel_id)

    async def create_schedule(self, channel_id: str, name: str, start_timestamp: str, end_timestamp: str,
                              jump_channel_id: str, remind_type: int, *, operation_id=None) -> dict:
        """Create a schedule with current official remind_type field."""
        return await self._native_write("POST", f"/channels/{segment(channel_id)}/schedules",
            {"schedule": self._schedule(name, start_timestamp, end_timestamp, jump_channel_id, remind_type)},
            kind="create_schedule", operation_id=operation_id, scene="channel", target=channel_id)

    async def update_schedule(self, channel_id: str, schedule_id: str, name: str, start_timestamp: str,
                              end_timestamp: str, jump_channel_id: str, remind_type: int,
                              *, operation_id=None) -> dict:
        """Update a schedule without using the old SDK reminder_id alias."""
        return await self._native_write("PATCH", f"/channels/{segment(channel_id)}/schedules/{segment(schedule_id)}",
            {"schedule": self._schedule(name, start_timestamp, end_timestamp, jump_channel_id, remind_type)},
            kind="update_schedule", operation_id=operation_id, scene="channel", target=channel_id)

    async def delete_schedule(self, channel_id: str, schedule_id: str, *, operation_id=None) -> dict | None:
        """Delete one schedule in its channel."""
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/schedules/{segment(schedule_id)}",
            None, kind="delete_schedule", operation_id=operation_id, scene="channel", target=channel_id)

    async def update_audio(self, channel_id: str, audio_control: dict, *, operation_id=None) -> dict:
        """Send one caller-supplied audio control payload."""
        if not isinstance(audio_control, dict) or audio_control.keys() - {"audio_url", "text", "status"} or not audio_control:
            raise V2Error("invalid_audio", "Use official audio_url, text and status fields.")
        return await self._native_write("POST", f"/channels/{segment(channel_id)}/audio", audio_control,
            kind="update_audio", operation_id=operation_id, scene="channel", target=channel_id)

    async def on_microphone(self, channel_id: str, *, operation_id=None) -> dict:
        """Put the bot on its audio channel microphone."""
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/mic", {},
            kind="on_microphone", operation_id=operation_id, scene="channel", target=channel_id)

    async def off_microphone(self, channel_id: str, *, operation_id=None) -> dict:
        """Remove the bot from its audio channel microphone."""
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/mic", {},
            kind="off_microphone", operation_id=operation_id, scene="channel", target=channel_id)

    async def post_thread(self, channel_id: str, title: str, content: str, format: int,
                          *, operation_id=None) -> dict:
        """Publish one thread preserving the official format value and task response."""
        if not isinstance(title, str) or not title or not isinstance(content, str) or type(format) is not int or format not in (1, 2, 3, 4):
            raise V2Error("invalid_thread", "Thread title, content and format 1..4 are required.")
        return await self._native_write("PUT", f"/channels/{segment(channel_id)}/threads",
            {"title": title, "content": content, "format": format}, kind="post_thread", operation_id=operation_id,
            scene="channel", target=channel_id)

    async def delete_thread(self, channel_id: str, thread_id: str, *, operation_id=None) -> dict | None:
        """Delete a thread explicitly in its channel."""
        return await self._native_write("DELETE", f"/channels/{segment(channel_id)}/threads/{segment(thread_id)}",
            None, kind="delete_thread", operation_id=operation_id, scene="channel", target=channel_id)

    async def put_menu(self, menu: dict, *, operation_id=None) -> dict:
        """Replace the full official menu under the robot's panel coordinator."""
        if not isinstance(menu, dict) or not isinstance(menu.get("items", []), list) or len(menu.get("items", [])) > 10:
            raise V2Error("invalid_menu", "Menu requires at most ten items.")
        for item in menu.get("items", []):
            if not isinstance(item, dict) or not isinstance(item.get("sub_menu_items", []), list) or len(item.get("sub_menu_items", [])) > 5:
                raise V2Error("invalid_menu", "A menu item has at most five subitems.")
        return await self._panel_write(None, "PUT", "/v2/menu", {"menu": menu},
            kind="put_menu", operation_id=operation_id, response_check=lambda data: returned_field(data, "version", int))

    async def create_panel(self, scope: str, panel: dict, *, target_type="all", user_openids=None,
                           group_openids=None, operation_id=None) -> dict:
        """Create an independent panel without taking ownership of existing panels."""
        if scope not in ("group", "c2c", "channel", "dm") or target_type not in ("all", "specific"):
            raise V2Error("invalid_panel", "Use a documented scope and target type.")
        body = {"scope": scope, "target_type": target_type, "panel": panel_body(panel)}
        if target_type == "specific":
            key = "group_openids" if scope == "group" else "user_openids" if scope == "c2c" else None
            if key is None or (user_openids is None) == (group_openids is None):
                raise V2Error("invalid_panel", "Only group or C2C may select matching targets.")
            body[key] = ids(group_openids if key == "group_openids" else user_openids)
        elif user_openids is not None or group_openids is not None:
            raise V2Error("invalid_panel", "An all-target panel cannot select identities.")
        return await self._panel_write(None, "POST", "/v2/panels", body, kind="create_panel",
            operation_id=operation_id, response_check=lambda data: returned_field(data, "panel_id"))

    async def update_panel(self, panel_id: str, panel: dict, *, operation_id=None) -> dict:
        """Pause managed synchronization before explicitly replacing a panel."""
        return await self._panel_write(text_id(panel_id), "PUT", f"/v2/panels/{segment(panel_id)}",
            {"panel": panel_body(panel)}, kind="update_panel", operation_id=operation_id,
            response_check=lambda data: returned_field(data, "version", int))

    async def delete_panel(self, panel_id: str, *, operation_id=None) -> dict | None:
        """Delete an explicit panel without searching or deleting other owners' objects."""
        return await self._panel_write(text_id(panel_id), "DELETE", f"/v2/panels/{segment(panel_id)}",
                                       None, kind="delete_panel", operation_id=operation_id)

    async def set_panel_target(self, panel_id: str, op: str, *, user_openids=None,
                               group_openids=None, operation_id=None) -> dict | None:
        """Change explicitly named panel associations in one bounded request."""
        if op not in ("add", "del") or (user_openids is None) == (group_openids is None):
            raise V2Error("invalid_panel", "Choose add or del and exactly one target kind.")
        body = {"op": op, "user_openids": ids(user_openids)} if user_openids is not None else {"op": op, "group_openids": ids(group_openids)}
        return await self._panel_write(text_id(panel_id), "PUT", f"/v2/panels/{segment(panel_id)}/target",
                                       body, kind="set_panel_target", operation_id=operation_id)
