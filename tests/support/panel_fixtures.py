import asyncio
import copy
from types import SimpleNamespace

import pytest
from aiohttp import web
from qq_v2_sdk.transport.http import HTTPTransport
from support.payloads import NOW
from support.settings_fixtures import fixtures
from transport_assembly import MappedSession, upstream

from v2.commands import collect_catalog
from v2.extensions.state import ExtensionStore
from v2.messaging.store import MessageStore
from v2.models import InstanceKey
from v2.panels import PanelService
from v2.settings import SettingsStore


@pytest.fixture
async def panel_env(config, tmp_path):
    clock = [NOW]
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    settings = SettingsStore(tmp_path / "settings")
    identity = InstanceKey.from_config(config)
    handlers, plugins, add, child_md, child = fixtures()
    calls, records, modes = [], {}, []
    async def handle(request):
        if request.path == "/app/getAppAccessToken":
            return web.json_response({"access_token": "panel-fixture", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot panel-fixture"
        body = await request.json() if request.method in {"POST", "PUT"} else dict(request.query) if request.method == "GET" else None
        calls.append((request.method, request.path, body))
        if request.method == "GET" and request.path == "/v2/panels":
            assert set(body) <= {"scope", "limit", "cursor"} and body["limit"] == "50"
            return web.json_response({"records": [r for r in records.values() if r["scope"] == body["scope"]], "is_end": True, "next_cursor": ""})
        if request.method == "GET":
            return web.json_response(records[request.path.rsplit("/", 1)[-1]])
        mode = modes.pop(0) if modes else "ok"
        if request.method == "POST":
            panel_id = "owned-" + str(sum(method == "POST" and path == "/v2/panels" for method, path, _ in calls) - 1)
            records[panel_id] = {**copy.deepcopy(body), "panel_id": panel_id, "version": 1}
            if mode == "unknown":
                return web.Response(status=500, text="unknown")
            return web.json_response({"panel_id": panel_id})
        panel_id = request.path.split("/")[-2] if request.path.endswith("/target") else request.path.rsplit("/", 1)[-1]
        if mode == "reject":
            return web.json_response({"code": 40030020})
        if request.method == "PUT" and request.path.endswith("/target"):
            field = "group_openids" if "group_openids" in body else "user_openids"
            previous = records[panel_id].get(field, [])
            records[panel_id][field] = sorted(set(previous) | set(body[field])) if body["op"] == "add" else sorted(set(previous) - set(body[field]))
            return web.Response(status=500, text="unknown") if mode == "unknown" else web.json_response({})
        if request.method == "DELETE":
            records.pop(panel_id, None)
            return web.Response(status=500, text="unknown") if mode == "unknown" else web.json_response({})
        records[panel_id]["panel"] = copy.deepcopy(body["panel"])
        records[panel_id]["version"] += 1
        if mode == "unknown":
            return web.Response(status=500, text="unknown")
        return web.json_response({"version": records[panel_id]["version"]})
    async with upstream(handle) as base:
        http = HTTPTransport(identity, config["secret"], session_factory=lambda: MappedSession(base))
        instance = SimpleNamespace(identity=identity, http=http, check_generation=lambda: None)
        extension = ExtensionStore(store)
        owner = SimpleNamespace(messages=store, store=settings, stopping=False, instances={identity.platform_id: instance},
            config={"remote_menu_sync": False}, catalog_ready=True, extension_state=extension,
            context=SimpleNamespace(get_config=lambda umo=None: {"wake_prefix": ["/"]}))
        # PanelService takes actual instance objects, as the plugin does.
        owner.instances = [instance]
        def catalog(instance, scene, target_type, targets):
            return collect_catalog({"wake_prefix": ["/"]}, scene, handlers=handlers, plugins=plugins)
        service = PanelService(owner, clock=lambda: clock[0], stability_seconds=0, catalog_provider=catalog)
        try:
            yield SimpleNamespace(clock=clock, owner=owner, instance=instance, service=service, records=records,
                calls=calls, modes=modes, handlers=handlers, plugins=plugins, add=add, child=child, settings=settings)
        finally:
            await service.close()
            await http.close()
            await extension.close()
            settings.close()
            store.close()


async def enable(env, **options):
    env.owner.config["remote_menu_sync"] = True
    plan = env.service.plan(env.instance, "group", **options)
    return await env.service.enable(env.instance, "group", plan["fingerprint"], confirm=True, **options)


async def worker_ticks(env, service=None):
    service = service or env.service
    paused, resume = asyncio.Queue(), asyncio.Queue()

    async def scheduler(delay):
        assert delay == 5
        paused.put_nowait(None)
        await resume.get()

    service.sleep = scheduler
    service.start()
    await asyncio.wait_for(paused.get(), 2)

    async def tick(seconds=120):
        env.clock[0] += seconds
        resume.put_nowait(None)
        await asyncio.wait_for(paused.get(), 2)

    return tick
