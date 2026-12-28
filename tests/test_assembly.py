"""Real host managers, dashboard dispatch and Plugin Pages in a disposable root."""

import asyncio
import importlib
import json
import sys
import time
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit
from zipfile import ZipFile

import httpx
import jwt
import pytest
from inbox_assembly import exercise_inbox_recovery
from services_assembly import (
    CONSUMERS,
    MENU_CONSUMER,
    PROVIDER,
    consumers_ready,
    install_consumers,
    install_menu_consumer,
    menu_consumer_ready,
)

from v2 import PLATFORM_TYPE, PLUGIN_NAME
from v2.connection_config import DEFAULT_INTENTS


@pytest.mark.assembly
async def test_real_astrbot_assembly(config, monkeypatch, caplog, capture_astrbot_logs, qq_reject_server, qq_portal_server):
    plugin_dir = Path("/work/data/plugins") / PLUGIN_NAME
    plugin_dir.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile("/opt/qq-v2-plugin.zip") as release:
        for service_id in ("qq-native", "qq-onebot", "qq-events", "qq-transfers", "qq-extension"):
            assert f"{PLUGIN_NAME}/contract/{service_id}/__init__.pyi" in release.namelist()
        release.extractall(plugin_dir.parent)
    install_consumers(plugin_dir.parent)
    install_menu_consumer(plugin_dir.parent)

    from astrbot.core import LogBroker, astrbot_config, db_helper, html_renderer
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle
    from astrbot.core.platform.manager import PlatformManager
    from astrbot.core.platform.register import platform_cls_map
    from astrbot.dashboard.server import AstrBotDashboard
    from transport_assembly import MappedSession

    hook_config = dict(config, id="startup-hook", type="qq_official_v2_webhook",
                       appid="new-fixture-app", secret="new-fixture-secret")
    enabled_ids = [config["id"], hook_config["id"]]
    mapped_sessions = []

    def map_qq():
        module = importlib.import_module("qq_v2_sdk.transport.http")

        def make_session(self):
            if self.identity.platform_id == hook_config["id"]:
                return MappedSession(qq_portal_server[0])
            session = MappedSession(qq_reject_server[0])
            mapped_sessions.append(session)
            return session
        monkeypatch.setattr(module.HTTPTransport, "_make_session", make_session)

    platform_loads = []
    original_load_platform = PlatformManager.load_platform

    async def tracked_load_platform(manager, platform_config):
        if platform_config["id"] in enabled_ids:
            # A real plugin reload replaces the packaged transport module.
            map_qq()
            platform_loads.append(platform_config["id"])
        return await original_load_platform(manager, platform_config)

    monkeypatch.setattr(PlatformManager, "load_platform", tracked_load_platform)
    caplog.set_level("INFO", logger="astrbot")

    # These are exclusively fresh /work test settings, not operator configuration.
    astrbot_config["platform"] = [dict(config), hook_config]
    astrbot_config["provider"] = []
    astrbot_config["dashboard"]["username"] = "fixture-admin"
    astrbot_config["dashboard"]["jwt_secret"] = "fixture-key-not-a-production-secret-0000000000"
    astrbot_config.save_config()
    lifecycle = AstrBotCoreLifecycle(LogBroker(), db_helper)
    baseline_tasks = set(asyncio.all_tasks())
    native_before = {name for name in sys.modules if name.startswith(("astrbot.core.platform.sources.qqofficial.",
                                                                     "astrbot.core.platform.sources.qqofficial_webhook."))}
    initialized = False
    try:
        await asyncio.wait_for(lifecycle.initialize(), timeout=60)
        initialized = True
        assert not lifecycle.plugin_manager.failed_plugin_dict, lifecycle.plugin_manager.failed_plugin_dict.keys()
        metadata = lifecycle.star_context.get_registered_star(PLUGIN_NAME)
        assert metadata is not None
        owner = metadata.star_cls
        assert owner and not owner.stopping
        await owner.host_ready()
        assert owner.catalog_ready and platform_loads == enabled_ids
        assert any("Loading IM platform adapter" in r.getMessage() for r in caplog.records)
        assert not any("Failed to initialize platform adapter" in r.getMessage() for r in caplog.records)
        assert not any(item["secret"] in caplog.text for item in (config, hook_config))
        from astrbot.core.provider.register import llm_tools
        assert not hasattr(owner, "group_tools")
        assert not any(tool.name.startswith("qq_v2_") for tool in llm_tools.func_list)
        from astrbot.api.star import ServiceUnavailableError
        from astrbot.core.star.star_manager import PluginDependencyError

        registry = lifecycle.star_context.service
        assert set(metadata.services) == {"qq-native", "qq-onebot", "qq-events", "qq-transfers", "qq-extension"}
        assert all(registry.probe(PROVIDER, name) for name in metadata.services)
        first_consumer, second_consumer = await consumers_ready(lifecycle)
        menu_consumer = await menu_consumer_ready(lifecycle)
        assert menu_consumer.ready.is_set()
        platform_loads.clear()
        old_native = await registry.require(PROVIDER, "qq-native", timeout=0)
        old_list = old_native.list_instances
        assert first_consumer.token and second_consumer.token and first_consumer.token != second_consumer.token
        assert PLATFORM_TYPE in platform_cls_map
        instance, startup_hook = (lifecycle.star_context.get_platform_inst(key) for key in enabled_ids)
        assert owner.instances == {instance, startup_hook}
        await asyncio.wait_for(startup_hook.ready.wait(), 5)
        assert startup_hook.state == "webhook_ready"
        # Await the host wrapper rather than guessing from import or run task creation.
        tasks = lifecycle.platform_manager._platform_tasks[instance.client_self_id]
        await asyncio.wait_for(tasks.wrapper, timeout=5)
        assert instance.status.value == "error"
        assert "QQ API rejected" in instance.last_error.message
        assert instance.failure == "qq_api_error" and instance.http.session.closed
        assert instance.runtime_status()["failure_details"]["business_code"] == 100016
        assert instance.runtime_status()["failure_details"]["http_status"] == 200
        assert qq_reject_server[1] == ["/app/getAppAccessToken"]
        assert len(mapped_sessions) == 1
        assert [(method, url) for method, url, _ in mapped_sessions[0].calls] == [
            ("POST", "https://api.bot.qq.com/app/getAppAccessToken"),
        ]
        assert not (await instance.get_client().get_status())["online"]
        native_after = {name for name in sys.modules if name.startswith(("astrbot.core.platform.sources.qqofficial.",
                                                                        "astrbot.core.platform.sources.qqofficial_webhook."))}
        assert native_after == native_before  # Dashboard itself imports native login_registration.
        assert all("qqoffice_expand" not in name for name in sys.modules)
        old_client = instance.client

        dashboard = AstrBotDashboard(lifecycle, db_helper, lifecycle.dashboard_shutdown_event)
        transport = httpx.ASGITransport(app=dashboard.asgi_app)
        secret = dashboard._jwt_secret
        username = "fixture-admin"
        def auth(**extra):
            token = jwt.encode({"username": username, "exp": int(time.time()) + 600, **extra}, secret, algorithm="HS256")
            return {"Authorization": f"Bearer {token}", "Origin": "http://testserver"}
        prefix = f"/api/v1/plugins/extensions/{PLUGIN_NAME}"
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            assert (await client.get(prefix + "/bootstrap")).status_code == 401
            assert (await client.get(prefix + "/bootstrap", headers=auth(username="other-user"))).status_code == 200
            asset_headers = auth(token_type="plugin_page_asset")
            assert (await client.get(prefix + "/bootstrap", headers=asset_headers)).status_code in (401, 403)
            assert (await client.get(prefix + "/bootstrap", headers={**auth(), "Origin": "https://evil.invalid"})).status_code == 200
            assert (await client.get(prefix + "/bootstrap", headers=auth(exp=1))).status_code in (401, 403)
            key = await dashboard.asgi_app.state.services.api_keys.create_api_key({"name": "fixture", "scopes": ["plugin"]}, created_by=username)
            response = await client.get(prefix + "/bootstrap", headers={"Authorization": "ApiKey " + key["api_key"]})
            assert response.status_code == 200
            key_headers = {"Authorization": "ApiKey " + key["api_key"]}
            key_boot = response.json()
            key_connection = (await client.get(prefix + "/connection", params={"platform_id": config["id"]}, headers=key_headers)).json()
            key_save = {"csrf": key_boot["csrf"], "platform_id": config["id"],
                        "fingerprint": key_connection["fingerprint"], "patch": {}, "confirm": True}
            key_response = await client.post(prefix + "/connection/save", json=key_save, headers=key_headers)
            assert key_response.status_code == 200, key_response.text
            headers = auth()
            config_response = await client.get("/api/config/get", headers=headers)
            assert config_response.status_code == 200
            platform_form = config_response.json()["data"]["metadata"]["platform_group"]["metadata"]["platform"]
            assert platform_form["items"]["is_sandbox"]["type"] == "bool"
            assert "onebot" not in platform_form["items"]
            logo_tokens = platform_form["logo_tokens"]
            icon = await client.get(f"/api/v1/files/tokens/{logo_tokens[PLATFORM_TYPE]}")
            webhook_icon = await client.get(f"/api/v1/files/tokens/{logo_tokens['qq_official_v2_webhook']}")
            assert icon.status_code == webhook_icon.status_code == 200
            assert icon.content == webhook_icon.content == (plugin_dir / "assets" / "qq.png").read_bytes()
            boot = (await client.get(prefix + "/bootstrap", headers=headers)).json()
            assert boot["instances"][0]["id"] == config["id"]
            view = (await client.get(prefix + "/config", params={"platform_id": config["id"]}, headers=headers)).json()
            assert "secret" not in json.dumps(view)
            await exercise_inbox_recovery(owner, instance, client, prefix, headers, boot, key["api_key"], auth)
            catalog = (await client.get(prefix + "/commands", params={"platform_id": config["id"], "scene": "group"}, headers=headers)).json()
            assert any(n["system"] for n in catalog["nodes"])
            assert not any(n["menu_entry"] for n in catalog["nodes"])
            assert catalog["panel_menu"]["id"] == "qq-v2-panel-menu"
            assert catalog["panel_menu"]["command"] == "/v2menu"
            assert all(n["id"] for n in catalog["nodes"])
            from astrbot.core.star.star_handler import star_handlers_registry
            from test_command_framework_reuse import freeze
            sid_node = next(n for n in catalog["nodes"] if n["command"] == "/sid")
            sid_handler = star_handlers_registry.get_handler_by_full_name(sid_node["id"])
            assert sid_node["binding"]
            runtime = [sid_handler, *sid_handler.event_filters]
            snapshot = [freeze(vars(obj)) for obj in runtime]
            catalog_again = (await client.get(prefix + "/commands", params={"platform_id": config["id"], "scene": "group"}, headers=headers)).json()
            assert catalog_again == catalog and snapshot == [freeze(vars(obj)) for obj in runtime]
            payload = {"platform_id": config["id"], "scene": "group", "fingerprint": view["fingerprint"],
                       "revision": view["revision"], "csrf": boot["csrf"], "patch": {"title": "fixture title"}}
            assert (await client.post(prefix + "/config/mutate", json={**payload, "csrf": "invalid", "operation": "save"}, headers=headers)).status_code == 403
            assert (await client.post(prefix + "/config/mutate", json={**payload, "platform_id": "another-bot", "operation": "save"}, headers=headers)).status_code == 404
            assert (await client.post(prefix + "/preview", json=payload, headers=headers)).status_code == 200
            assert owner.store.get(instance.identity.settings_key)["revision"] == 0
            malformed = await client.post(prefix + "/preview", json={**payload, "node": {}}, headers=headers)
            assert malformed.status_code == 400 and malformed.json()["code"] == "invalid_preview"
            expired = owner.control.csrf(username, int(time.time()) - 1)
            assert (await client.post(prefix + "/preview", json={**payload, "csrf": expired}, headers=headers)).status_code == 403
            flag_saves = []
            original_save_config = owner.config.save_config

            def tracked_save_config():
                flag_saves.append(True)
                original_save_config()

            with monkeypatch.context() as flag_patch:
                flag_patch.setattr(type(owner.config), "save_config", lambda _config: tracked_save_config())
                ignored_flags = await client.post(prefix + "/flags", json={"csrf": boot["csrf"], "revision": boot["flags_revision"],
                                                 "patch": {"not_a_flag": True}, "confirm": True}, headers=headers)
            assert ignored_flags.status_code == 200
            assert flag_saves == []
            assert "not_a_flag" not in owner.config
            assert ignored_flags.json()["revision"] == boot["flags_revision"]
            response = await client.post(prefix + "/flags", json={"csrf": boot["csrf"], "revision": boot["flags_revision"],
                                        "patch": {"remote_menu_sync": True}, "confirm": True}, headers=headers)
            assert response.status_code == 200 and owner.config["remote_menu_sync"]
            boot["flags_revision"] = response.json()["revision"]
            plan_request = {**payload, "menu_only": True}
            assert (await client.post(prefix + "/panels/plan", json=plan_request, headers={"Authorization": "ApiKey " + key["api_key"]})).status_code == 403
            assert (await client.post(prefix + "/panels/plan", json={**plan_request, "csrf": "bad"}, headers=headers)).status_code == 403
            plan_response = await client.post(prefix + "/panels/plan", json=plan_request, headers=headers)
            assert plan_response.status_code == 200 and not plan_response.json()["issues"]
            assert len(qq_reject_server[1]) == 1  # Opt-in switch and local preview do not publish.
            saved = await client.post(prefix + "/config/mutate", json={**payload, "operation": "save"}, headers=headers)
            assert saved.status_code == 200, saved.text
            assert saved.json()["revision"] == 1
            assert (await client.post(prefix + "/config/mutate", json={**payload, "operation": "save"}, headers=headers)).status_code == 409
            payload["revision"] = 1
            assert (await client.post(prefix + "/config/mutate", json={**payload, "operation": "apply"}, headers=headers)).status_code == 400
            response = await client.post(prefix + "/config/mutate", json={**payload, "operation": "apply", "confirm": True}, headers=headers)
            assert response.status_code == 200 and instance.local_settings["title"] == "fixture title"
            astrbot_config["platform"][0]["secret"] = "rotated-fixture"
            assert (await client.post(prefix + "/preview", json=payload, headers=headers)).status_code == 409
            changed_view = (await client.get(prefix + "/config", params={"platform_id": config["id"]}, headers=headers)).json()
            assert changed_view["runtime_state"] == "reload_required"
            assert instance.identity.robot.appid == config["appid"]
            assert changed_view["runtime"]["delivery_audit"]["available"]
            astrbot_config["platform"][0]["appid"] = "replacement-app"
            for endpoint in ("connection", "config"):
                rebound = (await client.get(prefix + "/" + endpoint, params={"platform_id": config["id"]}, headers=headers)).json()
                audit = rebound["runtime"]["delivery_audit"]
                assert not audit["available"] and audit["reason"] == "identity_mismatch"
                assert not audit["operations"] and not audit["debug_log"] and not audit["summary"]
                assert audit["retry_count_total"] is None
                if endpoint == "config":
                    assert rebound["extension_state"] == {"state": "not_loaded"}
            astrbot_config["platform"][0]["appid"] = config["appid"]
            astrbot_config["platform"][0]["secret"] = config["secret"]
            # Real page discovery, injected SDK, assets and traversal rejection.
            page = await client.get("/api/v1/plugins/page", params={"plugin_id": PLUGIN_NAME, "page_name": "control"}, headers=headers)
            assert page.status_code == 200 and page.json()["status"] == "ok", page.text
            # 4.29.4 serves view assets only through the signed path-token URL.
            view_path = urlsplit(page.json()["data"]["content_path"]).path
            content = await client.get(view_path, headers=headers)
            assert content.status_code == 200 and "bridge-sdk.js" in content.text
            assert "window.AstrBotPluginView" in content.text and "window.AstrBotPluginPage" in content.text
            response = await client.get(view_path + "%2E%2E/%2E%2E/main.py", headers=headers)
            assert response.status_code != 200 or "QQOfficialV2" not in response.text
            # API switch persists in the host plugin config and can be recovered there.
            response = await client.post(prefix + "/flags", json={"csrf": boot["csrf"], "revision": boot["flags_revision"],
                                  "patch": {"webui_enabled": False}, "confirm": True}, headers=headers)
            assert response.status_code == 200, response.text
            assert (await client.get(prefix + "/bootstrap", headers=headers)).status_code == 403
            owner.config["webui_enabled"] = True
            owner.config.save_config()
            old_handler = owner.control.routes[0]
            with pytest.raises(PluginDependencyError):
                await lifecycle.plugin_manager.turn_off_plugin(PLUGIN_NAME)
            await lifecycle.plugin_manager.turn_off_plugin(CONSUMERS[0])
            await lifecycle.plugin_manager.turn_off_plugin(MENU_CONSUMER)
            # Disable through the actual plugin manager; no surviving routes or platform tasks.
            await lifecycle.plugin_manager.turn_off_plugin(PLUGIN_NAME)
            assert owner.stopping and owner.store.closed and not owner.instances
            await asyncio.wait_for(second_consumer.lost.wait(), 5)
            assert not registry.probe(PROVIDER, "qq-native")
            with pytest.raises(ServiceUnavailableError):
                await old_list()
            assert PLATFORM_TYPE not in platform_cls_map
            assert instance.client_self_id not in lifecycle.platform_manager._platform_tasks
            assert startup_hook.client_self_id not in lifecycle.platform_manager._platform_tasks
            assert startup_hook.http.session.closed
            assert not any(api[0].startswith(f"/{PLUGIN_NAME}/") for api in lifecycle.star_context.registered_web_apis)
            with pytest.raises(RuntimeError) as exc:
                await old_client.get_status()
            assert exc.value.code == "stale_generation"
            assert (await old_handler()).status_code == 503
            await owner.terminate()
            await lifecycle.plugin_manager.turn_on_plugin(PLUGIN_NAME)
            assert platform_loads == enabled_ids
            previous = [lifecycle.star_context.get_platform_inst(key) for key in enabled_ids]
            await asyncio.wait_for(previous[1].ready.wait(), 5)
            platform_loads.clear()
            assert (await lifecycle.plugin_manager.reload(PLUGIN_NAME))[0]
            assert all(i.client_self_id not in lifecycle.platform_manager._platform_tasks for i in previous)
            assert all(i.http.closed for i in previous)
            await lifecycle.plugin_manager.turn_on_plugin(CONSUMERS[0])
            await lifecycle.plugin_manager.turn_on_plugin(MENU_CONSUMER)
            await consumers_ready(lifecycle)
            await menu_consumer_ready(lifecycle)
            assert platform_loads == enabled_ids
            assert (await registry.require(PROVIDER, "qq-native")) is not old_native
            new_owner = lifecycle.star_context.get_registered_star(PLUGIN_NAME).star_cls
            assert new_owner is not owner and not new_owner.stopping
            assert not hasattr(new_owner, "group_tools")
            assert not any(tool.name.startswith("qq_v2_") for tool in llm_tools.func_list)
            assert new_owner.store.get(instance.identity.settings_key)["applied"]["title"] == "fixture title"
            new_instance, restored_hook = (lifecycle.star_context.get_platform_inst(key) for key in enabled_ids)
            assert new_owner.instances == {new_instance, restored_hook}
            assert new_instance.identity.generation != previous[0].identity.generation
            assert restored_hook.identity.generation != previous[1].identity.generation
            await asyncio.wait_for(restored_hook.ready.wait(), 5)
            assert restored_hook.config["webhook_uuid"] == startup_hook.config["webhook_uuid"]
            await asyncio.wait_for(lifecycle.platform_manager._platform_tasks[new_instance.client_self_id].wrapper, 5)
            assert not any(item["secret"] in caplog.text for item in (config, hook_config))
            assert new_instance.identity.generation != instance.identity.generation
            assert new_instance.local_settings["title"] == "fixture title"
            reloaded_catalog = (await client.get(prefix + "/commands", params={"platform_id": config["id"], "scene": "group"}, headers=headers)).json()
            assert not any(n["menu_entry"] for n in reloaded_catalog["nodes"])
            assert reloaded_catalog["panel_menu"] == catalog["panel_menu"]
            reloaded_sid = next(n for n in reloaded_catalog["nodes"] if n["command"] == "/sid")
            assert reloaded_sid["binding"] == sid_node["binding"] and reloaded_sid["enabled"]
            provider_handlers = [h for h in star_handlers_registry if h.handler_module_path == new_owner.__module__]
            assert {h.handler_name for h in provider_handlers} == {
                "addressed", "owned_button", "host_ready", "catalog_loaded", "catalog_unloaded"
            }
            assert all(type(h.handler) is partial and h.handler.args == (new_owner,) for h in provider_handlers)
            # P2: real host save/reload, QR lease/commit and unified callback dispatch.
            from transport_assembly import StepClock, event, signed
            clock = StepClock()
            http_module = importlib.import_module("qq_v2_sdk.transport.http")
            monkeypatch.setattr(http_module.HTTPTransport, "_make_session", lambda self: MappedSession(qq_portal_server[0]))
            new_owner.onboarding.factory = lambda: MappedSession(qq_portal_server[0])
            from astrbot.dashboard.services.config_service import BotConfigService
            bot_service = BotConfigService(lifecycle)
            await bot_service.delete_bot(hook_config["id"])
            assert restored_hook.http.session.closed
            template_hook = dict(platform_form["config_template"]["qq_official_v2_webhook"])
            raw_mask = DEFAULT_INTENTS | (1 << 31)
            template_hook.update(id="template-hook", appid="new-fixture-app", secret="new-fixture-secret", intents=raw_mask)
            await bot_service.create_bot(template_hook)
            assert not any(i.identity.platform_id == "template-hook" for i in new_owner.instances)
            await bot_service.set_bot_enabled("template-hook", True)
            template_instance = next(i for i in new_owner.instances if i.identity.platform_id == "template-hook")
            await asyncio.wait_for(template_instance.ready.wait(), 2)
            template_saved = bot_service.get_bot("template-hook")["bot"]
            assert template_saved["webhook_uuid"] and "unified_webhook_mode" not in template_saved
            assert template_instance.identity.intents == template_saved["intents"] == raw_mask
            assert template_saved["shard_mode"] == "auto"
            assert "onebot" not in template_saved and template_instance.meta().name == "qq_official_v2_webhook"
            template_saved["intent_group_member_event"] = True
            await bot_service.update_bot("template-hook", template_saved)
            reloaded_template = next(i for i in new_owner.instances if i.identity.platform_id == "template-hook")
            await asyncio.wait_for(reloaded_template.ready.wait(), 2)
            assert reloaded_template.config["webhook_uuid"] == template_instance.config["webhook_uuid"]
            assert reloaded_template.identity.intents == raw_mask | (1 << 24)
            assert template_instance.http.closed
            template_challenge = await client.post(f"/api/platform/webhook/{template_saved['webhook_uuid']}",
                json={"op": 13, "d": {"plain_token": "template-fixture", "event_ts": str(int(time.time()))}},
                headers={"X-Bot-Appid": "new-fixture-app"})
            assert template_challenge.status_code == 200 and template_challenge.json()["plain_token"] == "template-fixture"
            await bot_service.delete_bot("template-hook")
            assert not any(i.identity.platform_id == "template-hook" for i in new_owner.instances)
            new_owner.onboarding.clock = lambda: clock.now
            new_owner.onboarding.sleep = clock.sleep
            # Native login must work without a plugin page session or browser lease renewal.
            scan = dict(platform_form["config_template"]["qq_official_v2_webhook"])
            scan.update(id="native-scan", enable=True, qq_v2_scan_login=True)
            await bot_service.create_bot(scan)
            pending = lifecycle.star_context.get_platform_inst(scan["id"])
            _, resume = await asyncio.wait_for(clock.waits.get(), 2)
            stats = next(s for s in bot_service.get_bot_stats()["platforms"] if s["id"] == scan["id"])
            assert stats["qq_v2"]["qrcode_img_content"].startswith("https://q.qq.com/qqbot/openclaw/connect.html?")
            assert pending.get_client() is None and pending not in new_owner.instances
            assert not {"ticket", "key", "secret", "commit_handle"} & stats["qq_v2"].keys()
            # Saving with QR off must cancel the first task and leave a reloadable bot.
            unbound = bot_service.get_bot(scan["id"])["bot"]
            unbound["qq_v2_scan_login"] = False
            await bot_service.update_bot(scan["id"], unbound)
            waiting = lifecycle.star_context.get_platform_inst(scan["id"])
            await asyncio.wait_for(waiting.started.wait(), 2)
            assert resume.cancelled() and not new_owner.onboarding.bindings
            assert waiting.get_client() is None and not waiting.unified_webhook()
            assert waiting in new_owner.pending_logins and pending not in new_owner.pending_logins
            stats = next(s for s in bot_service.get_bot_stats()["platforms"] if s["id"] == scan["id"])
            assert stats["status"] == "pending" and stats["error_count"] == 0
            assert stats["qq_v2"]["state"] == "awaiting_credentials" and "qrcode_img_content" not in stats["qq_v2"]
            retry = bot_service.get_bot(scan["id"])["bot"]
            assert retry["enable"] and not retry["qq_v2_scan_login"] and not retry["appid"] and not retry["secret"]
            retry["qq_v2_scan_login"] = True
            await bot_service.update_bot(scan["id"], retry)
            pending = lifecycle.star_context.get_platform_inst(scan["id"])
            _, resume = await asyncio.wait_for(clock.waits.get(), 2)
            assert waiting not in new_owner.pending_logins
            assert pending.get_stats()["qq_v2"]["qrcode_img_content"]
            clock.now += 35
            resume.set_result(None)
            await asyncio.wait_for(pending.ready.wait(), 3)
            saved_scan = bot_service.get_bot(scan["id"])["bot"]
            assert saved_scan["enable"] and saved_scan["appid"] == "new-fixture-app"
            assert saved_scan["secret"] == "new-fixture-secret" and saved_scan["qq_v2_scan_login"] is True
            assert pending.unified_webhook() and pending in new_owner.instances
            assert not pending.get_stats()["qq_v2"]["qrcode_img_content"]
            assert "new-fixture-secret" not in json.dumps(pending.get_stats())
            # A later transport failure must not be reported as a failed QR setup.
            pending.failure = "transport_failure"
            failed = pending.get_stats()["qq_v2"]
            assert failed["qr_error"] == "transport_failure" and "连接异常" in failed["qr_status"]
            assert "启动失败" not in failed["qr_status"]
            await bot_service.delete_bot(scan["id"])
            assert pending.http.closed and not new_owner.pending_logins

            boot2 = (await client.get(prefix + "/bootstrap", headers=headers)).json()
            target = "webhook-fixture"
            connection = (await client.get(prefix + "/connection", params={"platform_id": target}, headers=headers)).json()
            save_body = {"csrf": boot2["csrf"], "platform_id": target, "fingerprint": connection["fingerprint"], "patch": {"transport": "webhook"}, "confirm": True}
            response = await client.post(prefix + "/connection/save", json=save_body, headers=headers)
            assert response.status_code == 200, response.text
            connection = response.json()
            assert connection["webhook_path"] and not connection["fields"]["enable"]
            assert len([p for p in astrbot_config["platform"] if p["id"] == target]) == 1
            assert not any(i.identity.platform_id == target for i in new_owner.instances)
            start_body = {"csrf": boot2["csrf"], "platform_id": target, "fingerprint": connection["fingerprint"], "confirm": True}

            response = await client.post(prefix + "/onboarding/start", json=start_body, headers=headers)
            assert response.status_code == 200, response.text
            ticket = response.json()["ticket"]
            await clock.tick()
            await asyncio.wait_for(clock.waits.get(), 2)
            status_body = {"csrf": boot2["csrf"], "platform_id": target, "ticket": ticket, "renew": True}
            ready = (await client.post(prefix + "/onboarding/status", json=status_body, headers=headers)).json()
            assert ready["state"] == "ready_to_commit" and "new-fixture-secret" not in json.dumps(ready)
            assert (await client.post(prefix + "/onboarding/status", json={**status_body, "platform_id": config["id"]}, headers=headers)).status_code == 404
            commit_body = {**status_body, "commit_handle": ready["commit_handle"], "confirm": True, "confirm_secret": True, "confirm_identity": True}
            committed = await client.post(prefix + "/onboarding/commit", json=commit_body, headers=headers)
            assert committed.status_code == 200, committed.text
            assert committed.json() == (await client.post(prefix + "/onboarding/commit", json=commit_body, headers=headers)).json()
            saved_target = next(p for p in astrbot_config["platform"] if p["id"] == target)
            assert saved_target["secret"] == "new-fixture-secret" and not saved_target["enable"]
            assert "not-a-chat-observation" not in json.dumps(astrbot_config.get("admins_id", []))
            connection = committed.json()["result"]
            from v2.models import InstanceKey
            leftover_save = {**save_body, "fingerprint": connection["fingerprint"],
                            "patch": {"enable": True, "onebot": {"enable": True, "port": 5700, "writes": True, "token": "x" * 16}}}
            settings_key = InstanceKey.from_config(saved_target).settings_key
            runtime_save = {**leftover_save, "settings_revision": new_owner.store.get(settings_key)["revision"],
                            "runtime_policy": {"typing_enabled": True}}
            response = await client.post(prefix + "/connection/save", json=runtime_save, headers=headers)
            assert response.status_code == 200, response.text
            connection = response.json()
            assert connection["settings"]["applied"]["extensions"]["typing_enabled"] is True
            # The UI must be able to preview immediately, without refreshing config.
            snapshot = connection["settings"]
            preview = await client.post(prefix + "/preview", headers=headers, json={
                "csrf": boot2["csrf"], "platform_id": snapshot["platform_id"],
                "fingerprint": snapshot["fingerprint"], "revision": snapshot["revision"],
                "scene": "group", "layer": "home", "patch": {},
            })
            assert preview.status_code == 200, preview.text
            assert snapshot["revision"] in snapshot["versions"]
            assert "onebot" not in connection["fields"]
            assert "onebot" not in next(p for p in astrbot_config["platform"] if p["id"] == target)
            response = await client.post(prefix + "/connection/reload", json={"csrf": boot2["csrf"], "platform_id": target, "fingerprint": connection["fingerprint"], "confirm": True}, headers=headers)
            assert response.status_code == 200, response.text
            hook_instance = next(i for i in new_owner.instances if i.identity.platform_id == target)
            await asyncio.wait_for(hook_instance.ready.wait(), 2)
            assert hook_instance.state == "webhook_ready" and not hook_instance.runtime_status()["online"]
            assert hook_instance.meta().name == "qq_official_v2_webhook"
            assert saved_target["type"] == "qq_official_v2_webhook"
            assert not hasattr(hook_instance, "network") and "network" not in hook_instance.runtime_status()
            callback = connection["webhook_path"]
            challenge = {"op": 13, "d": {"plain_token": "fixture", "event_ts": str(int(time.time()))}}
            response = await client.post(callback, json=challenge, headers={"X-Bot-Appid": "new-fixture-app"})
            assert response.status_code == 200 and response.json()["plain_token"] == "fixture"
            assert not hook_instance.runtime_status()["online"]
            fixture_request = signed(event("assembly-raw"), appid="new-fixture-app", secret="new-fixture-secret", now=int(time.time()))
            response = await client.post(callback, content=fixture_request.raw, headers=dict(fixture_request.headers))
            assert response.status_code == 200 and response.json() == {"op": 12}, response.text
            assert hook_instance.runtime_status()["online"] and not hook_instance.client._state.cache.items
            assert new_owner.inbox.count(hook_instance.identity.settings_key) == 1
            assert (await client.post(callback, content=fixture_request.raw, headers=dict(fixture_request.headers))).status_code == 200
            assert new_owner.inbox.count(hook_instance.identity.settings_key) == 1
            assert (await client.post(callback, content=fixture_request.raw, headers={**dict(fixture_request.headers), "X-Bot-Appid": "wrong"})).status_code == 401
            from messaging_assembly import messaging_roundtrip
            await messaging_roundtrip(lifecycle, client, headers, new_owner, hook_instance, callback, monkeypatch)
            connection = (await client.get(prefix + "/connection", params={"platform_id": target}, headers=headers)).json()
            response = await client.post(prefix + "/connection/save", json={**save_body, "fingerprint": connection["fingerprint"], "patch": {"enable": False}}, headers=headers)
            assert response.status_code == 200, response.text
            await lifecycle.platform_manager._platform_tasks[hook_instance.client_self_id].wrapper
            assert hook_instance.http.session.closed and hook_instance.ingress.worker.done()
            assert (await client.post(callback, content=fixture_request.raw, headers=dict(fixture_request.headers))).status_code == 503
            response = await client.post(prefix + "/connection/reload", json={"csrf": boot2["csrf"], "platform_id": target, "fingerprint": response.json()["fingerprint"], "confirm": True}, headers=headers)
            assert response.status_code == 200, response.text
            assert (await client.post(callback, content=fixture_request.raw, headers=dict(fixture_request.headers))).status_code == 404
            connection = (await client.get(prefix + "/connection", params={"platform_id": target}, headers=headers)).json()
            response = await client.post(prefix + "/connection/save", json={**save_body, "fingerprint": connection["fingerprint"], "patch": {"enable": True}}, headers=headers)
            assert response.status_code == 200
            response = await client.post(prefix + "/connection/reload", json={"csrf": boot2["csrf"], "platform_id": target, "fingerprint": response.json()["fingerprint"], "confirm": True}, headers=headers)
            assert response.status_code == 200
            running = next(i for i in new_owner.instances if i.identity.platform_id == target)
            await asyncio.wait_for(running.ready.wait(), 2)
            assert not hasattr(running, "network")
            await lifecycle.plugin_manager.turn_off_plugin(MENU_CONSUMER)
            await lifecycle.plugin_manager.turn_off_plugin(PLUGIN_NAME)
            assert running.http.session.closed
        print("ASSEMBLY: real core initialize, plugin load/disable/re-enable, platform wrapper, dashboard auth, Pages, restore and cleanup passed")
    finally:
        if initialized:
            await lifecycle.stop()
        # The host starts metadata fetching outside its task registry; sandbox owns cleanup.
        remaining = set(asyncio.all_tasks()) - baseline_tasks
        for task in remaining:
            task.cancel()
        if remaining:
            await asyncio.gather(*remaining, return_exceptions=True)
        session = getattr(html_renderer.network_strategy, "session", None)
        if session and not session.closed:
            await session.close()
