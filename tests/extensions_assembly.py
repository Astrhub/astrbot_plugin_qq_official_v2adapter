"""P4 through the real Dashboard, host event bus and transport fixtures."""
import asyncio
import time
from datetime import UTC, datetime

from aiohttp import web
from support.interaction_fixtures import interaction
from support.media_fixtures import PNG
from support.payloads import chat_payload
from transport_assembly import MappedSession, signed


class ExtensionProbe:
    def __init__(self):
        self.acks, self.streams, self.puts, self.uploads = [], [], [], []

    async def handle(self, request):
        if request.path == "/part/assembly":
            assert "Authorization" not in request.headers and "X-Union-Appid" not in request.headers
            self.puts.append(await request.read())
            return web.Response(status=200)
        if request.path.startswith("/interactions/"):
            assert request.method == "PUT" and request.headers["Authorization"].startswith("QQBot ")
            assert await request.json() == {"code": 0}
            self.acks.append(request.path)
            return web.Response(status=204)
        if request.path == "/v2/users/user-one/stream_messages":
            self.streams.append(await request.json())
            return web.json_response({"id": "assembly-stream-id", "remain_msg_len": 0, "ext_info": {"ref_idx": "REFIDX_stream"}})
        if request.path.endswith(("/upload_prepare", "/upload_part_finish", "/files")):
            assert request.headers["X-Union-Appid"] == "new-fixture-app"
            data = await request.json()
            self.uploads.append((request.path, data))
            if request.path.endswith("upload_prepare"):
                return web.json_response({"upload_id": "assembly-upload", "block_size": str(len(PNG)), "parts": [{"index": 0, "block_size": str(len(PNG)), "presigned_url": "https://cos.test/part/assembly?sign=fixture-private"}]})
            if request.path.endswith("upload_part_finish"):
                return web.Response(status=204)
            assert data["srv_send_msg"] is False and data["upload_id"] == "assembly-upload"
            return web.json_response({"file_info": "assembly-file", "ttl": 60})
        return None


async def extension_roundtrip(lifecycle, client, headers, owner, instance, callback, base, replies, completed, probe, previous_event, monkeypatch):
    prefix = "/api/v1/plugins/extensions/astrbot_plugin_qq_official_v2adapter"
    boot = (await client.get(prefix + "/bootstrap", headers=headers)).json()
    view = (await client.get(prefix + "/config", params={"platform_id": instance.identity.platform_id}, headers=headers)).json()
    common = {"platform_id": instance.identity.platform_id, "fingerprint": view["fingerprint"], "csrf": boot["csrf"], "scene": "group"}
    options = {"keyboard_enabled": True, "keyboard_execute": True, "typing_enabled": True}
    saved = await client.post(prefix + "/config/mutate", headers=headers, json={**common, "revision": view["revision"], "operation": "save", "patch": {"extensions": options}})
    assert saved.status_code == 200, saved.text
    applied = await client.post(prefix + "/config/mutate", headers=headers, json={**common, "revision": saved.json()["revision"], "operation": "apply", "confirm": True})
    assert applied.status_code == 200, applied.text
    assert applied.json()["applied"]["extensions"]["keyboard_enabled"]
    instance.ack_http._factory = lambda: MappedSession(base)

    async def receive(payload, *, pipeline=True):
        req = signed(payload, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
        res = await client.post(callback, content=req.raw, headers=dict(req.headers))
        assert res.status_code == 200
        body = await asyncio.wait_for(replies.get(), 5)
        event = await asyncio.wait_for(completed.get(), 5) if pipeline else None
        if not pipeline:
            await asyncio.wait_for(asyncio.gather(*tuple(instance.extensions.tasks)), 5)
        return body, event


    body, event = await receive(chat_payload(message_id="assembly-keyboard", timestamp=time.time(), text="/v2menu kb home 0"))
    assert body["msg_type"] == 2 and "keyboard" in body
    rows = body["keyboard"]["content"]["rows"]
    assert 1 <= len(rows) <= 5 and all(1 <= len(row["buttons"]) <= 5 for row in rows)
    portable = [button for row in rows for button in row["buttons"] if button["action"]["type"] == 1]
    assert portable and all(button["action"]["permission"] == {"type": 2} for button in portable)
    before = [tuple(r) for r in owner.messages.db.execute("SELECT * FROM identities")]
    cfg = {"appid": "new-fixture-app"}
    frame = interaction(cfg, token=portable[0]["action"]["data"], event_id="assembly-outer", interaction_id="assembly-inner")
    frame["d"]["timestamp"] = datetime.now(UTC).isoformat()
    body, _ = await receive(frame, pipeline=False)
    settled = await asyncio.wait_for(completed.get(), 5)
    assert settled.get_extra("qq_source_kind") == "interaction_button"
    assert probe.acks == ["/interactions/assembly-inner"]
    assert body["event_id"] == "assembly-outer" and "msg_id" not in body and "keyboard" in body
    assert before == [tuple(r) for r in owner.messages.db.execute("SELECT * FROM identities")]
    assert instance.extensions.records()[0]["business"] == "navigation_sent"
    req = signed(frame, appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
    assert (await client.post(callback, content=req.raw, headers=dict(req.headers))).status_code == 200
    assert probe.acks == ["/interactions/assembly-inner"] and replies.empty()
    # Coverage moved: extensions_assembly::extension_roundtrip detail/stream/media matrix -> test_button_callbacks.py, test_extension_dispatch.py, test_streaming.py and test_media_upload.py; the real host keyboard click smoke remains above.
