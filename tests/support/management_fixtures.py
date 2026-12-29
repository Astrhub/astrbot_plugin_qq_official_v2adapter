from types import SimpleNamespace

import pytest
from aiohttp import web
from qq_v2_sdk.transport.http import HTTPTransport
from support.payloads import NOW
from transport_assembly import MappedSession, upstream

from v2.extensions.state import ExtensionStore
from v2.messaging.store import MessageStore
from v2.models import InstanceKey


@pytest.fixture
async def management(config, tmp_path):
    from v2.extensions.management import Management
    identity = InstanceKey.from_config(config)
    clock, calls, modes = [NOW], [], []
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    state = ExtensionStore(store)
    async def handle(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "management-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot management-fixture"
        if request.method == "DELETE" and "/messages/" in request.path:
            calls.append((request.method, request.path, dict(request.query), None))
            if modes and modes[0] == "delete_unknown":
                return web.json_response({"code": 50000}, status=500)
            return web.Response(status=204)
        body = await request.json() if request.can_read_body else None
        calls.append((request.method, request.path, dict(request.query), body))
        if modes and modes[0] == "denied":
            return web.json_response({"code": 11253})
        if modes and modes[0] == "admin_denied" and not request.path.endswith("bot_state"):
            return web.json_response({"code": 11282})
        if request.path.endswith("bot_state"):
            return web.json_response({"member_openid": "real-bot", "member_role": "admin", "allow_proactive_msg": False})
        if request.path.endswith("restrict_chat_setting"):
            return web.json_response({"members": [{"member_openid": "u", "mute_expire_at": "2027-01-15T09:00:00+08:00"}], "global_rule": {"mode": "none"}} if request.method == "GET" else {})
        if request.path.endswith("batch_remove_members"):
            return web.json_response({} if modes and modes[0] == "malformed" else {"remove_members_result": "success"})
        if "/approval_join_request/" in request.path:
            return web.json_response({})
        if request.path.endswith("join_request_list"):
            return web.json_response({"list": [{"member_openid": "u", "join_request_id": "actual-request", "apply_at": "2027-01-15T08:00:00+08:00", "apply_source": "self_apply"}], "next_cursor": ""})
        if request.path.endswith("members") and request.path.startswith("/v2"):
            cursor = request.query.get("cursor", "")
            return web.json_response({"members": [{"member_openid": "u" if not cursor else "v", "username": "same name", "member_role": "member", "bot": False}],
                                      "next_cursor": "repeat" if modes and modes[0] == "cycle" else "opaque &+" if not cursor else ""})
        if "/members/" in request.path:
            return web.json_response({"member_openid": "u", "username": "actual name", "member_role": "member", "bot": False})
        if request.path == "/v2/generate_url_link":
            return web.json_response({"data": {"url": "https://qun.qq.com/qunpro/robot/qunshare?robot_appid=real"}})
        if request.path == "/users/@me":
            return web.json_response({"id": "actual-bot-id", "username": "actual-bot-name", "bot": True})
        if request.path.endswith("/info"):
            return web.json_response({"group_openid": "g", "group_name": "actual-group", "group_member_num": 2,
                                      "owner_openid": "owner-openid", "owner_union_openid": "owner-union"})
        raise AssertionError(request.path)
    async with upstream(handle) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        service = Management(identity, http, state, store)
        try:
            yield SimpleNamespace(service=service, calls=calls, modes=modes, clock=clock, store=store, state=state, http=http)
        finally:
            await service.close()
            await state.close()
            await http.close()
            store.close()
