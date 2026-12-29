"""System network uploads retain TLS, endpoint and write-outcome boundaries."""
import asyncio
import base64
import socket
import ssl

import pytest
from aiohttp import web
from qq_v2_sdk import V2Error
from support.media_fixtures import PNG
from support.media_fixtures import local_tls
from support.media_fixtures import media as media
from transport_assembly import upstream

from v2.media.io import BlobPool, UploadTransfer
from v2.media.types import MediaInput
from v2.models import SessionRoute


async def test_official_put_accepts_fake_ip_without_local_resolution_gate(media, monkeypatch):
    m = media
    original = m.http.request
    async def request(spec, **kwargs):
        response = await original(spec, **kwargs)
        if spec.path.endswith("/upload_prepare"):
            for part in response.data["parts"]:
                part["presigned_url"] = "https://198.18.0.89/part/" + str(part["index"]) + "?sign=fixture%2Fprivate&x=a+b"
        return response
    monkeypatch.setattr(m.http, "request", request)
    factory = m.service.transfer.session_factory
    def mapped():
        session = factory()
        raw = session.request
        def put(method, url, **kwargs):
            assert method == "PUT" and url.startswith("https://198.18.0.89/part/")
            assert kwargs["allow_redirects"] is False
            # Assert the original destination before the test-only loopback remap.
            result = raw(method, url.replace("https://198.18.0.89/", "https://cos.test/", 1), **kwargs)
            m.transfers[-1] = (method, url)
            return result
        session.request = put
        return session
    monkeypatch.setattr(m.service.transfer, "session_factory", mapped)
    route = SessionRoute(m.identity.robot, "group", "target")
    prepared = await m.service.prepare(route, MediaInput("image", "base64://" + base64.b64encode(PNG).decode()))
    try:
        await m.service.upload(route, prepared, operation_id="fake-ip-upload")
        assert b"".join(m.puts) == PNG
        assert m.transfers == [("PUT", f"https://198.18.0.89/part/{i}?sign=fixture%2Fprivate&x=a+b") for i in (0, 1)]
        assert "fixture%2Fprivate" not in "\n".join(m.store.db.iterdump())
    finally:
        prepared.close()


@pytest.mark.parametrize("trusted,hostname", [(False, "cos.test"), (True, "wrong.test"), (True, "cos.test")])
async def test_production_put_uses_system_resolver_and_verifies_tls(tmp_path, monkeypatch, trusted, hostname):
    async with local_tls(tmp_path) as (port, certificate, calls):
        loop = asyncio.get_running_loop()
        lookups = []
        async def system_dns(host, service, **kwargs):
            assert host == hostname and service == port
            lookups.append((host, service))
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("127.0.0.1", port))]
        monkeypatch.setattr(loop, "getaddrinfo", system_dns)
        pool = BlobPool(tmp_path / "spool")
        blob = await pool.load("base64://" + base64.b64encode(PNG).decode(), roots=[], max_bytes=100)
        from astrbot.core.utils import http_ssl as host_tls
        monkeypatch.setattr(host_tls, "_SHARED_TLS_CONTEXT", None)
        if trusted:
            monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        else:
            monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        transfer = UploadTransfer(pool)
        session = transfer._session()
        context = host_tls.build_ssl_context_with_certifi()
        assert session.connector._ssl is context and not session.trust_env
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        transfer.session_factory = lambda: session
        try:
            if trusted and hostname == "cos.test":
                await transfer.put(f"https://{hostname}:{port}/part?sign=private", blob=blob)
                assert calls == [PNG]
            else:
                with pytest.raises(V2Error) as error:
                    await transfer.put(f"https://{hostname}:{port}/part?sign=private", blob=blob)
                assert error.value.code == "media_network_failure" and error.value.phase == "not_sent"
                assert not calls and "private" not in str(error.value)
            assert lookups == [(hostname, port)] and session.closed and not transfer.tasks
        finally:
            await session.close()
            await transfer.close()
            pool.close()


async def test_upload_timeout_is_unknown_not_replayed_and_closes_session(tmp_path):
    from support.media_fixtures import AssetSession
    entered, release = asyncio.Event(), asyncio.Event()
    async def handle(request):
        await request.read()
        entered.set()
        await release.wait()
        return web.Response()
    pool = BlobPool(tmp_path / "spool")
    blob = await pool.load("base64://" + base64.b64encode(PNG).decode(), roots=[], max_bytes=100)
    async with upstream(handle) as base:
        session = AssetSession(base, [])
        transfer = UploadTransfer(pool, session_factory=lambda: session)
        # Reschedule this task's outer deadline rather than waiting on a wall-clock timer.
        async def run():
            async with asyncio.timeout(None) as deadline:
                box.append(deadline)
                try:
                    await transfer.put("https://cos.test/part?sign=private", blob=blob)
                except asyncio.CancelledError as exc:
                    phases.append(exc.phase)
                    raise
        box, phases = [], []
        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            box[0].reschedule(asyncio.get_running_loop().time() - 1)
            with pytest.raises(TimeoutError):
                await task
            assert session.inner.closed and not transfer.tasks and len(session.calls) == 1
            assert phases == ["result_unknown"]
        finally:
            release.set()
            await transfer.close()
            pool.close()


async def test_upload_network_error_traceback_does_not_expose_signed_url(tmp_path):
    import traceback

    import aiohttp
    class BrokenSession:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return None
        def request(self, method, url, **kwargs):
            raise aiohttp.ServerTimeoutError("timed out at " + url)
    pool = BlobPool(tmp_path / "spool")
    blob = await pool.load("base64://" + base64.b64encode(PNG).decode(), roots=[], max_bytes=100)
    transfer = UploadTransfer(pool, session_factory=BrokenSession)
    url = "https://cos.test/part?sign=private"
    try:
        with pytest.raises(V2Error) as error:
            await transfer.put(url, blob=blob)
        assert error.value.phase == "result_unknown"
        assert "sign=private" not in "".join(traceback.format_exception(error.value))
    finally:
        await transfer.close()
        pool.close()
