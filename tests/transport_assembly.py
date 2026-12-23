import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from qq_v2_sdk.transport.config import TransportConfig
from qq_v2_sdk.transport.webhook import signing_key


def request_body_json(kwargs):
    """Decode the JSON body sent by HTTPTransport from recorded session kwargs."""
    data = kwargs.get("data")
    if isinstance(data, (bytes, bytearray)):
        return json.loads(data)
    if hasattr(data, "getvalue"):
        return json.loads(data.getvalue())
    return kwargs.get("json")


class MappedSession:
    """Explicit fixture: preserve the driver but route fixed QQ URLs to local mock I/O."""
    def __init__(self, base):
        self.base = base
        self.inner = aiohttp.ClientSession()
        self.calls = []

    @property
    def closed(self):
        return self.inner.closed

    def request(self, method, url, **kwargs):
        parsed = urlsplit(url)
        assert parsed.scheme == "https" and parsed.hostname in {"api.bot.qq.com", "q.qq.com"}
        assert parsed.port in (None, 443) and parsed.username is None and parsed.password is None
        self.calls.append((method, url, kwargs))
        return self.inner.request(method, self.base + parsed.path + ("?" + parsed.query if parsed.query else ""), **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)

    async def close(self):
        await self.inner.close()


@asynccontextmanager
async def upstream(handler):
    app = web.Application(client_max_size=9 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
    finally:
        await runner.cleanup()


def event(id="outer", seq=2):
    return {"op": 0, "s": seq, "id": id, "t": "FUTURE_EVENT", "d": {"id": "not-message", "extra": [1, 2]}}


class Callback:
    def __init__(self, payload, headers=None, *, raw=None):
        self.raw = raw if raw is not None else json.dumps(payload, separators=(",", ":")).encode()
        self.headers = CIMultiDict(headers or {})
        self.method = "POST"

    async def stream(self):
        for n in range(0, len(self.raw), 4096):
            yield self.raw[n:n + 4096]


def signed(payload, *, appid="app", secret="fixture-secret", now=1000):
    req = Callback(payload, {"X-Bot-Appid": appid, "X-Signature-Timestamp": str(now)})
    req.headers["X-Signature-Ed25519"] = signing_key(secret).sign(str(now).encode() + req.raw).hex()
    return req


class FakeWS:
    def __init__(self, frames):
        self.frames = asyncio.Queue()
        for frame in frames:
            self.frames.put_nowait(frame)
        self.sent = []
        self.closed = False
        self.close_code = 1000
        self.idle = asyncio.Event()

    async def receive(self):
        if self.frames.empty():
            self.idle.set()
        frame = await self.frames.get()
        if isinstance(frame, int):
            self.close_code = frame
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=frame)
        return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=json.dumps(frame))

    async def send_json(self, value):
        self.sent.append(value)

    async def close(self):
        self.closed = True


def gateway_document(url, *, shards=1, remaining=100, concurrency=100, reset=86400000):
    return {"url": url, "shards": shards, "session_start_limit": {
        "total": 100, "remaining": remaining, "max_concurrency": concurrency, "reset_after": reset}}


class FakeGatewayHTTP:
    def __init__(self, identity, sockets):
        self.identity, self.sockets = identity, list(sockets)
        self.transport_config = TransportConfig()
        self.session = self
        self.connects = 0

    async def request(self, _):
        return SimpleNamespace(data=gateway_document("wss://api.bot.qq.com/websocket"))

    async def token(self):
        return "fixture-access-token"

    async def ws_connect(self, *args, **kwargs):
        self.connects += 1
        item = self.sockets.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


HELLO = {"op": 10, "d": {"heartbeat_interval": 45000}}
READY = {"op": 0, "s": 1, "t": "READY", "d": {"session_id": "fixture-session", "user": {"id": "bot"}}}


class StepClock:
    def __init__(self):
        self.now = 0
        self.waits = asyncio.Queue()

    async def sleep(self, delay):
        future = asyncio.get_running_loop().create_future()
        self.waits.put_nowait((delay, future))
        await future

    async def tick(self):
        delay, future = await asyncio.wait_for(self.waits.get(), 1)
        self.now += delay
        future.set_result(None)


async def wait_until(predicate, seconds=2.0):
    """Wait until an asynchronous transport condition becomes true."""
    deadline = asyncio.get_running_loop().time() + seconds
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise AssertionError("Timed out waiting for transport condition.")
        await asyncio.sleep(0.01)
