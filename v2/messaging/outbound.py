"""One preflight/send/quota path; unknown writes are never replayed or refunded."""
import asyncio
import copy
import hashlib
import html
import json
import re
import sqlite3
from html.parser import HTMLParser
from typing import Any, NoReturn
from urllib.parse import quote, unquote_plus
from uuid import uuid4

from astrbot.core.message.components import (
    ActionRow,
    At,
    Button,
    File,
    Image,
    Json,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk import RequestSpec, V2Error, unsupported
from qq_v2_sdk.protocol import openapi_base

from ..media.types import FilePart, MediaInput, native_media_input
from ..models import text_id
from .reply import (
    ACTIVE_FALLBACK_CODES,
    ReplyDelivery,
    ReplyModeChanged,
    definite_source_rejection,
)
from .session_sources import ACTIVE_DENIED_CODE, SessionSendPolicy

AMBIGUOUS_CODES = {304023, 304024, 40054005, 50055001, 50055002, 50055006}
EXPIRED_CODES = {304026, 304027, 304028, 304103, 50045, 50046, 50047, 40034005, 40034024, 40034025, 40034026, 40034027, 40034128}
MARKDOWN_DENIED = {304036, 40034127}


def invalid(message="Unsupported or malformed message; nothing was sent.") -> NoReturn:
    raise V2Error("invalid_message", message)


def cq_decode(text, *, parameter=False):
    replacements = {"&#91;": "[", "&#93;": "]", "&amp;": "&"}
    if parameter:
        replacements["&#44;"] = ","
    return re.sub("|".join(re.escape(k) for k in replacements), lambda m: replacements[m.group()], text)


def parse_message(message, *, onebot=False, auto_escape=False, markdown=None, default=False):
    if type(auto_escape) is not bool or markdown is not None and type(markdown) is not bool or type(default) is not bool:
        invalid("auto_escape and markdown must be booleans.")
    if isinstance(message, MessageChain):
        if message.use_markdown_ is not None and type(message.use_markdown_) is not bool:
            invalid("The Markdown flag must be a boolean.")
        # None keeps the format unresolved until the component kinds are known.
        use_md = message.use_markdown_ if markdown is None else markdown
        segments = message.chain
    else:
        use_md = markdown is True
        segments = message
    if isinstance(segments, str):
        if len(segments.encode()) > 32 * 1024:
            invalid("Message input exceeds 32 KiB.")
        if not onebot or auto_escape:
            segments = [Plain(segments)]
        else:
            parsed, offset = [], 0
            for match in re.finditer(r"\[CQ:([^\[\]]*)\]", segments):
                text = segments[offset:match.start()]
                if "[CQ:" in text:
                    invalid()
                if text:
                    parsed.append(Plain(cq_decode(text)))
                fields = match[1].split(",")
                data = {}
                for field in fields[1:]:
                    key, separator, value = field.partition("=")
                    if not separator or key in data or not key or key.strip() != key:
                        invalid()
                    data[key] = cq_decode(value, parameter=True)
                parsed.append({"type": fields[0], "data": data})
                offset = match.end()
            tail = segments[offset:]
            if "[CQ:" in tail:
                invalid()
            if tail:
                parsed.append(Plain(cq_decode(tail)))
            segments = parsed
    if isinstance(segments, dict):
        segments = [segments]
    if not isinstance(segments, list) or not 1 <= len(segments) <= 64:
        invalid()
    atoms, markdown_segments, rows = [], 0, []
    for segment in segments:
        if type(segment) is Json:
            kind, value = "card", segment.data
        elif isinstance(segment, Plain):
            kind, value = "text", segment.text
        elif isinstance(segment, At):
            kind, value = "at", segment.qq
        elif isinstance(segment, Reply):
            kind, value = "reply", segment.id
        elif isinstance(segment, MediaInput):
            kind, value = "media", segment.validate()
        elif isinstance(segment, (Image, Record, Video, File)):
            kind, value = "media", native_media_input(segment)
        elif isinstance(segment, ActionRow):
            rows.append(segment)
            continue
        elif isinstance(segment, Button):
            invalid("A portable Button must be placed inside an ActionRow.")
        elif isinstance(segment, dict) and segment.keys() <= {"type", "data"}:
            kind = segment.get("type")
            data = segment.get("data")
            if kind in {"image", "record", "video", "_qq_file"}:
                if not isinstance(data, dict) or "file" not in data or data.keys() - {"file", "name", "allow_file_fallback"}:
                    invalid("Unsupported media segment fields.")
                atoms.append(("media", MediaInput("file" if kind == "_qq_file" else kind, data["file"], data.get("name", "upload"),
                    allow_file_fallback=data.get("allow_file_fallback", True)).validate()))
                continue
            name = {"text": "text", "at": "qq", "reply": "id", "markdown": "content"}.get(kind)
            if name is None:
                raise unsupported("This message segment has no basic QQ mapping.")
            if not isinstance(data, dict) or data.keys() != {name}:
                invalid()
            value = data[name]
        else:
            raise unsupported("This message component is not supported by basic sending.")
        if kind in {"media", "card"}:
            atoms.append((kind, value))
            continue
        if not isinstance(value, str):
            invalid("QQ identifiers and text must be strings, not fabricated numeric IDs.")
        if kind in {"reply", "at"}:
            text_id(value)
        if kind == "markdown":
            markdown_segments += 1
            if markdown is False:
                invalid("Markdown cannot be silently converted to text.")
            use_md = True
        atoms.append((kind, value))
    if markdown_segments and (markdown_segments != 1 or any(k == "text" for k, _ in atoms)):
        invalid("Mixed text and Markdown segments cannot be sent as one equivalent message.")
    if use_md is None:
        # An unspecified format follows the instance default; media and cards keep their native type.
        use_md = default and not any(kind in {"media", "card"} for kind, _ in atoms)
    if any(kind == "card" for kind, _ in atoms) and (rows or len(atoms) != 1 or onebot or markdown is not None or use_md):
        raise unsupported("A QQ card must be the sole native Json component with no stream/OneBot/text overrides.")
    return atoms, use_md, rows


class MarkupCheck(HTMLParser):
    def __init__(self, route, store):
        super().__init__(convert_charrefs=True)
        self.route, self.store = route, store
        self.tags = 0
        self.self_closing = False

    def handle_starttag(self, tag, attrs):
        if not tag.startswith("qqbot-"):
            return
        if not self.self_closing:
            invalid("QQ directives must be self-closing.")
        self.tags += 1
        values = dict(attrs)
        if len(values) != len(attrs) or any(v is None for v in values.values()):
            invalid("Malformed QQ Markdown attributes.")
        if tag in {"qqbot-cmd-input", "qqbot-cmd-enter"}:
            allowed = {"text", "show", "reference"} if tag.endswith("input") else {"text"}
            if not values.get("text") or values.keys() - allowed:
                invalid()
            if tag.endswith("enter") and self.route.scene in {"group", "channel"}:
                raise unsupported("cmd-enter is forbidden in groups and text channels.")
            for key in {"text", "show"} & values.keys():
                encoded: Any = values[key]
                if (len(encoded) > 100 or len(unquote_plus(encoded)) > 100
                        or re.search(r"%(?![0-9a-fA-F]{2})", encoded)
                        or any(c in encoded for c in '<>"\r\n')):
                    invalid("QQ command text/show exceeds the safe encoded limit.")
            if values.get("reference", "false") not in {"true", "false"}:
                invalid()
        elif tag == "qqbot-at-user" and values.keys() == {"id"}:
            check_at(self.route, values["id"], self.store)
        elif tag == "qqbot-at-everyone" and not values and self.route.scene == "channel":
            pass
        else:
            raise unsupported("Unknown QQ Markdown directive or unsupported scene.")

    def handle_endtag(self, tag):
        if tag.startswith("qqbot-"):
            invalid("QQ directives must be self-closing.")

    def handle_startendtag(self, tag, attrs):
        self.self_closing = True
        try:
            self.handle_starttag(tag, attrs)
        finally:
            self.self_closing = False


def check_at(route, user, store):
    if route.scene not in {"group", "channel"} or user == "all" and route.scene != "channel":
        raise unsupported("This scene cannot express the requested mention.")
    if user != "all":
        kind = "member_openid" if route.scene == "group" else "channel_user_id"
        store.lookup(route.robot, kind, f"{route.scene}:{route.target}", text_id(user))


def build_body(route, atoms, markdown, store):
    parts, reference = [], None
    for kind, value in atoms:
        if kind == "reply":
            if reference is not None:
                invalid("Only one reply reference can be expressed.")
            reference = store.reference(route, value)
        elif kind == "at":
            check_at(route, value, store)
            parts.append("<qqbot-at-everyone />" if value == "all" else f'<qqbot-at-user id="{html.escape(value, quote=True)}" />')
        else:
            parts.append(value if markdown else html.escape(value, quote=False))
    content = "".join(parts)
    if not content.strip() or len(content) > 4096 or len(content.encode()) > 16384:
        invalid("Basic sending requires 1..4096 characters and at most 16 KiB; messages are not split.")
    if markdown:
        parser = MarkupCheck(route, store)
        parser.feed(content)
        parser.close()
        if len(re.findall(r"<\s*qqbot-", content, re.I)) != parser.tags:
            invalid("Malformed QQ Markdown directive.")
    body: dict[str, Any] = {"markdown": {"content": content}} if markdown else {"content": content}
    if route.scene in {"group", "c2c"}:
        body["msg_type"] = 2 if markdown else 0
    if reference:
        body["message_reference"] = {"message_id": reference}
    return body


def _owned_file_part(prepared, check):
    def guard_blob():
        blob = prepared.blob
        if prepared.closed or blob.closed or blob.pool.blobs.get(blob.handle) is not blob:
            raise V2Error("invalid_media_handle", "Multipart requires an open owned media resource.")
        check()
    return FilePart(prepared.blob, prepared.input.name, "application/octet-stream", guard_blob)


class SendingCore:
    media: Any
    callbacks: Any

    def __init__(self, identity, http, store, *, guard=lambda: None, is_online=lambda: False, ws_online=lambda: False, media=None,
                 markdown_default=False, reply_markdown=None, materials=None, materials_enabled=False):
        self.identity, self.http, self.store, self.guard = identity, http, store, guard
        self.is_online, self.ws_online = is_online, ws_online
        self.media = media
        self.materials = materials
        self.materials_enabled = materials_enabled
        self.markdown_default = markdown_default
        self.reply_markdown = markdown_default if reply_markdown is None else reply_markdown
        self.callbacks = None
        self.tasks = set()
        self.converting = 0
        self.closed = False
        self.storage_failed = False

    def check(self, route, source):
        if self.closed:
            raise V2Error("service_stopped", "Message sending is stopped.", status=503)
        if self.storage_failed:
            raise V2Error("send_storage_unavailable", "Restore message storage and reload before attempting more writes.", status=503)
        self.guard()
        openapi_base(self.identity.robot.environment)
        if route.robot != self.identity.robot:
            raise V2Error("identity_mismatch", "Cannot send into another robot's namespace.", status=409)
        if source and source.generation != self.identity.generation:
            raise V2Error("stale_generation", "The originating event generation has ended.", status=409)

    def connected(self, route):
        if route.scene in {"channel", "dm"}:
            if not self.ws_online():
                raise V2Error("channel_ws_required", "The current channel contract requires an online WebSocket.", status=503)
        elif not self.is_online():
            raise V2Error("transport_not_ready", "No authenticated transport is ready to send.", status=503)

    async def send(self, route, message, *, source=None, onebot=False, auto_escape=False, markdown=None, operation_id=None, keyboard=None, guard=lambda: None, session=None):
        if session is not None and not isinstance(session, SessionSendPolicy):
            raise V2Error("invalid_params", "Unsupported session send policy.")
        guard()
        self.check(route, source)
        if len(self.tasks) + self.converting >= 32:
            raise V2Error("send_capacity", "Too many pending sends.", status=429)
        # Direct replies follow reply_markdown; the proactive session tool keeps use_markdown.
        format_default = self.markdown_default if session is not None else self.reply_markdown
        atoms, use_md, rows = parse_message(message, onebot=onebot, auto_escape=auto_escape, markdown=markdown,
                                            default=format_default and not onebot)
        op_id = uuid4().hex if operation_id is None else text_id(operation_id)
        cards = [value for kind, value in atoms if kind == "card"]
        callback_actions, callback_tokens = [], []
        if cards:
            if keyboard is not None:
                invalid("A card already contains its keyboard.")
            from .cards import card_body
            body, card_media, callback_actions = card_body(route, cards[0], self.store, self.callbacks)
            callback_tokens = [token for token, _, _ in callback_actions]
            media = [card_media] if card_media else []
            if media and self.media is None:
                raise unsupported("This client has no owned media service.")
        else:
            if keyboard is not None:
                from ..extensions.keyboard import OwnedKeyboard
                if not isinstance(keyboard, OwnedKeyboard) or not use_md or route.scene not in {"group", "c2c"}:
                    raise unsupported("Only owned group/C2C Markdown keyboards are supported.")
                keyboard.validate(route)
            portable = None
            if rows:
                if keyboard is not None:
                    invalid("A message can carry only one keyboard.")
                # Portable rows keep the owned-keyboard boundary: group/C2C Markdown only.
                if not use_md or route.scene not in {"group", "c2c"}:
                    raise unsupported("Portable action rows require Markdown sending in groups and C2C.")
                from .cards import portable_keyboard
                portable = portable_keyboard(rows)
                # Official parity: content that accumulates to nothing takes the first row's text, else the labels; labels are not Markdown.
                if not "".join(value for kind, value in atoms if kind in {"text", "at", "markdown"}):
                    fallback = next((row.fallback_text for row in rows if row.fallback_text), "") or " / ".join(
                        button.label for row in rows for button in row.buttons)
                    atoms = [*atoms, ("text", html.escape(fallback, quote=False))]
            media = [value for kind, value in atoms if kind == "media"]
            if (media and use_md and self.materials_enabled and self.materials is not None
                    and len(media) == 1 and media[0].kind == "image" and route.scene in {"group", "c2c"}):
                # Markdown renders only material references, so the image becomes one at its own pixel size.
                self.converting += 1
                try:
                    snippet = await self.materials.snippet(media[0])
                finally:
                    self.converting -= 1
                # Keep the caller's component order: the snippet takes the image's own place.
                atoms = [(("text", snippet) if kind == "media" else (kind, value)) for kind, value in atoms]
                media = []
            if media:
                if self.media is None:
                    raise unsupported("This client has no owned media service.")
                if len(media) != 1 or use_md:
                    raise unsupported("One media item is supported; mixed Markdown/media or multiple items cannot be sent equivalently.")
                ordinary = [(kind, value) for kind, value in atoms if kind != "media"]
                if route.scene in {"channel", "dm"} and atoms[-1][0] != "media":
                    raise unsupported("Channel/DM media must follow its text/reference components.")
                if any(kind != "reply" for kind, _ in ordinary):
                    body: dict[str, Any] = build_body(route, ordinary, False, self.store)
                else:
                    if len(ordinary) > 1:
                        invalid("Only one reply reference can be expressed.")
                    body = {"message_reference": {"message_id": self.store.reference(route, ordinary[0][1])}} if ordinary else {}
            else:
                body: dict[str, Any] = build_body(route, atoms, use_md, self.store)
                if portable is not None:
                    body["keyboard"] = portable
            if keyboard is not None:
                body["keyboard"] = keyboard.validate(route)
        task = asyncio.current_task()
        self.tasks.add(task)
        attempted, wire_started, prepared, upload = False, None, None, None
        published_here = False
        def check_source():
            guard()
            self.check(route, source)
            if prepared:
                self.media.check(route)
                if prepared.binding != self.media.binding(route):
                    raise V2Error("media_policy_changed", "Media authorization changed before message delivery.", status=409)
            self.connected(route)
            self.store.reply_mode(route, source)
        try:
            if media:
                check_source()
                prepared = await self.media.prepare(route, media[0])
            binding = {"body": body, "media": prepared.descriptor()} if prepared else body
            fingerprint = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
            if callback_actions and operation_id is not None:
                retained = self.store.reserve(route, source, fingerprint, op_id, allow_active=True, existing_only=True)
                if retained is not None:
                    return retained["result"]
            try:
                for token, permission, _ in callback_actions:
                    self.callbacks.validate(route, token, permission, operation_id=op_id)
            except V2Error:
                callback_tokens = []  # Validation never published a ticket; do not revoke another valid issuance.
                raise
            operation = self.store.reserve(route, source, fingerprint, op_id, allow_active=True,
                                           fallback=session if session is not None and session.source is not None else None)
            if operation["state"] == "sent":
                return operation["result"]
            robot = route.robot
            delivery = ReplyDelivery(self.store, route, source, operation)
            if session is not None:
                delivery.fallback = session.source
            response_received = False
            try:
                self.connected(route)
                if prepared:
                    if route.scene in {"group", "c2c"}:
                        upload = await self.media.upload(route, prepared, operation_id=op_id, check=check_source)
                        body.update({"msg_type": 7, "media": {"file_info": upload["file_info"]}})
                    elif prepared.blob is None:
                        body["image"] = prepared.input.value
                path = {"group": "/v2/groups/", "c2c": "/v2/users/", "channel": "/channels/", "dm": "/dms/"}[route.scene]
                path += quote(route.target, safe="") + "/messages"
                for _ in range(2):
                    attempted, response_received = False, False
                    wire_body = delivery.apply(dict(body))
                    if prepared and route.scene == "channel" and prepared.blob is not None:
                        form: dict[str, Any] = {key: json.dumps(value) if isinstance(value, dict) else str(value) for key, value in wire_body.items()}
                        form["file_image"] = _owned_file_part(prepared, check_source)
                        spec = RequestSpec(robot.environment, "POST", path, multipart=form)
                    else:
                        spec = RequestSpec(robot.environment, "POST", path, json_body=wire_body)
                    def before_send():
                        nonlocal attempted, wire_started, published_here
                        # HTTPTransport re-enters write preflight only after an explicit 40011027 authentication rejection.
                        retried_auth, attempted = attempted, False
                        check_source()
                        if upload and upload["expires_at"] is not None and upload["expires_at"] <= self.store.now():
                            raise V2Error("upload_ticket_expired", "The upload receipt expired before the message request.", status=409)
                        if keyboard is not None:
                            keyboard.validate(route)
                        if callback_tokens:
                            for token in callback_tokens:
                                self.callbacks.validate(route, token, allow_published=True, operation_id=op_id)
                        if callback_tokens and self.callbacks.publish(callback_actions, op_id):
                            published_here = True
                        delivery.before_send(retried_auth=retried_auth)
                        attempted = True
                        wire_started = self.store.now()
                    try:
                        response = await self.http.request(spec, before_send=before_send)
                        response_received = True
                        data = response.data
                        if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not data["id"] or len(data["id"]) > 512:
                            raise V2Error("invalid_send_response", "QQ did not return a real message ID; the write is unknown.",
                                          status=502, phase="result_unknown", http_status=response.status, trace_id=response.trace_id)
                        break
                    except ReplyModeChanged:
                        attempted = False
                    except V2Error as exc:
                        if (session is None and delivery.wire_source and definite_source_rejection(exc, attempted)
                                and exc.business_code in ACTIVE_FALLBACK_CODES):
                            self.store.block_source(source, exc.business_code, allow_active=True)
                            attempted = False
                            delivery.switch({"code": "passive_source_rejected", "business_code": exc.business_code}, outcome="rejected", error=exc)
                        elif (session is not None and delivery.data["mode"] == "active"
                                and definite_source_rejection(exc, attempted) and exc.business_code == ACTIVE_DENIED_CODE):
                            # One bounded active-to-passive conversion for host session sends.
                            if session.source is None:
                                delivery.data["fallback_skipped"] = {"code": "no_session_source"}
                                raise
                            converted = False
                            try:
                                delivery.switch_passive({"code": "active_source_rejected", "business_code": ACTIVE_DENIED_CODE},
                                                        outcome="rejected", error=exc)
                                converted = True
                            except V2Error as denied:
                                delivery.data["fallback_skipped"] = {"code": denied.code}
                            if converted:
                                attempted = False
                            else:
                                raise
                        else:
                            raise
                result = {"message_id": data["id"], "operation_id": op_id, "msg_seq": delivery.seq, "state": "sent",
                          "delivery": delivery.finish_attempt("sent", trace_id=response.trace_id)}
                if response.trace_id:
                    result["trace_id"] = response.trace_id
                result["wire_started"] = wire_started
                if prepared:
                    result["media"] = {"kind": prepared.kind, "requested_kind": prepared.input.kind,
                                       "source": "url" if prepared.blob is None else "bytes",
                                       "upload_operation_id": upload["operation_id"] if upload else None}
                    if prepared.blob is not None:
                        result["media"]["size"] = prepared.blob.size
                if isinstance(data.get("timestamp"), str) and len(data["timestamp"]) <= 80:
                    result["timestamp"] = data["timestamp"]
                ext = data.get("ext_info")
                if isinstance(ext, dict) and isinstance(ext.get("ref_idx"), str) and ext["ref_idx"]:
                    result["ref_idx"] = text_id(ext["ref_idx"])
                self.store.finish(robot, op_id, "sent", result=result)
                if upload and "raw_url" in upload:
                    return {**result, "media": {**result["media"], "raw_url": upload["raw_url"]}}
                return result
            except asyncio.CancelledError as exc:
                phase = "not_sent" if prepared and not attempted else getattr(exc, "phase", "result_unknown" if attempted else "not_sent")
                self.store.finish(robot, op_id, "unknown" if phase == "result_unknown" else "not_sent")
                raise
            except V2Error as exc:
                phase, details = exc.phase, exc.details
                if prepared and not attempted:
                    details = {"message_sent": False, "media_operation_id": exc.operation_id, "media_phase": exc.phase}
                    phase = "not_sent"
                if attempted and exc.code != "token_refresh_failed" and (exc.business_code in AMBIGUOUS_CODES or exc.http_status == 408 or exc.http_status is not None and exc.http_status >= 500):
                    phase = "result_unknown"
                if response_received:
                    phase = "result_unknown"
                if delivery.wire_source and definite_source_rejection(exc, attempted) and phase == "rejected" and exc.business_code in EXPIRED_CODES:
                    self.store.block_source(delivery.wire_source, exc.business_code, allow_active=exc.business_code in ACTIVE_FALLBACK_CODES)
                outcome = {"not_sent": "not_sent", "rejected": "rejected"}.get(phase, "unknown")
                details = {**(details or {}), "delivery": delivery.finish_attempt(outcome, exc)}
                error = V2Error(exc.code, str(exc), retcode=exc.retcode, status=exc.status, business_code=exc.business_code,
                                trace_id=exc.trace_id, retry_after=exc.retry_after, phase=phase, http_status=exc.http_status, operation_id=op_id, details=details)
                self.store.finish(robot, op_id, outcome, error=error.as_dict())
                raise error from None
            except Exception:
                self.store.finish(robot, op_id, "unknown" if attempted else "not_sent")
                raise V2Error("send_state_failure", "Send state could not be finalized; inspect the retained operation before retrying.",
                              status=503, phase="result_unknown" if attempted else "not_sent", operation_id=op_id) from None
        except V2Error as exc:
            if callback_tokens and exc.phase in {"not_sent", "rejected"}:
                self.callbacks.revoke(callback_tokens, definite=published_here, operation_id=op_id)
            raise
        except asyncio.CancelledError:
            if callback_tokens and not attempted:
                self.callbacks.revoke(callback_tokens)
            raise
        except sqlite3.Error:
            self.storage_failed = True
            raise V2Error("send_state_failure", "Message storage failed; restore it and inspect this operation before retrying.",
                          status=503, phase="result_unknown" if attempted else "not_sent", operation_id=op_id) from None
        finally:
            if prepared:
                prepared.close()
            self.tasks.discard(task)

    async def send_native(self, route, path, body, *, operation_id=None, prepared=None, response_check=None, guard=lambda: None):
        """Send an exact native body through the existing durable message lane."""
        self.check(route, None)
        self.connected(route)
        if len(self.tasks) >= 32:
            raise V2Error("send_capacity", "Too many pending sends.", status=429)
        wire = copy.deepcopy(body)
        message_id, event_id = wire.get("msg_id"), wire.get("event_id")
        if message_id is not None and event_id is not None:
            raise V2Error("invalid_source", "A native send accepts one passive source.")
        kind = "message" if message_id is not None else "event" if event_id is not None else None
        source_id = message_id if message_id is not None else event_id
        seq_requested = wire.get("msg_seq")
        op_id = uuid4().hex if operation_id is None else text_id(operation_id)
        stream = ({"index": wire["index"], "id": wire.get("stream_msg_id")}
                  if path.endswith("/stream_messages") else None)
        try:
            descriptor = prepared.descriptor() if prepared is not None else None
            fingerprint = hashlib.sha256(json.dumps([path, wire, descriptor], sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()
        except (TypeError, ValueError):
            raise V2Error("invalid_request", "Native request must contain finite JSON fields.") from None
        task = asyncio.current_task()
        self.tasks.add(task)
        attempted = False
        try:
            if prepared is not None and (self.media is None or prepared.closed or
                                         prepared.binding != self.media.binding(route) or prepared.blob is None):
                raise V2Error("invalid_media_handle", "Native multipart image must be an owned, live local blob.")
            seq = self.store.reserve_native(route, kind, source_id, fingerprint, op_id, requested_seq=seq_requested, stream=stream)
            delivery = self.store.operation(route.robot, op_id)["result"]["delivery"]
            if kind is not None and route.scene in {"group", "c2c"}:
                wire["msg_seq"] = seq
            if prepared is not None:
                form: dict[str, Any] = {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value) for key, value in wire.items()}
                form["file_image"] = _owned_file_part(prepared, lambda: self.check(route, None))
                spec = RequestSpec(route.robot.environment, "POST", path, multipart=form)
            else:
                spec = RequestSpec(route.robot.environment, "POST", path, json_body=wire)
            def before_send():
                nonlocal attempted
                guard()
                self.check(route, None)
                self.connected(route)
                if prepared is not None:
                    self.media.check(route)
                    if prepared.binding != self.media.binding(route):
                        raise V2Error("media_policy_changed", "Media policy changed before native send.", status=409)
                self.store.mark_in_flight(route.robot, op_id)
                delivery["attempts"][-1]["wire_attempts"] += 1
                delivery["attempts"][-1]["state"] = "in_flight"
                delivery["attempts"][-1].setdefault("wire_started", self.store.now())
                self.store.save_delivery(route.robot, op_id, delivery)
                attempted = True
            try:
                response = await self.http.request(spec, before_send=before_send)
                data = response.data
                if not isinstance(data, dict) or not isinstance(data.get("id"), str) or not 1 <= len(data["id"]) <= 512:
                    raise V2Error("invalid_send_response", "QQ message result has no usable ID.", status=502, phase="result_unknown",
                                  http_status=response.status, trace_id=response.trace_id)
                if stream is not None and stream["id"] is not None and data["id"] != stream["id"]:
                    raise V2Error("stream_id_mismatch", "QQ changed a confirmed stream ID.", status=502, phase="result_unknown")
                if response_check is not None:
                    response_check(data)
                summary = {"message_id": data["id"], "operation_id": op_id, "msg_seq": seq, "state": "sent"}
                if response.trace_id:
                    summary["trace_id"] = response.trace_id
                if stream is not None:
                    summary["native_stream"] = {"index": stream["index"], "id": data["id"],
                                                "finished": wire["input_state"] == 10}
                if isinstance(data.get("timestamp"), str) and len(data["timestamp"]) <= 80:
                    summary["timestamp"] = data["timestamp"]
                ext = data.get("ext_info")
                if isinstance(ext, dict) and isinstance(ext.get("ref_idx"), str) and ext["ref_idx"]:
                    summary["ref_idx"] = text_id(ext["ref_idx"])
                self.store.finish(route.robot, op_id, "sent", result=summary)
                return data
            except asyncio.CancelledError as exc:
                phase = getattr(exc, "phase", "result_unknown" if attempted else "not_sent")
                self.store.finish(route.robot, op_id, "unknown" if phase == "result_unknown" else "not_sent")
                raise
            except V2Error as exc:
                phase = exc.phase
                if attempted and (exc.business_code in AMBIGUOUS_CODES or exc.http_status == 408 or
                                  exc.http_status is not None and exc.http_status >= 500 and exc.code != "token_refresh_failed"):
                    phase = "result_unknown"
                outcome = {"not_sent": "not_sent", "rejected": "rejected"}.get(phase, "unknown")
                self.store.finish(route.robot, op_id, outcome, error=exc.as_dict())
                raise V2Error(exc.code, str(exc), retcode=exc.retcode, status=exc.status, business_code=exc.business_code,
                              trace_id=exc.trace_id, retry_after=exc.retry_after, phase=phase, http_status=exc.http_status,
                              operation_id=op_id, details=exc.details) from None
            except Exception:
                self.store.finish(route.robot, op_id, "unknown" if attempted else "not_sent")
                raise V2Error("send_state_failure", "Native result could not be retained; inspect its operation.",
                              status=503, phase="result_unknown" if attempted else "not_sent", operation_id=op_id) from None
        except sqlite3.Error:
            self.storage_failed = True
            raise V2Error("send_state_failure", "Native write state failed; preserve the ledger before retrying.",
                          status=503, phase="result_unknown" if attempted else "not_sent", operation_id=op_id) from None
        finally:
            if prepared is not None:
                prepared.close()
            self.tasks.discard(task)


    async def close(self):
        self.closed = True
        tasks = self.tasks - {asyncio.current_task()}
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
