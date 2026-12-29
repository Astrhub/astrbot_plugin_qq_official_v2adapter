"""Shared interaction payload and ticket fixtures."""

from types import SimpleNamespace

import pytest

from support.payloads import NOW

from v2.messaging.store import MessageStore
from v2.models import InstanceKey, SessionRoute


def interaction(config, *, kind=11, actor="user-one", target="group-one", token="", event_id="outer-event", interaction_id="inner-interaction", button_id=None):
    resolved = {"button_data": token, "message_id": "real-operated-message"}
    if button_id is not None:
        resolved["button_id"] = button_id
    return {"op": 0, "s": 10, "t": "INTERACTION_CREATE", "id": event_id, "d": {
        "id": interaction_id, "application_id": config["appid"], "type": kind, "scene": "group", "chat_type": 1,
        "group_openid": target, "group_member_openid": actor, "timestamp": "2027-01-15T08:00:00+00:00",
        "data": {"type": kind, "resolved": resolved}}}


def authorization_notice():
    return {"op": 0, "s": 4, "t": "INTERACTION_CREATE", "id": "INTERACTION_CREATE:notice", "d": {
        "data": {"resolved": {}, "type": 2001}, "group_openid": "group-one",
        "id": "authorization-notice", "scene": "group", "timestamp": "2027-01-15T08:00:00+00:00",
        "type": 20, "version": 1}}


@pytest.fixture
def tickets(config, tmp_path):
    from v2.extensions.keyboard import TicketStore
    identity = InstanceKey.from_config(config)
    clock = [NOW]
    store = MessageStore(tmp_path / "state", clock=lambda: clock[0])
    settings = {"applied_revision": 1, "applied": {"extensions": {"keyboard_enabled": True, "keyboard_execute": True, "ticket_ttl": 120}}}
    node = {"id": "fixture.command", "binding": "source-v1", "command": "/run", "parameters": [], "group": False, "enabled": True, "permission": [], "menu_entry": False}
    catalog = {"version": "catalog-v1", "scene": "group", "nodes": [node]}
    owner = SimpleNamespace(messages=store, store=SimpleNamespace(get=lambda key: settings), context=SimpleNamespace(get_config=lambda *args: {"admins_id": []}))
    adapter = SimpleNamespace(identity=identity, owner=owner, check_generation=lambda: None)
    service = TicketStore(adapter, catalog_provider=lambda route: catalog)
    route = SessionRoute(identity.robot, "group", "group-one")
    try:
        yield SimpleNamespace(service=service, clock=clock, store=store, settings=settings, catalog=catalog, node=node, route=route, identity=identity)
    finally:
        store.close()
