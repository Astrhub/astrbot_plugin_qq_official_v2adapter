import base64
import copy
import hashlib
import hmac
import json
from types import SimpleNamespace

import pytest
from aiohttp import web
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from support.host_harness import HostConfig
from v2.connections import Connections


@pytest.fixture
def owner(config, tmp_path):
    cfg = HostConfig(tmp_path / "host.json", config)
    manager = SimpleNamespace(calls=[])
    async def reload(value):
        manager.calls.append(copy.deepcopy(value))
    manager.reload = reload
    value = SimpleNamespace(context=SimpleNamespace(get_config=lambda: cfg, platform_manager=manager),
        stopping=False, config={}, instances=set(), control=SimpleNamespace(fingerprint=lambda value:
            hmac.new(b"fixture-hmac", json.dumps(value, sort_keys=True).encode(), hashlib.sha256).hexdigest()))
    value.connections = Connections(value)
    return value


class Portal:
    def __init__(self, *, bad_cipher=False, status=2, bad_token=False, redirect=False):
        self.key = None
        self.calls = []
        self.bad_cipher, self.status, self.bad_token, self.redirect = bad_cipher, status, bad_token, redirect

    async def handle(self, request):
        self.calls.append(request.path)
        data = await request.json()
        if self.redirect:
            return web.Response(status=302, headers={"Location": "https://evil.invalid/"})
        if request.path == "/lite/create_bind_task":
            self.key = base64.b64decode(data["key"], validate=True)
            assert len(self.key) == 32
            result = {"task_id": "fixture-portal-task"}
        elif request.path == "/lite/poll_bind_result":
            assert data["task_id"] == "fixture-portal-task"
            nonce = b"123456789012"
            cipher = nonce + AESGCM(self.key).encrypt(nonce, b"new-fixture-secret", None)
            result = {"status": self.status, "bot_appid": "new-fixture-app", "user_openid": "not-a-chat-observation",
                      "bot_encrypt_secret": "broken" if self.bad_cipher else base64.b64encode(cipher).decode()}
        elif request.path == "/app/getAppAccessToken":
            assert data == {"appId": "new-fixture-app", "clientSecret": "new-fixture-secret"}
            if self.bad_token:
                return web.json_response({"code": 100016})
            return web.json_response({"access_token": "fixture-validated-token", "expires_in": 7200})
        else:
            raise AssertionError("Unexpected upstream action")
        return web.json_response({"retcode": 0, "data": result})
