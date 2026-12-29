"""Dual owned adapters preserve host form, configuration and routing contracts."""
import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from astrbot.core.platform.register import (
    platform_cls_map,
    platform_registry,
    register_platform_adapter,
    unregister_platform_adapters_by_module,
)
from host_display import display_service
from qq_v2_sdk import EVENT_FAMILIES, V2Error
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from support.host_harness import HostConfig
from support.onboarding_fixtures import owner as owner
from transport_assembly import MappedSession, StepClock

from v2 import PLATFORM_TYPE, PLATFORM_TYPES, WEBHOOK_TYPE
from v2.connection_config import (
    DEFAULT_INTENTS,
    INTENT_BOOL_FIELDS,
    normalize_connection,
    receiver_conflict,
    saved_connection,
)
from v2.models import InstanceKey, RobotKey


def assert_intent_projection(fields, mask):
    assert fields["intents"] == mask
    assert {key for key in fields if key.startswith("intent_")} == {f"intent_{name.lower()}" for name in EVENT_FAMILIES}
    for family, (bit, _) in EVENT_FAMILIES.items():
        assert fields[f"intent_{family.lower()}"] is bool(mask & (1 << bit)), family


@pytest.mark.parametrize("fields,transport,mode", [
    ({}, "websocket", "auto"),
    ({"type": WEBHOOK_TYPE}, "webhook", "auto"),
    ({"environment": "sandbox", "is_sandbox": True, "transport": "webhook", "shard": [0, 1]}, "webhook", "manual"),
    ({"shard": [1, 2]}, "websocket", "manual"),
    ({"is_sandbox": "legacy-value", "shard_mode": "auto"}, "websocket", "auto"),
])
def test_legacy_and_new_configuration_keep_identity_and_topology(fields, transport, mode):
    config = {"id": "官机", "appid": "app", **fields}
    snapshot = copy.deepcopy(config)
    identity = InstanceKey.from_config(config)
    assert (identity.transport, identity.robot.environment, identity.shard_mode) == (transport, "production", mode)
    assert json.loads(identity.settings_key) == ["官机", "app", "production"]
    assert config == snapshot


@pytest.mark.parametrize("fields", [
    {"use_markdown": 1}, {"use_markdown": "yes"},
    {"type": WEBHOOK_TYPE, "transport": "websocket"}, {"shard_mode": "invalid"},
    {"type": WEBHOOK_TYPE, "shard": [1, 2]}, {"shard_mode": "auto", "shard": [1, 2]},
    {"shard": [False, 1]}, {"intents": True}, {"intents": 2**32},
    {"intents": 0, "intent_interaction": 1}, {"intent_direct_message": "yes"},
])
def test_conflicting_aliases_and_invalid_topology_reject_without_side_effects(fields):
    with pytest.raises(V2Error):
        normalize_connection(fields)


def test_sandbox_inputs_are_ignored_and_markdown_defaults_on():
    value = normalize_connection({"appid": "app", "is_sandbox": True, "environment": "sandbox"})
    assert value["environment"] == "production" and "is_sandbox" not in value
    assert value["use_markdown"] is True
    saved = normalize_connection({"appid": "app", "use_markdown": False, "is_sandbox": 7})
    assert saved["use_markdown"] is False


def test_default_and_legacy_masks_project_switches_without_mask_change():
    value = normalize_connection({"appid": "app"})
    assert DEFAULT_INTENTS == (1 << 30) | (1 << 26) | (1 << 25) | (1 << 12)
    assert_intent_projection(value, DEFAULT_INTENTS)
    custom = (1 << 31) | (1 << 24) | (1 << 9) | 3
    legacy = {"id": "old", "appid": "app", "intents": custom}
    snapshot = copy.deepcopy(legacy)
    projected = normalize_connection(legacy)
    assert legacy == snapshot
    assert_intent_projection(projected, custom)
    assert_intent_projection(saved_connection(legacy), custom)
    old_form = {**legacy, "intent_public_guild_messages": False, "intent_interaction": True,
                "intent_group_and_c2c_event": False, "intent_direct_message": True}
    assert_intent_projection(saved_connection(old_form), custom | (1 << 26) | (1 << 12))


@pytest.mark.parametrize("family", EVENT_FAMILIES)
def test_switch_changes_only_its_own_bit_and_round_trips(family):
    flag = 1 << EVENT_FAMILIES[family][0]
    field = f"intent_{family.lower()}"
    base = 0xA5A5A5A5 & ~flag
    enabled = normalize_connection({"intents": base, field: True})
    assert_intent_projection(enabled, base | flag)
    disabled = saved_connection({**enabled, field: False})
    assert_intent_projection(disabled, base)
    assert saved_connection(disabled) == disabled


async def test_connection_save_ignores_unknown_fields(owner, config):
    connections = owner.connections
    view = connections.view(config["id"])
    saved = await connections.save(
        config["id"], view["fingerprint"],
        {"future_connection_field": {"ignored": True}, "use_markdown": False}, confirm=True,
    )
    assert saved["fields"]["use_markdown"] is False
    assert "future_connection_field" not in owner.context.get_config()["platform"][0]


async def test_web_intents_save_warns_once_and_syncs_switches(owner, config, caplog):
    connections = owner.connections
    cfg = owner.context.get_config()
    custom = DEFAULT_INTENTS | (1 << 31) | (1 << 9)
    cfg["platform"][0]["intents"] = custom
    cfg.save_config()
    view = connections.view(config["id"])
    patch_mask = (DEFAULT_INTENTS & ~(1 << 25)) | (1 << 24)
    with caplog.at_level("WARNING"):
        saved = await connections.save(config["id"], view["fingerprint"], {"intents": patch_mask}, confirm=True)
    warnings = [r for r in caplog.records if "preserving custom bits" in r.getMessage()]
    assert len(warnings) == 1
    message = warnings[0].getMessage()
    assert config["id"] in message and str(custom) in message and config["secret"] not in message
    assert "custom=" not in message
    persisted = cfg["platform"][0]
    assert_intent_projection(persisted, patch_mask | (1 << 31))
    assert_intent_projection(saved["fields"], persisted["intents"])
    caplog.clear()
    with caplog.at_level("WARNING"):
        await connections.save(config["id"], connections.view(config["id"])["fingerprint"], {}, confirm=True)
    assert not [r for r in caplog.records if "preserving custom bits" in r.getMessage()]


async def test_web_intents_save_preserves_custom_bits_when_patch_changes_unknown_bits(owner, config):
    connections = owner.connections
    cfg = owner.context.get_config()
    cfg["platform"][0]["intents"] = DEFAULT_INTENTS | (1 << 31)
    cfg.save_config()
    view = connections.view(config["id"])
    saved = await connections.save(config["id"], view["fingerprint"], {"intents": 1 << 20}, confirm=True)
    assert_intent_projection(cfg["platform"][0], 1 << 31)
    assert_intent_projection(saved["fields"], 1 << 31)


async def test_plain_mask_save_stays_silent_and_persists_switches(owner, config, caplog):
    connections = owner.connections
    view = connections.view(config["id"])
    with caplog.at_level("WARNING"):
        saved = await connections.save(config["id"], view["fingerprint"], {"intents": 7}, confirm=True)
    assert not caplog.records
    persisted = owner.context.get_config()["platform"][0]
    assert_intent_projection(persisted, 7)
    assert_intent_projection(saved["fields"], 7)


async def test_native_switch_save_applies_known_bits_and_keeps_custom(plugin_module, config, tmp_path):
    custom = DEFAULT_INTENTS | (1 << 9) | (1 << 31)
    host = HostConfig(tmp_path / "host.json", {**config, "intents": custom})
    ctx = context()
    ctx.get_config = lambda: host
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        migrated = host["platform"][0]
        assert_intent_projection(migrated, custom)
        assert saved_connection(dict(migrated)) == migrated
        # The native editor saves the whole record: switches change while the invisible mask stays stale.
        stale = dict(migrated)
        stale["intent_group_and_c2c_event"] = False
        host["platform"][0] = stale
        host.save_config()
        instance = owner.adapter_class(copy.deepcopy(stale), {}, asyncio.Queue())
        assert instance.identity.intents == custom - (1 << 25)
        view = owner.connections.view(config["id"])
        assert view["fields"]["intents"] == custom - (1 << 25)
        assert view["fields"]["intent_group_and_c2c_event"] is False
        assert view["fields"]["intent_public_guild_messages"] is True
    finally:
        await plugin_module.terminate_owner(owner)


async def test_both_registered_forms_leave_shared_host_management_metadata_unchanged(plugin_module):
    service = display_service(SimpleNamespace(astrbot_config={}))
    before = (await service.get_astrbot_config())["metadata"]["platform_group"]["metadata"]["platform"]["items"]
    before = copy.deepcopy(before)
    owner = plugin_module.QQOfficialV2(context(), {})
    await plugin_module.start_owner(owner)
    try:
        data = await service.get_astrbot_config()
        form = data["metadata"]["platform_group"]["metadata"]["platform"]
        for key in ("id", "enable", "unified_webhook_mode", "webhook_uuid", "is_sandbox"):
            assert form["items"].get(key) == before.get(key)
        for kind, title in [(PLATFORM_TYPE, "QQ 官方 V2（WebSocket）"), (WEBHOOK_TYPE, "QQ 官方 V2（Webhook）")]:
            meta = next(m for m in platform_registry if m.name == kind)
            template = form["config_template"][kind]
            visible = {k for k in template if not form["items"].get(k, {}).get("invisible")}
            assert visible - {"logo_url"} == {"id", "enable", "qq_v2_scan_login", "appid", "secret", "use_markdown", "reply_markdown",
                                              "markdown_image_material", *INTENT_BOOL_FIELDS}
            assert form["items"]["qq_v2_scan_login"]["type"] == "bool" and template["qq_v2_scan_login"] is False
            assert form["items"]["qq_v2_scan_login"]["condition"] == {"appid": "", "secret": ""}
            for name in ("reply_markdown", "markdown_image_material"):
                assert form["items"][name]["type"] == "bool" and template[name] is True
            assert_intent_projection(template, DEFAULT_INTENTS)
            assert form["items"]["intents"]["invisible"] is True
            for name in INTENT_BOOL_FIELDS:
                assert form["items"][name]["type"] == "bool"
            if "logo_url" in template:
                assert template["logo_url"] == f"/api/v1/logos/platform/{kind}"
            assert meta.adapter_display_name == title and meta.logo_path == "assets/qq.png"
            assert template["use_markdown"] is True and template["shard_mode"] == "auto"
            assert "is_sandbox" not in template and "environment" not in template
            assert form["items"]["use_markdown"]["type"] == "bool"
            assert form["items"]["secret"]["secret"] is True
            assert "unified_webhook_mode" not in template and "transport" not in template
        translations = data["platform_i18n_translations"]
        for lang in ("zh-CN", "en-US"):
            for kind in PLATFORM_TYPES:
                fields = translations[lang]["platform_group"]["platform"][kind]
                assert fields["qq_v2_scan_login"]["description"] and fields["qq_v2_scan_login"]["hint"]
                for name in INTENT_BOOL_FIELDS:
                    assert fields[name]["description"] and fields[name]["hint"]
        for kind in PLATFORM_TYPES:
            event = object.__new__(plugin_module.V2MessageEvent)
            event.platform_meta = SimpleNamespace(name=kind)
            event.raw_data = {"t": "GROUP_AT_MESSAGE_CREATE"}
            assert plugin_module.V2Addressed().filter(event, {})
        other = plugin_module.QQOfficialV2(context(), {})
        with pytest.raises(RuntimeError) as exc:
            await plugin_module.start_owner(other)
        assert exc.value.code == "message_state_in_use"
        assert all(platform_cls_map[k] is owner.adapter_classes[k] for k in PLATFORM_TYPES)
    finally:
        await plugin_module.terminate_owner(owner)
    assert not any(k in platform_cls_map for k in PLATFORM_TYPES)


def test_addressed_filter_rejects_programmatic_wakeup_interface_without_raw_data(plugin_module):
    wakeup = SimpleNamespace(get_platform_name=lambda: PLATFORM_TYPE)
    assert plugin_module.V2Addressed().filter(wakeup, {}) is False

    event = object.__new__(plugin_module.V2MessageEvent)
    event.platform_meta = SimpleNamespace(name=PLATFORM_TYPE)
    event.raw_data = None
    assert plugin_module.V2Addressed().filter(event, {}) is False


async def test_second_registration_collision_rolls_back_only_owned_class(plugin_module):
    class Other:
        pass
    register_platform_adapter(WEBHOOK_TYPE, "another plugin")(Other)
    owner = plugin_module.QQOfficialV2(context(), {})
    try:
        with pytest.raises(ValueError):
            await plugin_module.start_owner(owner)
        assert PLATFORM_TYPE not in platform_cls_map and platform_cls_map[WEBHOOK_TYPE] is Other
        assert owner.store.closed and owner.inbox.closed and owner.messages.closed
    finally:
        unregister_platform_adapters_by_module(Other.__module__)


async def test_legacy_webhook_save_ignores_sandbox_and_persists_production(owner, config):
    host = owner.context.get_config()
    host["platform"][0].update(transport="webhook", environment="sandbox", is_sandbox=True,
                               webhook_uuid="4c4eb5e4c98340118deec38fed41bd75", unified_webhook_mode=True, logo_token="not-status")
    host.save_config()
    original = copy.deepcopy(dict(host))
    view = owner.connections.view(config["id"])
    assert view["fields"]["type"] == WEBHOOK_TYPE and view["fields"]["use_markdown"] is True
    assert "is_sandbox" not in view["fields"] and view["fields"]["shard_mode"] == "manual"
    assert "logo_token" not in json.dumps(view)
    assert dict(host) == original
    saved = await owner.connections.save(config["id"], view["fingerprint"], {"intents": 7, "is_sandbox": True, "environment": "sandbox"}, confirm=True)
    persisted = host["platform"][0]
    assert json.loads(InstanceKey.from_config(persisted).settings_key) == [config["id"], config["appid"], "production"]
    assert persisted["type"] == WEBHOOK_TYPE and persisted["use_markdown"] is True
    assert_intent_projection(persisted, 7)
    assert_intent_projection(saved["fields"], 7)
    assert persisted["secret"] == config["secret"] and persisted["webhook_uuid"] == original["platform"][0]["webhook_uuid"]
    assert not ({"environment", "transport", "logo_token", "unified_webhook_mode", "is_sandbox"} & persisted.keys())
    assert not owner.context.platform_manager.calls
    assert saved["runtime"]["state"] == "configured"


@pytest.mark.parametrize("first,second,allowed", [
    ({"shard": [0, 2]}, {"shard": [1, 2], "shard_mode": "manual"}, True),
    ({"shard": [0, 2]}, {"shard": [0, 2], "shard_mode": "manual"}, False),
    ({"shard_mode": "auto"}, {"shard": [1, 2], "shard_mode": "manual"}, False),
    ({"shard": [0, 2]}, {"shard_mode": "auto"}, False),
    ({"shard_mode": "auto"}, {"shard_mode": "auto"}, False),
    ({"type": WEBHOOK_TYPE}, {"shard_mode": "auto"}, False),
    ({"shard": [0, 2]}, {"shard": [1, 3], "shard_mode": "manual"}, False),
])
async def test_save_and_runtime_enforce_same_receiver_exclusion(plugin_module, config, tmp_path, first, second, allowed):
    cfg = {**config, **first}
    host = HostConfig(tmp_path / "host.json", cfg)
    ctx = context()
    ctx.get_config = lambda *args: host
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        one = owner.adapter_classes[host["platform"][0]["type"]](host["platform"][0], {}, asyncio.Queue())
        view = owner.connections.view("second")
        patch = {"appid": config["appid"], "enable": True, **second}
        kwargs = {"secret_action": "replace", "secret": config["secret"], "confirm_secret": True, "confirm": True}
        if allowed:
            await owner.connections.save("second", view["fingerprint"], patch, **kwargs)
        else:
            with pytest.raises(RuntimeError) as exc:
                await owner.connections.save("second", view["fingerprint"], patch, **kwargs)
            assert exc.value.code == "duplicate_receiver"
        candidate = {**config, "id": "second", **second}
        if not allowed:
            with pytest.raises(RuntimeError) as exc:
                owner.adapter_class(candidate, {}, asyncio.Queue())
            assert exc.value.code == "duplicate_receiver"
        else:
            two = owner.adapter_class(host["platform"][-1], {}, asyncio.Queue())
            assert one.gateway.budget is two.gateway.budget
            assert one.gateway.ingress.owner != two.gateway.ingress.owner
        assert all(i.http.session is None for i in owner.instances)
    finally:
        await plugin_module.terminate_owner(owner)


async def test_new_webhook_first_load_persists_uuid_without_legacy_switch(plugin_module, config, tmp_path):
    host = HostConfig(tmp_path / "host.json", {**config, "type": WEBHOOK_TYPE})
    ctx = context()
    ctx.get_config = lambda *args: host
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        first = host["platform"][0]["webhook_uuid"]
        candidate = {**config, "id": "new-after-plugin-start", "appid": "other", "type": WEBHOOK_TYPE}
        host["platform"].append(candidate)
        host.save_config()
        instance = owner.adapter_classes[WEBHOOK_TYPE](candidate, {}, asyncio.Queue())
        assert instance.unified_webhook() and instance.meta().name == WEBHOOK_TYPE
        assert instance.config["webhook_uuid"] == candidate["webhook_uuid"] != first
        assert json.loads(Path(host.config_path).read_text())["platform"][-1]["webhook_uuid"] == candidate["webhook_uuid"]
        assert "unified_webhook_mode" not in candidate and instance.gateway is None
        from astrbot.dashboard.services.platform_service import PlatformService
        service = object.__new__(PlatformService)
        service.platform_manager = SimpleNamespace(platform_insts=[instance])
        assert service.find_platform_by_uuid(candidate["webhook_uuid"]) is instance
    finally:
        await plugin_module.terminate_owner(owner)


async def test_unbound_bot_can_reload_with_manual_credentials(plugin_module, qq_portal_server, monkeypatch):
    from qq_v2_sdk.transport.http import HTTPTransport

    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        monkeypatch.setattr(HTTPTransport, "_make_session", lambda self: MappedSession(qq_portal_server[0]))
        host = ctx.get_config()
        config = dict(plugin_module.DEFAULT_PLATFORM_CONFIG, enable=True, type=WEBHOOK_TYPE)
        host["platform"].append(config)
        host.save_config()
        await ctx.platform_manager.load_platform(config)
        waiting = next(iter(owner.pending_logins))
        await asyncio.wait_for(waiting.started.wait(), 2)
        assert owner.connections.view(config["id"])["runtime"]["state"] == "awaiting_credentials"
        assert not owner.instances and not owner.onboarding.bindings and not qq_portal_server[1].calls
        with pytest.raises(V2Error) as error:
            await waiting.send_by_session(None, None)
        assert error.value.code == "transport_not_ready"
        config.update(appid="new-fixture-app", secret="new-fixture-secret")
        host.save_config()
        await ctx.platform_manager.reload(config)
        bound = next(iter(owner.instances))
        await asyncio.wait_for(bound.ready.wait(), 2)
        assert not owner.pending_logins and bound.unified_webhook()
        assert bound.get_client() and bound.identity.robot.appid == config["appid"]
    finally:
        await plugin_module.terminate_owner(owner)


@pytest.mark.parametrize("outcome", ["disable", "expired", "edited", "scan_off"])
async def test_native_scan_cannot_write_after_stop_expiry_or_edit(plugin_module, qq_portal_server, outcome):
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        clock = StepClock()
        owner.onboarding.clock = lambda: clock.now
        owner.onboarding.sleep = clock.sleep
        owner.onboarding.factory = lambda: MappedSession(qq_portal_server[0])
        config = dict(plugin_module.DEFAULT_PLATFORM_CONFIG, enable=True, qq_v2_scan_login=True)
        ctx.get_config()["platform"].append(config)
        ctx.get_config().save_config()
        await ctx.platform_manager.load_platform(config)
        instance = next(iter(owner.pending_logins))
        _, resume = await asyncio.wait_for(clock.waits.get(), 2)
        assert instance.get_stats()["qq_v2"]["qrcode_img_content"]
        if outcome == "disable":
            await ctx.platform_manager.terminate_platform(config["id"])
            assert resume.cancelled()
        elif outcome == "scan_off":
            config["qq_v2_scan_login"] = False
            ctx.get_config().save_config()
            await ctx.platform_manager.reload(config)
            waiting = next(iter(owner.pending_logins))
            await asyncio.wait_for(waiting.started.wait(), 2)
            assert resume.cancelled() and waiting.get_stats()["status"] == "pending"
            assert not owner.identify_budgets and not waiting.ready.is_set()
        else:
            if outcome == "expired":
                clock.now = 181
            else:
                config["intents"] = 0
                ctx.get_config().save_config()
            resume.set_result(None)
            await asyncio.wait_for(ctx.platform_manager._platform_tasks[instance.client_self_id].wrapper, 2)
            assert instance.failure == ("binding_expired" if outcome == "expired" else "config_conflict")
        assert not instance.get_stats()["qq_v2"]["qrcode_img_content"]
        assert not owner.instances and not owner.onboarding.bindings
        saved = json.loads(Path(ctx.get_config().config_path).read_text())["platform"][0]
        assert saved == config and not saved["secret"] and not saved["appid"]
    finally:
        await plugin_module.terminate_owner(owner)



@pytest.mark.parametrize("failure", ["identify_capacity", "transport_failure"])
async def test_native_scan_setup_failure_closes_resources_and_preserves_binding(
        plugin_module, qq_portal_server, monkeypatch, failure):
    import importlib

    adapter = importlib.import_module(plugin_module.__package__ + ".v2.adapter")
    ctx = context()
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        clock = StepClock()
        owner.onboarding.clock = lambda: clock.now
        owner.onboarding.sleep = clock.sleep
        owner.onboarding.factory = lambda: MappedSession(qq_portal_server[0])
        monkeypatch.setattr(adapter.HTTPTransport, "_make_session", lambda self: MappedSession(qq_portal_server[0]))
        if failure == "identify_capacity":
            owner.identify_budgets.update({str(i): object() for i in range(256)})
        else:
            def fail_dispatcher(instance, ack_http):
                raise RuntimeError("Dispatcher setup failed")

            monkeypatch.setattr(adapter, "ExtensionDispatcher", fail_dispatcher)

        config = dict(plugin_module.DEFAULT_PLATFORM_CONFIG, enable=True, qq_v2_scan_login=True)
        ctx.get_config()["platform"].append(config)
        ctx.get_config().save_config()
        await ctx.platform_manager.load_platform(config)
        instance = next(iter(owner.pending_logins))
        await clock.tick()
        await asyncio.wait_for(ctx.platform_manager._platform_tasks[instance.client_self_id].wrapper, 3)

        stats = instance.get_stats()["qq_v2"]
        assert stats["qr_error"] == failure and not stats["qrcode_img_content"]
        assert "凭据已保存" in stats["qr_status"] and "绑定成功" not in stats["qr_status"]
        assert instance.started.is_set() and not instance.ready.is_set()
        assert instance.get_client() is None and not owner.instances
        assert not owner.onboarding.bindings
        assert ctx.get_config()["platform"][0]["appid"] == "new-fixture-app"
        if failure == "transport_failure":
            assert instance.http.closed and instance.ack_http.closed
            assert instance.consumer.closed and instance.ingress.stopped and instance.gateway.stopped
            assert not owner.identify_budgets
        await ctx.platform_manager.terminate_platform(config["id"])
        await instance.terminate()
        assert not owner.pending_logins
    finally:
        await plugin_module.terminate_owner(owner)


async def test_legacy_host_form_merge_and_initialization_batch_atomicity(plugin_module, config, tmp_path):
    import importlib
    for environment, transport, shard in (
        ("production", "websocket", [0, 1]),
        ("production", "websocket", [1, 3]),
        ("sandbox", "webhook", [0, 1]),
    ):
        legacy = {**config, "environment": environment, "is_sandbox": True, "transport": transport, "shard": shard}
        legacy.pop("shard_mode", None)
        host = HostConfig(tmp_path / f"merge-{transport}-{shard[0]}.json", legacy)
        ctx = context()
        ctx.get_config = lambda *args, _h=host: _h
        owner_inst = plugin_module.QQOfficialV2(ctx, {})
        await plugin_module.start_owner(owner_inst)
        try:
            saved = host["platform"][0]
            metadata = next(item for item in platform_registry if item.name == saved["type"])
            merged = {**copy.deepcopy(metadata.default_config_tmpl), **copy.deepcopy(saved)}
            models = importlib.import_module(plugin_module.__package__ + ".v2.models")
            identity = models.InstanceKey.from_config(merged)
            assert identity.shard_mode == "manual" and identity.shard == tuple(shard)
            assert identity.robot.environment == "production" and identity.transport == transport
        finally:
            await plugin_module.terminate_owner(owner_inst)

    foreign = {**config, "type": "qq_official", "id": "native", "environment": "untouched", "logo_token": "native-logo", "secret": "native-fixture"}
    legacy_ws = {**config, "id": "legacy-manual", "environment": "production", "transport": "websocket",
                 "shard": [1, 3], "logo_token": "old-display-token"}
    hook = {**config, "type": "qq_official_v2", "id": "legacy-hook", "appid": "hook-app", "environment": "sandbox",
            "transport": "webhook", "unified_webhook_mode": True, "webhook_uuid": "4c4eb5e4c98340118deec38fed41bd75"}
    host = HostConfig(tmp_path / "batch.json", legacy_ws)
    host["platform"].extend([hook, foreign])
    host.save_config()
    saves = host.saves
    ctx = context()
    ctx.get_config = lambda *args: host
    first = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(first)
    try:
        assert host.saves == saves + 1 and not first.instances
        ws, wh, other = host["platform"]
        assert other is foreign
        assert ws["type"] == "qq_official_v2" and ws["use_markdown"] is True and ws["shard_mode"] == "manual"
        assert wh["type"] == "qq_official_v2_webhook" and wh["webhook_uuid"] == hook["webhook_uuid"]
    finally:
        await plugin_module.terminate_owner(first)

    for failure, expected_code in (
        ("save", "config_save_failed"),
        ("markdown", "invalid_config"),
        ("transport", "config_conflict"),
        ("shard", "invalid_shard"),
        ("uuid", "invalid_webhook_uuid"),
    ):
        f_host = HostConfig(tmp_path / f"fail-{failure}.json", config)
        bad = {**config, "id": "second", "transport": "webhook"}
        if failure == "markdown":
            bad.update(use_markdown="yes")
        elif failure == "transport":
            bad.update(type="qq_official_v2_webhook", transport="websocket")
        elif failure == "shard":
            bad.update(shard_mode="auto", shard=[1, 3])
        elif failure == "uuid":
            bad["webhook_uuid"] = "invalid-existing-uuid"
        f_host["platform"].append(bad)
        f_host.save_config()
        f_host.fail = failure == "save"
        before, disk, f_saves = copy.deepcopy(dict(f_host)), Path(f_host.config_path).read_bytes(), f_host.saves
        f_ctx = context()
        f_ctx.get_config = lambda *args, _fh=f_host: _fh
        f_owner = plugin_module.QQOfficialV2(f_ctx, {})
        with pytest.raises(RuntimeError) as exc:
            await plugin_module.start_owner(f_owner)
        assert exc.value.code == expected_code
        assert dict(f_host) == before and Path(f_host.config_path).read_bytes() == disk and f_host.saves == f_saves
        assert not f_owner.instances and f_owner.messages.closed and f_owner.inbox.closed


from support.gateway_fixtures import group_env as group_env  # noqa: E402


async def test_healthy_shard_keeps_delivering_and_replying_during_peer_recovery(
    group_env, plugin_module, tmp_path, monkeypatch
):
    import importlib
    import time

    from astrbot.core.message.components import Plain
    from astrbot.core.message.message_event_result import MessageChain
    from astrbot.core.platform.manager import PlatformManager
    from support.payloads import chat_payload

    e = group_env
    e.suggestion[0] = 2
    cfg = {**e.config, "shard_mode": "auto"}
    host = HostConfig(tmp_path / "host.json", cfg)
    host["platform_settings"] = {}
    host.save_config()
    from astrbot.core.utils.metrics import Metric

    async def no_metrics(**kwargs):
        pass

    monkeypatch.setattr(Metric, "upload", no_metrics)
    ctx, queue = context(), asyncio.Queue()
    ctx.get_config = lambda *args: host
    ctx.platform_manager = PlatformManager(host, queue)
    http_module = importlib.import_module("qq_v2_sdk.transport.http")
    ws_module = importlib.import_module("qq_v2_sdk.transport.websocket")
    monkeypatch.setattr(http_module.HTTPTransport, "_make_session", lambda self: e.http._factory())
    original = ws_module.Gateway.__init__
    recovering, release = asyncio.Event(), asyncio.Event()

    async def blocked_backoff(delay):
        if delay < 15:
            recovering.set()
            await release.wait()
        else:
            await asyncio.Event().wait()

    def gateway_init(self, *args, **kwargs):
        original(self, *args, **kwargs, sleep=blocked_backoff, jitter=lambda: 0)

    monkeypatch.setattr(ws_module.Gateway, "__init__", gateway_init)
    owner_inst = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner_inst)
    try:
        await ctx.platform_manager.reload(host["platform"][0])
        instance = next(iter(owner_inst.instances))
        for _ in range(2):
            await asyncio.wait_for(e.handshakes.get(), 2)
            await asyncio.wait_for(e.beats.get(), 2)
        await e.sockets[1].close(code=4009)
        await asyncio.wait_for(recovering.wait(), 2)
        assert not instance.runtime_status()["online"] and instance.runtime_status()["state"] == "degraded"
        await e.sockets[0].send_json(chat_payload(
            message_id="healthy-peer-during-recovery", timestamp=time.time(), text="hello"
        ))
        event = await asyncio.wait_for(queue.get(), 1)
        instance.sender.connected(SimpleNamespace(scene="group"))
        instance.sender.connected(SimpleNamespace(scene="channel"))
        event.delivery_finished()
        assert instance.runtime_status()["message_ready"] and instance.runtime_status()["ws_available"]
        await event.send(MessageChain([Plain("healthy group reply")]))
        recovering.clear()
        await e.sockets[0].close(code=4009)
        await asyncio.wait_for(recovering.wait(), 2)
        assert not instance.runtime_status()["ws_available"] and not instance.runtime_status()["message_ready"]
        release.set()
        for _ in range(2):
            assert (await asyncio.wait_for(e.handshakes.get(), 2))["op"] == 6
            await asyncio.wait_for(e.beats.get(), 2)
        assert instance.runtime_status()["online"] and instance.runtime_status()["state"] == "online"
    finally:
        release.set()
        await plugin_module.terminate_owner(owner_inst)


async def test_connection_markdown_switches_are_editable_and_returned(owner, config):
    connections = owner.connections
    view = connections.view(config["id"])
    saved = await connections.save(config["id"], view["fingerprint"],
                                   {"reply_markdown": False, "markdown_image_material": False}, confirm=True)
    assert saved["fields"]["reply_markdown"] is False
    assert saved["fields"]["markdown_image_material"] is False
    persisted = owner.context.get_config()["platform"][0]
    assert persisted["reply_markdown"] is False and persisted["markdown_image_material"] is False


def test_shards_of_one_robot_share_the_same_budget_key(config):
    left = InstanceKey.from_config({**config, "id": "left", "shard": [0, 2], "shard_mode": "manual"})
    right = InstanceKey.from_config({**config, "id": "right", "shard": [1, 2], "shard_mode": "manual"})
    assert left.robot == right.robot
    assert not receiver_conflict(left, right)
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "left"}))
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "same-shard", "shard": [0, 2], "shard_mode": "manual"}))
    assert receiver_conflict(left, InstanceKey.from_config({**config, "id": "other-count", "shard": [0, 3], "shard_mode": "manual"}))
    assert not receiver_conflict(left, InstanceKey("other", RobotKey("other-app", "production"), shard=(0, 2), shard_mode="manual"))
