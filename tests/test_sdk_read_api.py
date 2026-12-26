"""Native read bridge guards, host overrides, and owned-view wire boundaries."""

import asyncio
from types import SimpleNamespace

import pytest
from aiohttp import web
from qq_v2_sdk import RequestSpec, V2Error
from transport_assembly import MappedSession, upstream

from v2.client import ClientState, V2Client
from v2.models import InstanceKey, RobotKey

pytest_plugins = ("test_lifecycle", "test_messaging_delivery")


@pytest.fixture
def client():
    identity = InstanceKey("instance", RobotKey("app"))
    return V2Client(identity, state=ClientState(identity))


async def test_native_read_bridge_keeps_announces_override_and_propagates_errors(client):
    with pytest.raises(V2Error) as unattached:
        await client.qq.me()
    assert unattached.value.code == "transport_not_ready"

    captured = []
    payload = {"announces": [{"content": "a"}], "next_cursor": "next&1", "official_extra": {"zero": 0}}

    async def request(spec, before_send=None):
        if before_send is not None:
            before_send()
        captured.append((spec.method, spec.url, spec.json_body))
        return SimpleNamespace(data=payload)

    client._state.http = SimpleNamespace(request=request)
    assert await client.qq.get_group_announces("g/1", "c&+", 4) is payload
    assert captured == [("GET", "https://api.bot.qq.com/v2/groups/g%2F1/announces?cursor=c%26%2B&limit=4", None)]
    with pytest.raises(V2Error) as bad_limit:
        await client.qq.get_group_announces("g/1", "", 0)
    assert bad_limit.value.code == "invalid_limit" and len(captured) == 1

    for status, code, phase in (
        (400, "qq_api_error", "rejected"),
        (429, "qq_rate_limited", "rejected"),
        (502, "qq_api_error", "result_unknown"),
    ):
        calls = []

        class HTTP:
            async def request(self, spec, *, before_send=None):
                if before_send is not None:
                    before_send()
                calls.append((spec.method, spec.url))
                raise V2Error(code, "fixture", status=status, business_code=11253 if status == 400 else None,
                              phase=phase, http_status=status)

        client._state.http = HTTP()
        with pytest.raises(V2Error) as err:
            await client.qq.get_guild("g")
        assert (err.value.code, err.value.phase) == (code, phase)
        assert calls == [("GET", "https://api.bot.qq.com/guilds/g")]

    class CancelHTTP:
        async def request(self, spec, *, before_send=None):
            if before_send is not None:
                before_send()
            raise asyncio.CancelledError

    client._state.http = CancelHTTP()
    with pytest.raises(asyncio.CancelledError):
        await client.qq.get_guild_member("g", "u")


@pytest.fixture
async def read_wire(receiver):
    owner, instance = receiver
    calls = []
    token_entered, token_release = asyncio.Event(), asyncio.Event()
    business_entered, business_release = asyncio.Event(), asyncio.Event()
    token_blocked, business_blocked, retry = [False], [False], [False]

    async def handler(request):
        if request.path == "/app/getAppAccessToken":
            if token_blocked[0]:
                token_entered.set()
                await token_release.wait()
            return web.json_response({"access_token": "read-fixture", "expires_in": 7200})
        calls.append((request.method, request.path, dict(request.query)))
        assert request.headers["Authorization"] == "QQBot read-fixture"
        if business_blocked[0]:
            business_entered.set()
            await business_release.wait()
        if retry[0] and len(calls) == 1:
            return web.json_response({"code": 50000000}, status=500, headers={"Retry-After": "1"})
        if request.method == "HEAD":
            return web.Response(status=204)
        if request.path == "/v2/groups/g/members/u":
            return web.json_response({"member_openid": "u", "username": "Official", "member_role": "member", "bot": False})
        if request.path == "/v2/groups/g/members":
            if request.query.get("cursor", "") == "":
                return web.json_response({"members": [{"member_openid": "u", "username": "Official",
                                                       "member_role": "member", "bot": False}], "next_cursor": "opaque&1"})
            assert request.query.get("cursor") == "opaque&1"
            return web.json_response({"members": [{"member_openid": "v", "username": "Second",
                                                   "member_role": "member", "bot": False}], "next_cursor": ""})
        if request.path == "/v2/groups/g/info":
            return web.json_response({"group_openid": "g", "group_name": "Actual", "group_member_num": 2})
        if request.path == "/guilds/g":
            return web.json_response({"id": "g", "name": "Guild"})
        assert request.path == "/users/@me"
        return web.json_response({"id": "bot", "username": "Actual"})

    async with upstream(handler) as base:
        instance.http._factory = lambda: MappedSession(base)
        try:
            yield SimpleNamespace(owner=owner, instance=instance, calls=calls, token_blocked=token_blocked,
                token_entered=token_entered, token_release=token_release, business_blocked=business_blocked,
                business_entered=business_entered, business_release=business_release, retry=retry)
        finally:
            token_release.set()
            business_release.set()
            await instance.http.close()


def named_read(view, entry, environment):
    if entry == "mixin":
        return view.me()
    if entry == "member":
        return view.get_group_member_info("g", "u")
    if entry == "page":
        return view.get_group_member_list("g")
    if entry == "iterate":
        async def collect():
            return [row async for row in view.iter_group_members("g")]
        return collect()
    if entry == "group":
        return view.get_group_info("g")
    if entry == "management":
        return view.group_info("g")
    if entry == "management_member":
        return view.group_member("g", "u")
    if entry == "management_members":
        return view.group_members("g")
    if entry == "guild":
        return view.guild_info("g")
    if entry == "request_get":
        return view.request(RequestSpec(environment, "GET", "/users/@me"))
    assert entry == "request_head"
    return view.request(RequestSpec(environment, "HEAD", "/users/@me"))


@pytest.mark.parametrize("entry", ["mixin", "member", "iterate", "management", "request_get", "request_head"])
async def test_revoked_native_read_waiting_for_token_never_starts_business_wire(read_wire, entry):
    p = read_wire
    p.token_blocked[0] = True
    owner = object()
    view = p.instance.client.qq.with_options(owner=owner)
    pending = asyncio.create_task(named_read(view, entry, p.instance.identity.robot.environment))
    try:
        await asyncio.wait_for(p.token_entered.wait(), 2)
        await p.owner.catalog_unloaded(SimpleNamespace(star_cls=owner))
        p.token_release.set()
        with pytest.raises(RuntimeError) as invalid:
            await pending
        assert invalid.value.code == "stale_owner"
        assert p.calls == []
    finally:
        p.token_release.set()
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_native_read_owned_and_unowned_wire_and_pagination(read_wire):
    p = read_wire
    env = p.instance.identity.robot.environment
    for entry, path, method in (
        ("mixin", "/users/@me", "GET"),
        ("member", "/v2/groups/g/members/u", "GET"),
        ("page", "/v2/groups/g/members", "GET"),
        ("group", "/v2/groups/g/info", "GET"),
        ("management", "/v2/groups/g/info", "GET"),
        ("management_member", "/v2/groups/g/members/u", "GET"),
        ("guild", "/guilds/g", "GET"),
        ("request_get", "/users/@me", "GET"),
        ("request_head", "/users/@me", "HEAD"),
    ):
        for kind in ("owned", "unowned"):
            p.calls.clear()
            view = p.instance.client.qq.with_options(owner=object()) if kind == "owned" else p.instance.client.qq
            result = await named_read(view, entry, env)
            assert p.calls == [(method, path, {"cursor": ""} if entry == "page" else {})]
            if entry in {"request_get", "request_head"}:
                assert result.status == (204 if method == "HEAD" else 200)
            elif entry == "page":
                assert result["next_cursor"] == "opaque&1"
            else:
                assert result is not None

    for entry in ("iterate", "management_members"):
        p.calls.clear()
        view = p.instance.client.qq.with_options(owner=object())
        result = await named_read(view, entry, env)
        assert [row["member_openid"] for row in result] == ["u", "v"]
        assert p.calls == [("GET", "/v2/groups/g/members", {"cursor": ""}),
                           ("GET", "/v2/groups/g/members", {"cursor": "opaque&1"})]


async def test_revoked_owner_after_first_page_or_during_retry_and_raw_read_guards(read_wire):
    p = read_wire
    env = p.instance.identity.robot.environment

    view = p.instance.client.qq.with_options(owner=object())
    with pytest.raises(RuntimeError) as denied:
        await view.request(RequestSpec(env, "POST", "/v2/groups/g/messages", json_body={"content": "x"}))
    assert denied.value.code == "unsupported" and not p.calls

    p.business_blocked[0] = True
    owner = object()
    task = asyncio.create_task(named_read(p.instance.client.qq.with_options(owner=owner), "iterate", env))
    try:
        await asyncio.wait_for(p.business_entered.wait(), 2)
        assert p.calls == [("GET", "/v2/groups/g/members", {"cursor": ""})]
        await p.owner.catalog_unloaded(SimpleNamespace(star_cls=owner))
        p.business_release.set()
        with pytest.raises(RuntimeError) as invalid:
            await task
        assert invalid.value.code == "stale_owner"
        assert p.calls == [("GET", "/v2/groups/g/members", {"cursor": ""})]
    finally:
        p.business_blocked[0] = False
        p.business_release.set()

    p.calls.clear()
    p.business_entered.clear()
    p.business_release.clear()
    p.business_blocked[0] = True
    owner2 = object()
    raw_task = asyncio.create_task(p.instance.client.qq.with_options(owner=owner2).request(RequestSpec(env, "GET", "/users/@me")))
    try:
        await asyncio.wait_for(p.business_entered.wait(), 2)
        await p.owner.catalog_unloaded(SimpleNamespace(star_cls=owner2))
        p.business_release.set()
        with pytest.raises(RuntimeError) as invalid:
            await raw_task
        assert invalid.value.code == "stale_owner"
        assert p.calls == [("GET", "/users/@me", {})]
    finally:
        p.business_blocked[0] = False
        p.business_release.set()

    p.calls.clear()
    p.retry[0] = True
    waiting, release = asyncio.Event(), asyncio.Event()

    async def pause(_delay):
        waiting.set()
        await release.wait()

    p.instance.http.sleep = pause
    owner3 = object()
    retry_task = asyncio.create_task(p.instance.client.qq.with_options(owner=owner3).me())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        assert p.calls == [("GET", "/users/@me", {})]
        await p.owner.catalog_unloaded(SimpleNamespace(star_cls=owner3))
        release.set()
        with pytest.raises(RuntimeError) as invalid:
            await retry_task
        assert invalid.value.code == "stale_owner" and p.calls == [("GET", "/users/@me", {})]
    finally:
        release.set()
