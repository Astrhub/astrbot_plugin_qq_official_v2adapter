from types import SimpleNamespace

import pytest
import qq_v2_sdk
from aiohttp import web
from qq_v2_sdk.identifiers import text_id as sdk_text_id
from qq_v2_sdk.media_types import FilePart as SdkFilePart
from qq_v2_sdk.protocol import RobotKey as SdkRobotKey
from qq_v2_sdk.transport.http import HTTPTransport as SdkHTTPTransport
from test_transport_http import MappedSession, upstream

from v2.connection_config import receiver_conflict
from v2.errors import V2Error
from v2.media.io import BlobPool
from v2.media.types import FilePart as MediaFilePart
from v2.messaging.outbound import _owned_file_part
from v2.models import InstanceKey, RobotKey, text_id
from v2.protocol import RequestSpec


def test_robot_key_and_text_id_are_the_sdk_implementations():
    assert RobotKey is qq_v2_sdk.RobotKey is SdkRobotKey
    assert text_id is qq_v2_sdk.identifiers.text_id is sdk_text_id


def test_robot_key_shares_identity_budget_key_and_isolates_robots(config):
    first = InstanceKey.from_config({**config, "id": "first"})
    second = InstanceKey.from_config({**config, "id": "second", "environment": "sandbox"})
    assert first.robot == second.robot == SdkRobotKey(config["appid"], "production")
    assert hash(first.robot) == hash(second.robot)
    assert {first.robot: "budget"}[SdkRobotKey(config["appid"], "production")] == "budget"

    sandbox = SdkRobotKey(config["appid"], "sandbox")
    other = SdkRobotKey("other-app", "production")
    assert sandbox != first.robot and other != first.robot
    assert len({first.robot, sandbox, other}) == 3
    assert {first.robot: "production", sandbox: "sandbox", other: "other"}[sandbox] == "sandbox"


def test_robot_key_and_text_id_reject_invalid_values():
    with pytest.raises(V2Error) as environment:
        RobotKey("a", "bad-env")
    assert environment.value.code == "invalid_environment"

    for value in ("", "x" * 513, "a\n"):
        with pytest.raises(V2Error) as invalid:
            text_id(value)
        assert invalid.value.code == "invalid_id"


def test_shards_of_one_robot_share_the_same_budget_key(config):
    left = InstanceKey.from_config({**config, "id": "left", "shard": [0, 2], "shard_mode": "manual"})
    right = InstanceKey.from_config({**config, "id": "right", "shard": [1, 2], "shard_mode": "manual"})
    assert left.robot == right.robot
    assert not receiver_conflict(left, right)
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "left"}))
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "same-shard", "shard": [0, 2], "shard_mode": "manual"}))
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "other-count", "shard": [0, 3], "shard_mode": "manual"}))
    assert not receiver_conflict(left, InstanceKey("other", RobotKey("other-app", "production"), shard=(0, 2), shard_mode="manual"))


def test_file_part_is_the_sdk_class():
    assert MediaFilePart is qq_v2_sdk.FilePart is SdkFilePart


async def test_http_transport_receives_sdk_file_part_and_rejects_stale_blobs(config, tmp_path):
    uploads, calls = [], []

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "sdk-fixture-token", "expires_in": 7200})
        calls.append(request.path)
        if request.path == "/upload":
            form = await request.post()
            uploads.append((form["value"], form["file"].file.read(), form["file"].filename))
            return web.json_response({"ok": True, "id": "m1"})
        return web.json_response({"id": "m1"})

    pool = BlobPool(tmp_path / "spool")
    blob = pool.create(maximum=1024)
    blob.append(b"fixture-media-bytes")
    prepared = SimpleNamespace(blob=blob, input=SimpleNamespace(name="file.bin"), closed=False)
    async with upstream(handler) as base:
        http = SdkHTTPTransport(InstanceKey.from_config(config), config["secret"], session_factory=lambda: MappedSession(base))
        try:
            part = _owned_file_part(prepared, lambda: None)
            assert isinstance(part, MediaFilePart)
            response = await http.request(RequestSpec("production", "POST", "/upload", multipart={"value": "x", "file": part}))
            assert response.data == {"ok": True, "id": "m1"}
            assert uploads == [("x", b"fixture-media-bytes", "file.bin")]

            blob.close()
            stale = _owned_file_part(prepared, lambda: None)
            before = list(calls)
            with pytest.raises(V2Error) as rejected:
                await http.request(RequestSpec("production", "POST", "/upload", multipart={"value": "y", "file": stale}))
            assert rejected.value.code == "invalid_media_handle"
            assert calls == before and len(uploads) == 1

            live = pool.create(maximum=1024)
            live.append(b"second")
            live_prepared = SimpleNamespace(blob=live, input=SimpleNamespace(name="second.bin"), closed=False)
            live_part = _owned_file_part(live_prepared, lambda: None)
            live_part.check()
            pool.blobs.pop(live.handle)
            with pytest.raises(V2Error) as removed:
                live_part.check()
            assert removed.value.code == "invalid_media_handle"
            live.close()
        finally:
            await http.close()
            pool.close()
