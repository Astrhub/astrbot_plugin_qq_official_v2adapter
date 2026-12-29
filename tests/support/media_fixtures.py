import asyncio
import base64
import ssl
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
import pytest
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from qq_v2_sdk.transport.http import HTTPTransport
from support.payloads import NOW
from transport_assembly import MappedSession, upstream

from v2.extensions.state import ExtensionStore
from v2.media.io import BlobPool, UploadTransfer
from v2.media.service import MediaService
from v2.messaging.store import MessageStore
from v2.models import InstanceKey

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jhX8AAAAASUVORK5CYII=")

@asynccontextmanager
async def local_tls(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture.invalid")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1)).add_extension(x509.SubjectAlternativeName([x509.DNSName("cos.test")]), critical=False)
            .sign(key, hashes.SHA256()))
    certificate, private_key = tmp_path / "test.pem", tmp_path / "test.key"
    certificate.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private_key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certificate, private_key)
    calls = []
    async def handle(request):
        assert request.method == "PUT" and request.host == "cos.test:" + str(port)
        assert not {"authorization", "cookie", "x-union-appid"} & {k.lower() for k in request.headers}
        calls.append(await request.read())
        return web.Response()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0, ssl_context=server)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        yield port, certificate, calls
    finally:
        await runner.cleanup()


class AssetSession:
    def __init__(self, base, calls):
        self.base, self.calls = base, calls
        self.inner = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.inner.close()

    def request(self, method, url, **kwargs):
        p = urlsplit(url)
        assert method == "PUT" and p.scheme == "https" and p.hostname == "cos.test" and p.port in (None, 443)
        assert not any(k.lower() in {"authorization", "cookie", "x-union-appid"} for k in kwargs["headers"])
        assert kwargs["allow_redirects"] is False
        self.calls.append((method, url))
        return self.inner.request(method, self.base + p.path + ("?" + p.query if p.query else ""), **kwargs)


@pytest.fixture
async def media(config, tmp_path):
    identity = InstanceKey.from_config(config)
    clock = [NOW]
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    state, pool = ExtensionStore(store), BlobPool(tmp_path / "spool")
    calls, transfers, puts, modes = [], [], [], []
    entered, release = asyncio.Event(), asyncio.Event()
    async def handler(request):
        if request.path.startswith("/part/"):
            assert "Authorization" not in request.headers
            puts.append(await request.read())
            if modes and modes[0] == "wait_put":
                entered.set()
                await release.wait()
            return web.Response(status=200)
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "media-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot media-fixture"
        if request.content_type == "multipart/form-data":
            fields = {}
            reader = await request.multipart()
            while part := await reader.next():
                fields[part.name] = bytes(await part.read()) if part.filename else await part.text()
            calls.append((request.path, fields))
            if modes and modes[0] == "send401":
                modes.pop(0)
                return web.json_response({"code": 40011027}, status=401)
            if modes and type(modes[0]) is int:
                return web.json_response({"code": modes.pop(0)}, status=400)
            return web.json_response({"id": "actual-channel-message"})
        if request.method == "DELETE":
            calls.append((request.path, None))
            return web.Response(status=204)
        body = await request.json()
        calls.append((request.path, body))
        if request.path.endswith("/messages"):
            if modes and type(modes[0]) is int:
                return web.json_response({"code": modes.pop(0)}, status=400)
            return web.json_response({"id": "actual-media-message"})
        if modes and modes[0] == "prepare_retry" and request.path.endswith("upload_prepare"):
            modes.pop(0)
            return web.json_response({"code": 40093001})
        if modes and modes[0] == "daily" and request.path.endswith("upload_part_finish"):
            return web.json_response({"code": 40093002}, headers={"Retry-After": "60"})
        if request.path.endswith("upload_prepare"):
            size = int(body["file_size"])
            block = modes[0].get("block_size", 40) if modes and isinstance(modes[0], dict) else 40
            parts = [{"index": i, "block_size": str(min(block, size - i * block)), "presigned_url": f"https://cos.test/part/{i}?sign=do-not-store"}
                     for i in range((size + block - 1) // block)]
            if modes and isinstance(modes[0], dict) and "part_indices" in modes[0]:
                for part, index in zip(parts, modes[0]["part_indices"], strict=True):
                    part["index"] = index
            return web.json_response({"upload_id": "fixture-upload", "block_size": str(block), "parts": parts, "upload_config": {"concurrency": 1, "retry_timeout": 30, "retry_delay": 0}})
        if request.path.endswith("upload_part_finish"):
            return web.json_response({})
        if request.path.endswith("files"):
            if modes and modes[0] == "files_http_500":
                return web.json_response({"code": 40034128}, status=500)
            if modes and modes[0] == "files_rejected":
                return web.json_response({"code": 850026, "message": "private-url-must-not-leak"}, status=400, headers={"X-Tps-Trace-Id": "fixture-files", "Retry-After": "3"})
            if modes and modes[0] == "wait_files":
                entered.set()
                await release.wait()
            assert body["srv_send_msg"] is False
            if modes and modes[0] == "slow_upload":
                clock[0] += 121
            if modes and modes[0] == "expired":
                clock[0] += 3601
            if modes and modes[0] == "unknown":
                return web.json_response({})
            return web.json_response({"file_info": "actual-file-receipt", "file_uuid": "file-uuid", "ttl": 5,
                                      "raw_url": "https://cos.test/private?sign=must-not-persist"})
        raise AssertionError(request.path)
    async def advance(seconds):
        clock[0] += seconds
    async with upstream(handler) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        transfer = UploadTransfer(pool, session_factory=lambda: AssetSession(base, transfers))
        service = MediaService(identity, http, state, pool, transfer=transfer, sleep=advance)
        try:
            yield SimpleNamespace(identity=identity, clock=clock, store=store, state=state, pool=pool, http=http, service=service,
                                  calls=calls, transfers=transfers, puts=puts, modes=modes, entered=entered, release=release)
        finally:
            release.set()
            await service.close()
            await state.close()
            await http.close()
            pool.close()
            store.close()


def sending_core(m, event="GROUP_AT_MESSAGE_CREATE"):
    from qq_v2_sdk import RawEnvelope
    from support.payloads import chat_payload

    from v2.messaging.convert import convert_chat
    from v2.messaging.outbound import SendingCore
    chat = convert_chat(m.identity, RawEnvelope(chat_payload(event), m.clock[0]))
    m.store.observe(chat)
    core = SendingCore(m.identity, m.http, m.store, media=m.service, is_online=lambda: True, ws_online=lambda: True)
    return core, chat
