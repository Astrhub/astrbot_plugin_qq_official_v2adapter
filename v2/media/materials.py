"""Platform material images inlined into Markdown with their original pixel size."""

import asyncio
import hashlib
import io
import time
from uuid import uuid4

from astrbot.api import logger

from ..errors import V2Error, unsupported
from ..protocol import RequestSpec
from .io import UploadTransfer, media_url

MAX_BYTES = 10 * 1024 * 1024
MAX_PIXELS = 25_000_000
MAX_SNIPPETS = 256
MAX_PAGES = 20
MIME_SUFFIXES = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp"}
_HEADERS = ((b"\x89PNG\r\n\x1a\n", "image/png"), (b"\xff\xd8\xff", "image/jpeg"),
            (b"GIF87a", "image/gif"), (b"GIF89a", "image/gif"))
# Decoder failures worth reporting as input errors; resource exhaustion still propagates.
_DECODE_ERRORS = (OSError, ValueError, SyntaxError, EOFError)


def sniff(data):
    """Return the accepted image type named by the leading bytes, or None."""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return next((mime for magic, mime in _HEADERS if data.startswith(magic)), None)


def probe(data):
    """Confirm one accepted image decodes and report its type and original size."""
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise V2Error("invalid_media_input", "Material images require encoded bytes.")
    data = bytes(data)
    if not data or len(data) > MAX_BYTES:
        raise V2Error("invalid_file_size", "Platform images must be 1..10485760 bytes.")
    mime = sniff(data)
    if mime is None:
        raise V2Error("invalid_media_type", "Platform images accept png, jpeg, gif or webp only.")
    from PIL import Image as PILImage
    try:
        with PILImage.open(io.BytesIO(data)) as image:
            width, height = image.size
            # The header states the raster size, so reject an oversized canvas before allocating it.
            if not (1 <= width <= 100_000 and 1 <= height <= 100_000 and width * height <= MAX_PIXELS):
                raise V2Error("invalid_media_type", "The image dimensions are out of range.")
            # A truncated file still passes the header check, so decode once before spending a quota slot.
            image.load()
    except _DECODE_ERRORS as exc:
        raise V2Error("invalid_media_type", "The image could not be decoded.") from exc
    return mime, width, height


class MaterialLibrary:
    """Uploads Markdown images as platform materials and caches their references."""

    def __init__(self, identity, http, state, pool, *, guard=lambda: None, transfer=None,
                 capacity=MAX_SNIPPETS, uploads=4, clock=time.monotonic):
        self.identity, self.http, self.state, self.pool = identity, http, state, pool
        self.guard = guard
        self.transfer = transfer or UploadTransfer(pool)
        self.capacity, self.clock = capacity, clock
        self.slots = asyncio.Semaphore(uploads)
        self.cache, self.locks = {}, {}
        self.closed = False

    def check(self):
        self.guard()
        if self.closed:
            raise V2Error("service_stopped", "Material uploads are stopped.", status=503)
        self.http.check()

    async def snippet(self, value, *, alt="image"):
        """Return one Markdown image snippet that renders in groups and direct messages."""
        self.check()
        value.validate()
        if value.kind != "image":
            raise unsupported("Only images can be inlined into Markdown.")
        data = await self._encoded(value.value)
        mime, width, height = probe(data)
        key = hashlib.sha256(data).hexdigest()
        url = self._cached(key)
        if url is None:
            # One upload per image even when several sends race; the lock closes the cache gap.
            lock = self.locks.setdefault(key, asyncio.Lock())
            async with lock:
                url = self._cached(key)
                if url is None:
                    async with self.slots:
                        url, expires = await self._reference(data, mime, key)
                    self._remember(key, url, expires)
        return f"![{_label(alt)} #{width}px #{height}px]({url})"

    def _cached(self, key):
        entry = self.cache.get(key)
        if entry is None:
            return None
        url, expires = entry
        if self.clock() >= expires:
            # A deleted or expired material must be uploaded again rather than referenced blind.
            self.cache.pop(key, None)
            return None
        return url

    def _remember(self, key, url, expires):
        if len(self.cache) >= self.capacity:
            oldest = next(iter(self.cache))
            self.cache.pop(oldest)
            self.locks.pop(oldest, None)
        self.cache[key] = (url, min(expires, self.clock() + 86_400))
    async def _encoded(self, source):
        """Read one bounded image payload; only this path downloads an external URL."""
        if isinstance(source, (bytes, bytearray, memoryview)):
            return bytes(source)
        if isinstance(source, str) and source.lower().startswith(("http:", "https:")):
            return await self._download(media_url(source))
        blob = await self.pool.load(source, max_bytes=MAX_BYTES)
        try:
            return blob.read(0, blob.size)
        finally:
            blob.close()

    async def _download(self, url):
        import aiohttp
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=30)) as response:
                    if response.status != 200:
                        raise V2Error("media_download_failed", "The image URL did not return a usable response.", status=502)
                    chunks, total = [], 0
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        total += len(chunk)
                        if total > MAX_BYTES:
                            raise V2Error("invalid_file_size", "Platform images must be 1..10485760 bytes.")
                        chunks.append(chunk)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise V2Error("media_download_failed", "The image URL could not be read.", status=502) from exc
        return b"".join(chunks)

    async def _reference(self, data, mime, key):
        """Reuse an upload from an earlier process, otherwise prepare, PUT and complete one."""
        name = f"md-{key[:32]}{MIME_SUFFIXES[mime]}"
        existing = await self._find(name)
        if existing is not None:
            return existing, self.clock() + 86_400
        md5, sha1 = hashlib.md5(data).hexdigest(), hashlib.sha1(data).hexdigest()
        prepared = await self._call("POST", "/v2/media-images/prepare", kind="media_image_prepare", reduce=_reduce_prepare,
                                    body={"file_name": name, "file_size": len(data), "content_type": mime,
                                          "md5": md5, "sha1": sha1})
        upload_id = _text(prepared.get("upload_id"), "upload_id")
        target = media_url(prepared.get("presigned_url"), upload=True)
        blob = await self.pool.load(data, max_bytes=MAX_BYTES)
        try:
            # COS rejects the upload when the PUT type differs from the prepared content_type.
            await self.transfer.put(target, blob=blob, request_seconds=120, content_type=mime)
        finally:
            blob.close()
        done = await self._call("POST", "/v2/media-images/complete", kind="media_image_complete", reduce=_reduce_complete,
                                body={"upload_id": upload_id, "md5": md5})
        ttl = done.get("ttl")
        return done["url"], self.clock() + (ttl if type(ttl) is int and ttl > 0 else 86_400)

    async def _find(self, name):
        """Find the same deterministic upload left by an earlier process so restarts do not spend quota twice."""
        cursor = None
        for _ in range(MAX_PAGES):
            try:
                listing = await self._call("GET", "/v2/media-images", kind="media_image_list", reduce=_reduce_list,
                                           body=None, params={"cursor": cursor} if cursor else None)
            except V2Error as exc:
                # A failed listing only costs one extra upload, so it must not block the send.
                logger.debug("Material image listing unavailable: %s", exc.code)
                return None
            for image in listing.get("images") or ():
                if image.get("file_name") == name and isinstance(image.get("url"), str):
                    return image["url"]
            cursor = listing.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                return None
        return None

    async def _call(self, method, path, *, kind, body, reduce, params=None):
        spec = RequestSpec(self.identity.robot.environment, method, path, params=params, json_body=body)
        captured = []

        def validate(data):
            captured.append(data)
            return reduce(data)

        # Every attempt carries its own operation ID: a retained record must never answer a fresh request.
        try:
            await self.state.execute(self.http, spec, op_id=uuid4().hex, kind=kind, validate=validate, before_send=self.check)
        except V2Error as exc:
            if exc.business_code == 40035007:
                raise V2Error("material_quota_exhausted", "The material image quota (100) is full; delete unused images first.",
                              status=429, business_code=exc.business_code, trace_id=exc.trace_id,
                              http_status=exc.http_status, phase=exc.phase, operation_id=exc.operation_id) from None
            raise
        if not captured:
            raise V2Error("operation_result_not_retained", "The material response is not safely reconstructible; do not replay.",
                          status=410)
        return captured[0]


def _reduce_prepare(data):
    if not isinstance(data, dict) or not isinstance(data.get("upload_id"), str) or not data["upload_id"]:
        raise V2Error("invalid_upload_response", "QQ returned no usable media image upload task.",
                      phase="result_unknown", status=502)
    media_url(data.get("presigned_url"), upload=True)
    return {"upload_id": data["upload_id"]}  # The presigned URL is transient and never persisted.


def _reduce_complete(data):
    if (not isinstance(data, dict) or not isinstance(data.get("url"), str) or not data["url"].startswith("qqbot-media://")
            or type(data.get("ttl")) is not int or data["ttl"] < 0):
        raise V2Error("invalid_upload_response", "QQ returned no usable material reference.",
                      phase="result_unknown", status=502)
    image_id = data.get("image_id")
    return {"url": data["url"], "ttl": data["ttl"],
            "image_id": image_id if isinstance(image_id, str) else None}


def _reduce_list(data):
    if not isinstance(data, dict) or not isinstance(data.get("images"), list):
        raise V2Error("invalid_media_response", "QQ returned no usable material list.",
                      phase="result_unknown", status=502)
    images = [{"file_name": image.get("file_name"), "url": image.get("url")}
              for image in data["images"] if isinstance(image, dict)]
    cursor = data.get("next_cursor")
    return {"images": images, "next_cursor": cursor if isinstance(cursor, str) else None}


def _label(value):
    text = "".join(c for c in str(value or "image") if c not in "[]\r\n").strip()
    return (text or "image")[:32]


def _text(value, field):
    if not isinstance(value, str) or not value or len(value) > 16384:
        raise V2Error("invalid_media_response", f"QQ did not return a usable {field}.",
                      phase="result_unknown", status=502)
    return value
