from types import SimpleNamespace

import pytest
from qq_v2_sdk import V2Error

from v2.client import ClientState, V2Client
from v2.extensions.state import ExtensionStore
from v2.messaging.outbound import SendingCore
from v2.messaging.store import MessageStore
from v2.models import InstanceKey, RobotKey


@pytest.fixture
async def native(tmp_path):
    identity = InstanceKey("platform", RobotKey("app"))
    clock = [10000.0]
    store = MessageStore(tmp_path / "messages.sqlite3", clock=lambda: clock[0])
    extension = ExtensionStore(store)
    calls = []
    failure = []
    class HTTP:
        def __init__(self):
            self.identity = identity
        def check(self):
            return None
        async def request(self, spec, *, before_send=None):
            url = spec.url
            if before_send is not None:
                before_send()
            calls.append((spec.method, url, spec.json_body, spec.multipart))
            if failure:
                raise failure.pop(0)
            if url.endswith("/upload_prepare"):
                data = {"upload_id": "task-001", "block_size": "2", "parts": [
                    {"index": 1, "block_size": "2", "presigned_url": "https://upload.test/part?sig=private"}],
                    "upload_config": {"concurrency": 1}}
            elif url.endswith("/files"):
                data = {"file_info": "sensitive-file-info", "ttl": 300,
                        "raw_url": "https://download.test/private?token=secret"}
                if spec.json_body["srv_send_msg"]:
                    data["id"] = "native-sent"
            elif url.endswith("/dms"):
                data = {"guild_id": "DM-1", "channel_id": "channel", "create_time": "001", "extra": True}
            elif spec.method in ("DELETE", "PATCH") or url.endswith("/upload_part_finish"):
                data = {}
            else:
                data = {"id": "native-sent", "timestamp": "2026-09-28T08:00:00+08:00", "extra": {"field": 0}}
                if url.endswith("/stream_messages"):
                    data["id"] = "stream-001"
            return SimpleNamespace(data=data, status=200, trace_id="fixture-trace")
    http = HTTP()
    sender = SendingCore(identity, http, store, is_online=lambda: True, ws_online=lambda: True)
    policy = {"panel_writes": True}
    class Management:
        def check(self, *, panel=False):
            http.check()
            if panel and not policy["panel_writes"]:
                raise V2Error("panel_writes_disabled", "fixture", status=403)
    state = ClientState(identity)
    state.http, state.sender, state.extension_state, state.management = http, sender, extension, Management()
    client = V2Client(identity, state=state)
    try:
        yield SimpleNamespace(client=client, calls=calls, failure=failure, store=store, extension=extension,
                              policy=policy, clock=clock, http=http)
    finally:
        await sender.close()
        await extension.close()
        store.close()
