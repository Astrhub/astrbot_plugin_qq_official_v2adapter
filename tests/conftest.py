"""Tests must not import AstrBot against an operator's runtime directory."""

import logging
import os
import sys

import pytest



sys.path.insert(0, os.path.dirname(__file__))


pytest_plugins = (
    "support.host_harness",
    "support.payloads",
    "support.interaction_fixtures",
    "support.delivery_fixtures",
    "support.media_fixtures",
    "support.onboarding_fixtures",
    "support.gateway_fixtures",
    "support.panel_fixtures",
    "support.management_fixtures",
    "support.extension_fixtures",
    "support.runtime_fixtures",
    "support.native_fixtures",
    "support.compat_fixtures",
)
if os.environ.get("V2_TEST_SANDBOX") != "1" or os.environ.get("ASTRBOT_ROOT") != "/work":
    raise RuntimeError("Use bash scripts/test-isolated.sh (isolated root and network namespace required).")


@pytest.fixture
def config():
    return {"id": "test-v2", "type": "qq_official_v2", "enable": True,
            "appid": "test-app", "secret": "fixture-not-a-real-secret",
            "environment": "production", "shard": [0, 1], "intents": 33554432}


@pytest.fixture(autouse=True)
def capture_astrbot_logs(caplog):
    """Capture AstrBot and plugin logger records directly."""
    loggers = (
        logging.getLogger("astrbot"),
        logging.getLogger("astrbot.plugin.astrbot_plugin_qq_official_v2adapter"),
    )
    for logger in loggers:
        logger.addHandler(caplog.handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(caplog.handler)


@pytest.fixture
def store(tmp_path):
    from v2.settings import SettingsStore
    instance = SettingsStore(tmp_path / "settings.sqlite3")
    yield instance
    instance.close()


@pytest.fixture(autouse=True)
def forbid_real_qq(monkeypatch):
    from urllib.parse import urlsplit

    import aiohttp
    original = aiohttp.ClientSession._request

    async def guarded(self, method, url, **kwargs):
        host = urlsplit(str(url)).hostname or ""
        if host == "qq.com" or host.endswith(".qq.com"):
            raise AssertionError("Tests must map QQ URLs to explicit local upstream fixtures.")
        return await original(self, method, url, **kwargs)

    monkeypatch.setattr(aiohttp.ClientSession, "_request", guarded)


@pytest.fixture
async def qq_reject_server():
    from aiohttp import web
    from transport_assembly import upstream
    calls = []

    async def handler(request):
        calls.append(request.path)
        assert request.path == "/app/getAppAccessToken"
        return web.json_response({"code": 100016, "message": "invalid fixture credential"})

    async with upstream(handler) as base:
        yield base, calls


@pytest.fixture
async def qq_portal_server():
    from support.onboarding_fixtures import Portal
    from transport_assembly import upstream
    portal = Portal()
    async with upstream(portal.handle) as base:
        yield base, portal
