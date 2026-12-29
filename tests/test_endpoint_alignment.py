"""Fixed OpenAPI requests and server-discovered WebSocket destinations."""
import asyncio

import pytest
from support.host_harness import context
from support.host_harness import plugin_module as plugin_module
from support.onboarding_fixtures import owner as owner

from v2.models import InstanceKey


async def test_legacy_sandbox_fields_are_ignored_and_onboarding_targets_production(owner, config):
    conn, cfg = owner.connections, owner.context.get_config()
    saved = await conn.save(config["id"], conn.view(config["id"])["fingerprint"],
                            {"environment": "sandbox", "is_sandbox": True, "enable": False}, confirm=True)
    persisted = cfg["platform"][0]
    assert "environment" not in persisted and "is_sandbox" not in persisted
    assert InstanceKey.from_config(persisted).robot.environment == "production"
    assert saved["fields"]["use_markdown"] is True
    assert not owner.context.platform_manager.calls


@pytest.mark.parametrize("mode", ["websocket", "webhook"])
async def test_legacy_sandbox_configuration_loads_as_production_without_sandbox_fields(plugin_module, config, mode):
    ctx = context()
    cfg = {**config, "environment": "sandbox", "is_sandbox": True, "transport": mode, "unified_webhook_mode": mode == "webhook",
           "webhook_uuid": "4c4eb5e4c98340118deec38fed41bd75", "enable": False}
    ctx.get_config()["platform"].append(cfg)
    owner = plugin_module.QQOfficialV2(ctx, {})
    await plugin_module.start_owner(owner)
    try:
        instance = owner.adapter_class(ctx.get_config()["platform"][0], {}, asyncio.Queue())
        assert instance.identity.robot.environment == "production"
        assert instance.config["environment"] == "production" and "is_sandbox" not in instance.config
        assert instance.markdown_default is True
        if mode == "webhook":
            assert instance.unified_webhook()
    finally:
        await plugin_module.terminate_owner(owner)
