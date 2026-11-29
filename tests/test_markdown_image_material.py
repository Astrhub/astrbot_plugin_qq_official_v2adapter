"""Markdown images become material references that carry their own pixel size."""

import struct
from types import SimpleNamespace
import zlib

import pytest
from aiohttp import web
from astrbot.core.message.components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain
from test_messaging_state import NOW, chat_payload
from test_transport_http import MappedSession, upstream

from v2.errors import V2Error
from v2.extensions.state import ExtensionStore
from v2.media.materials import MaterialLibrary, probe, sniff
from v2.messaging.convert import convert_chat
from v2.messaging.outbound import SendingCore
from v2.messaging.store import MessageStore
from v2.models import InstanceKey
from v2.protocol import RawEnvelope
from v2.transport.http import HTTPTransport


def png(width, height, shade=b"\x40\x80\xc0"):
    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body) & 0xffffffff)

    raw = b"".join(b"\x00" + shade * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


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
        self.calls = []

    async def execute(self, http, spec, *, op_id, kind, validate, before_send):
        self.calls.append((spec.method, spec.path, spec.json_body))
        if spec.path == "/v2/media-images" and spec.method == "GET":
            return self.listing
        if spec.path.endswith("/prepare"):
            return self.prepare or {"upload_id": "upload-1", "presigned_url": "https://cos.test/md?sign=private"}
        if spec.path.endswith("/complete"):
            return self.complete or {"url": "qqbot-media://image/v1/fixture", "ttl": 7776000}
        raise AssertionError(spec.path)


def library(state):
    identity = SimpleNamespace(robot=SimpleNamespace(environment="production"))
    return MaterialLibrary(identity, FakeHttp(), state, FakePool(), transfer=FakeTransfer())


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
    header_only = png(16, 16)[:40]
    with pytest.raises(V2Error) as truncated:
        probe(header_only)  # A header alone still passes sniffing.
    assert truncated.value.code == "invalid_media_type"
    with pytest.raises(V2Error) as oversized:
        probe(b"\x89PNG\r\n\x1a\n" + b"\x00" * (10 * 1024 * 1024))
    assert oversized.value.code == "invalid_file_size"


@pytest.mark.asyncio
async def test_snippet_uploads_once_and_quotes_the_original_size():
    state, lib = FakeState(), None
    lib = library(state)
    data = png(300, 120)
    first = await lib.snippet(type("V", (), {"kind": "image", "value": data, "validate": lambda self: self})())
    second = await lib.snippet(type("V", (), {"kind": "image", "value": data, "validate": lambda self: self})())
    assert first == second == "![image #300px #120px](qqbot-media://image/v1/fixture)"
    assert [call[1] for call in state.calls] == ["/v2/media-images", "/v2/media-images/prepare", "/v2/media-images/complete"]
    prepared = state.calls[1][2]
    assert prepared["content_type"] == "image/png" and prepared["file_name"].startswith("md-")
    assert lib.transfer.puts and lib.transfer.puts[0][0].startswith("https://cos.test/")
    assert lib.transfer.puts[0][2] == "image/png"


@pytest.mark.asyncio
async def test_restart_reuses_the_named_upload_instead_of_spending_quota():
    data = png(40, 30)
    import hashlib
    name = "md-" + hashlib.sha256(data).hexdigest()[:32] + ".png"
    state = FakeState(listing={"images": [{"file_name": name, "url": "qqbot-media://image/v1/restored"}]})
    lib = library(state)
    snippet = await lib.snippet(type("V", (), {"kind": "image", "value": data, "validate": lambda self: self})())
    assert snippet == "![image #40px #30px](qqbot-media://image/v1/restored)"
    assert [call[1] for call in state.calls] == ["/v2/media-images"]
    assert lib.transfer.puts == []


@pytest.mark.asyncio
async def test_full_quota_reports_itself():
    class Full(FakeState):
        async def execute(self, http, spec, **kwargs):
            raise V2Error("qq_api_error", "QQ API rejected the request (business code 40035007).",
                          business_code=40035007, phase="rejected", http_status=400)

    with pytest.raises(V2Error) as full:
        await library(Full()).snippet(type("V", (), {"kind": "image", "value": png(8, 8), "validate": lambda self: self})())
    assert full.value.code == "material_quota_exhausted" and full.value.business_code == 40035007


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
        core = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True, markdown_default=True,
                           materials=materials, materials_enabled=True)
        off = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True, markdown_default=True,
                          materials=materials, materials_enabled=False)
        reply_only = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True,
                                 markdown_default=False, reply_markdown=True)
        proactive_only = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True,
                                     markdown_default=True, reply_markdown=False)
        try:
            chat = convert_chat(identity, RawEnvelope(chat_payload("GROUP_AT_MESSAGE_CREATE"), NOW))
            store.observe(chat)
            yield type("M", (), {"core": core, "off": off, "materials": materials, "calls": calls, "chat": chat,
                                 "route": chat.route, "file": tmp_path / "a.png",
                                 "reply_only": reply_only, "proactive_only": proactive_only})
        finally:
            await core.close()
            await off.close()
            await reply_only.close()
            await proactive_only.close()
            await state.close()
            await http.close()
            store.close()


@pytest.mark.asyncio
async def test_markdown_image_is_inlined_as_a_material_reference(markdown):
    markdown.file.write_bytes(png(300, 120))
    chain = MessageChain([Plain("说明"), Image(file=str(markdown.file))]).use_markdown(True)
    result = await markdown.core.send(markdown.route, chain)
    assert result["state"] == "sent"
    body = markdown.calls[-1][1]
    assert body["msg_type"] == 2
    assert body["markdown"]["content"].endswith("![image #300px #120px](qqbot-media://image/v1/inlined)")
    assert "说明" in body["markdown"]["content"] and "content" not in body
    assert len(markdown.materials.requests) == 1


@pytest.mark.asyncio
async def test_switched_off_markdown_media_keeps_the_old_rejection(markdown):
    markdown.file.write_bytes(png(300, 120))
    chain = MessageChain([Plain("说明"), Image(file=str(markdown.file))]).use_markdown(True)
    with pytest.raises(V2Error) as rejected:
        await markdown.off.send(markdown.route, chain)
    assert rejected.value.code == "unsupported"
    assert markdown.materials.requests == []


@pytest.mark.asyncio
async def test_reply_markdown_switch_only_covers_direct_sends(markdown):
    await markdown.reply_only.send(markdown.route, MessageChain([Plain("回复")]))
    await markdown.proactive_only.send(markdown.route, MessageChain([Plain("回复")]))
    reply_body, direct_body = markdown.calls[-2][1], markdown.calls[-1][1]
    assert reply_body["msg_type"] == 2 and reply_body["markdown"]["content"] == "回复"
    assert direct_body["msg_type"] == 0 and direct_body["content"] == "回复"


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
