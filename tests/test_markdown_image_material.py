"""Markdown images become material references that carry their own pixel size."""

import asyncio
import struct
import zlib
from types import SimpleNamespace

import pytest
from aiohttp import web
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from qq_v2_sdk.transport.http import HTTPTransport
from test_messaging_state import NOW, chat_payload
from test_transport_http import MappedSession, upstream

from v2.errors import V2Error
from v2.extensions.state import ExtensionStore
from v2.media.materials import MaterialLibrary, probe, sniff
from v2.messaging.convert import convert_chat
from v2.messaging.outbound import SendingCore
from v2.messaging.session_sources import SessionSendPolicy
from v2.messaging.store import MessageStore
from v2.models import InstanceKey
from v2.protocol import RawEnvelope


def png(width, height, shade=b"\x40\x80\xc0"):
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xffffffff)

    raw = b"".join(b"\x00" + shade * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def png_header(width, height):
    """A valid header stating a canvas that is too large to decode in a test."""
    body = b"IHDR" + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + body + struct.pack(">I", zlib.crc32(body) & 0xffffffff)


class FakeHttp:
    def check(self):
        return None


class FakePool:
    async def load(self, value, *, max_bytes):
        outer = self

        class Blob:
            def __init__(self, data):
                self.data, self.size = data, len(data)

            def read(self, offset, count):
                return self.data[offset:offset + count]

            def close(self):
                outer.closed += 1

        self.closed = getattr(self, "closed", 0)
        return Blob(value if isinstance(value, bytes) else open(value, "rb").read())


class FakeTransfer:
    max_tasks = 2

    def __init__(self):
        self.puts = []

    async def put(self, url, *, blob, offset=0, count=None, request_seconds=None, content_type="application/octet-stream"):
        self.puts.append((url, blob.read(0, blob.size), content_type))


class FakeState:
    """Serve the three material endpoints without touching QQ."""

    def __init__(self, *, listing=None, prepare=None, complete=None):
        self.listing, self.prepare, self.complete = listing or {"images": []}, prepare, complete
        self.calls, self.ops = [], []

    async def execute(self, http, spec, *, op_id, kind, validate, before_send):
        self.calls.append((spec.method, spec.path, spec.json_body, spec.params))
        self.ops.append(op_id)
        if spec.path == "/v2/media-images" and spec.method == "GET":
            cursor = (spec.params or {}).get("cursor")
            data = self.listing(cursor) if callable(self.listing) else self.listing
            return validate(data)
        if spec.path.endswith("/prepare"):
            return validate(self.prepare or {"upload_id": "upload-1", "presigned_url": "https://cos.test/md?sign=private"})
        if spec.path.endswith("/complete"):
            return validate(self.complete or {"url": "qqbot-media://image/v1/fixture", "ttl": 7776000, "image_id": "i-1"})
        raise AssertionError(spec.path)


def image(data):
    return SimpleNamespace(kind="image", value=data, validate=lambda: None)


def library(state, **kwargs):
    identity = SimpleNamespace(robot=SimpleNamespace(environment="production"))
    return MaterialLibrary(identity, FakeHttp(), state, FakePool(), transfer=FakeTransfer(), **kwargs)


def test_sniff_and_probe_report_the_original_size():
    assert sniff(png(300, 120)) == "image/png"
    assert sniff(b"\xff\xd8\xff" + b"x" * 32) == "image/jpeg"
    assert sniff(b"RIFF" + b"\x00" * 4 + b"WEBP" + b"\x00" * 4) == "image/webp"
    assert sniff(b"not an image") is None
    assert probe(png(300, 120)) == ("image/png", 300, 120)


def test_probe_rejects_what_the_platform_cannot_store():
    with pytest.raises(V2Error) as unsupported_type:
        probe(b"BM" + b"\x00" * 64)
    assert unsupported_type.value.code == "invalid_media_type"
    with pytest.raises(V2Error) as truncated:
        probe(png(16, 16)[:40])  # A header alone still passes sniffing.
    assert truncated.value.code == "invalid_media_type"
    with pytest.raises(V2Error) as oversized:
        probe(b"\x89PNG\r\n\x1a\n" + b"\x00" * (10 * 1024 * 1024))
    assert oversized.value.code == "invalid_file_size"


def test_probe_rejects_an_oversized_canvas_before_decoding_it():
    with pytest.raises(V2Error) as huge:
        probe(png_header(20_000, 20_000))  # 400M pixels, no raster to decode.
    assert huge.value.code == "invalid_media_type"


@pytest.mark.asyncio
async def test_snippet_uploads_once_and_quotes_the_original_size():
    state = FakeState()
    lib = library(state)
    data = png(300, 120)
    first = await lib.snippet(image(data))
    second = await lib.snippet(image(data))
    assert first == second == "![image #300px #120px](qqbot-media://image/v1/fixture)"
    assert [call[1] for call in state.calls] == ["/v2/media-images", "/v2/media-images/prepare", "/v2/media-images/complete"]
    prepared = state.calls[1][2]
    assert prepared["content_type"] == "image/png" and prepared["file_name"].startswith("md-")
    # The signed URL must reach COS unchanged, signature query included.
    assert lib.transfer.puts[0][0] == "https://cos.test/md?sign=private"
    assert lib.transfer.puts[0][2] == "image/png"


@pytest.mark.asyncio
async def test_restart_reuses_only_the_matching_named_upload():
    import hashlib
    data = png(40, 30)
    name = "md-" + hashlib.sha256(data).hexdigest()[:32] + ".png"
    state = FakeState(listing={"images": [
        {"file_name": "md-other.png", "url": "qqbot-media://image/v1/unrelated"},
        {"file_name": name, "url": "qqbot-media://image/v1/restored"},
    ]})
    lib = library(state)
    snippet = await lib.snippet(image(data))
    assert snippet == "![image #40px #30px](qqbot-media://image/v1/restored)"
    assert [call[1] for call in state.calls] == ["/v2/media-images"]
    assert lib.transfer.puts == []


@pytest.mark.asyncio
async def test_lookup_follows_listing_cursors():
    data = png(24, 16)
    import hashlib
    name = "md-" + hashlib.sha256(data).hexdigest()[:32] + ".png"

    def listing(cursor):
        if cursor is None:
            return {"images": [{"file_name": "md-older.png", "url": "qqbot-media://image/v1/older"}], "next_cursor": "page-2"}
        return {"images": [{"file_name": name, "url": "qqbot-media://image/v1/found"}], "next_cursor": None}

    state = FakeState(listing=listing)
    snippet = await library(state).snippet(image(data))
    assert snippet == "![image #24px #16px](qqbot-media://image/v1/found)"
    assert [call[3] for call in state.calls] == [None, {"cursor": "page-2"}]


@pytest.mark.asyncio
async def test_cached_reference_expires_instead_of_being_reused_forever():
    now = [0.0]
    state = FakeState()
    lib = library(state, clock=lambda: now[0])
    data = png(8, 8)
    await lib.snippet(image(data))
    now[0] += 86_401
    await lib.snippet(image(data))
    assert [call[1] for call in state.calls].count("/v2/media-images/prepare") == 2


@pytest.mark.asyncio
async def test_concurrent_sends_share_one_upload():
    state = FakeState()
    lib = library(state)
    data = png(12, 12)
    first, second = asyncio.create_task(lib.snippet(image(data))), asyncio.create_task(lib.snippet(image(data)))
    results = await asyncio.gather(first, second)
    assert results[0] == results[1]
    assert [call[1] for call in state.calls].count("/v2/media-images/prepare") == 1


@pytest.mark.asyncio
async def test_full_quota_reports_itself():
    class Full(FakeState):
        async def execute(self, http, spec, **kwargs):
            raise V2Error("qq_api_error", "QQ API rejected the request (business code 40035007).",
                          business_code=40035007, phase="rejected", http_status=400)

    with pytest.raises(V2Error) as full:
        await library(Full()).snippet(image(png(8, 8)))
    assert full.value.code == "material_quota_exhausted" and full.value.business_code == 40035007


def test_only_durable_material_fields_are_retained():
    from v2.media.materials import _reduce_complete, _reduce_list, _reduce_prepare

    assert _reduce_prepare({"upload_id": "u-1", "presigned_url": "https://cos.test/p?sign=private"}) == {"upload_id": "u-1"}
    done = _reduce_complete({"url": "qqbot-media://image/v1/x", "ttl": 60, "image_id": "i-1",
                             "preview_url": "https://cos.test/p?sign=private"})
    assert done == {"url": "qqbot-media://image/v1/x", "ttl": 60, "image_id": "i-1"}
    assert "presigned_url" not in _reduce_list({"images": [], "next_cursor": None})


@pytest.mark.asyncio
async def test_each_attempt_carries_its_own_operation_id():
    state = FakeState()
    await library(state).snippet(image(png(10, 10)))
    await library(state).snippet(image(png(10, 10)))
    assert len(set(state.ops)) == len(state.ops) == 6


@pytest.fixture
async def markdown(config, tmp_path, monkeypatch):
    from astrbot.core.utils.metrics import Metric
    monkeypatch.setattr(Metric, "upload", lambda **kwargs: None)
    identity = InstanceKey.from_config(config)
    store = MessageStore(tmp_path / "state", clock=lambda: NOW)
    state = ExtensionStore(store)
    calls = []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "md-material", "expires_in": 7200})
        calls.append((request.path, await request.json()))
        return web.json_response({"id": "md-material-" + str(len(calls))})

    class Materials:
        def __init__(self):
            self.requests = []

        async def snippet(self, value, *, alt="image"):
            self.requests.append(value)
            return "![image #300px #120px](qqbot-media://image/v1/inlined)"

    async with upstream(handler) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        materials = Materials()

        def core(**options):
            return SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True, materials=materials, **options)

        enabled = core(markdown_default=True, reply_markdown=True, materials_enabled=True)
        off = core(markdown_default=True, reply_markdown=True, materials_enabled=False)
        # One core where the two settings disagree, so each branch's own setting is observable.
        mixed = core(markdown_default=True, reply_markdown=False)
        try:
            chat = convert_chat(identity, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE"), NOW))
            store.observe(chat)
            yield type("M", (), {"enabled": enabled, "off": off, "mixed": mixed,
                                 "materials": materials, "calls": calls,
                                 "route": chat.route, "file": tmp_path / "a.png"})
        finally:
            for instance in (enabled, off, mixed):
                await instance.close()
            await state.close()
            await http.close()
            store.close()


@pytest.mark.asyncio
async def test_markdown_image_is_inlined_as_a_material_reference(markdown):
    markdown.file.write_bytes(png(300, 120))
    chain = MessageChain([Plain("说明"), Image(file=str(markdown.file))]).use_markdown(True)
    result = await markdown.enabled.send(markdown.route, chain)
    assert result["state"] == "sent"
    body = markdown.calls[-1][1]
    assert body["msg_type"] == 2
    assert body["markdown"]["content"] == "说明![image #300px #120px](qqbot-media://image/v1/inlined)"
    assert "content" not in body
    assert len(markdown.materials.requests) == 1


@pytest.mark.asyncio
async def test_image_keeps_its_place_between_surrounding_text(markdown):
    markdown.file.write_bytes(png(300, 120))
    chain = MessageChain([Plain("前"), Image(file=str(markdown.file)), Plain("后")]).use_markdown(True)
    await markdown.enabled.send(markdown.route, chain)
    content = markdown.calls[-1][1]["markdown"]["content"]
    assert content.startswith("前") and content.endswith("后") and content.index("![") < content.index("后")


@pytest.mark.asyncio
async def test_switched_off_markdown_media_keeps_the_old_rejection(markdown):
    markdown.file.write_bytes(png(300, 120))
    chain = MessageChain([Plain("说明"), Image(file=str(markdown.file))]).use_markdown(True)
    with pytest.raises(V2Error) as rejected:
        await markdown.off.send(markdown.route, chain)
    assert rejected.value.code == "unsupported"
    assert markdown.materials.requests == []


@pytest.mark.asyncio
async def test_pending_material_conversions_count_against_the_send_capacity(markdown):
    markdown.file.write_bytes(png(300, 120))
    markdown.enabled.converting = 32
    chain = MessageChain([Plain("说明"), Image(file=str(markdown.file))]).use_markdown(True)
    with pytest.raises(V2Error) as full:
        await markdown.enabled.send(markdown.route, chain)
    assert full.value.code == "send_capacity"
    assert markdown.materials.requests == []


@pytest.mark.asyncio
async def test_reply_markdown_switch_only_covers_direct_sends(markdown):
    # use_markdown on and reply_markdown off: only the session branch may send Markdown.
    await markdown.mixed.send(markdown.route, MessageChain([Plain("回复")]))
    direct = markdown.calls[-1][1]
    assert direct["msg_type"] == 0 and direct["content"] == "回复"
    await markdown.mixed.send(markdown.route, MessageChain([Plain("会话")]), session=SessionSendPolicy(None, "none"))
    session = markdown.calls[-1][1]
    assert session["msg_type"] == 2 and session["markdown"]["content"] == "会话"


@pytest.mark.asyncio
async def test_upload_put_sends_the_prepared_content_type(tmp_path):
    from v2.media.io import BlobPool, UploadTransfer
    from v2.media.materials import MAX_BYTES

    class Response:
        status, headers = 200, {}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        @property
        def content(self):
            class Empty:
                def iter_chunked(self, size):
                    return self

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    raise StopAsyncIteration

            return Empty()

    seen = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        def request(self, method, url, **kwargs):
            seen.append((method, url, kwargs["headers"]["Content-Type"]))
            return Response()

    pool = BlobPool(tmp_path / "spool")
    blob = await pool.load(png(4, 4), max_bytes=MAX_BYTES)
    transfer = UploadTransfer(pool, session_factory=Session)
    try:
        await transfer.put("https://cos.test/md?sign=private", blob=blob, content_type="image/png")
        with pytest.raises(V2Error) as injected:
            await transfer.put("https://cos.test/md?sign=private", blob=blob, content_type="image/png\r\nX-Evil: 1")
        assert seen == [("PUT", "https://cos.test/md?sign=private", "image/png")]
        assert injected.value.code == "invalid_media_input"
    finally:
        await transfer.close()
        pool.close()
