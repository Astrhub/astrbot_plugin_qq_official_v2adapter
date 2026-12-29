import pytest

from qq_v2_sdk import V2Error
from support.interaction_fixtures import authorization_notice, interaction, tickets
from support.payloads import NOW

from v2.extensions.events import ExtensionEvent
from v2.models import InstanceKey




def test_authorization_notice_accepts_its_data_subtype_without_a_chat_actor(config):
    payload = authorization_notice()
    event = ExtensionEvent.parse(InstanceKey.from_config(config), payload, NOW)
    assert event.interaction_type == 20 and event.payload["d"]["data"]["type"] == 2001
    assert event.scene == "group" and event.target == "group-one"
    assert event.actor is None and event.message_id is None and event.payload == payload
    with pytest.raises(V2Error) as exc:
        event.route(InstanceKey.from_config(config))
    assert exc.value.code == "interaction_projection_unsupported"


@pytest.mark.parametrize("kind", [11, 12])
def test_executable_callback_rejects_a_conflicting_data_type(config, kind):
    payload = interaction(config, kind=kind)
    payload["d"]["data"]["type"] = 2001
    with pytest.raises(V2Error) as exc:
        ExtensionEvent.parse(InstanceKey.from_config(config), payload, NOW)
    assert exc.value.code == "invalid_extension_event"


@pytest.mark.parametrize("value", [float("nan"), float("infinity"), 7, ["qv2cb.first"], None])
def test_callback_data_reaches_the_retained_digest_only_as_a_string(config, value):
    payload = interaction(config, token="qv2cb.first")
    payload["d"]["data"]["resolved"]["button_data"] = value
    with pytest.raises(V2Error) as exc:
        ExtensionEvent.parse(InstanceKey.from_config(config), payload, NOW)
    assert exc.value.code == "invalid_extension_event"


def test_interaction_ids_and_typed_source_are_not_chat_ids(config):
    identity = InstanceKey.from_config(config)
    event = ExtensionEvent.parse(identity, interaction(config), NOW)
    assert event.event_id == "outer-event" and event.interaction_id == "inner-interaction"
    assert event.message_id == "real-operated-message" and event.actor == "user-one"
    assert event.payload["d"]["id"] == "inner-interaction"
    bad = interaction(config)
    bad["d"]["application_id"] = "another-bot"
    with pytest.raises(V2Error):
        ExtensionEvent.parse(identity, bad, NOW)




def test_tickets_single_use_tamper_actor_scope_generation_and_revision(config, tickets):
    s = tickets
    token = s.service.issue(s.route, "user-one", s.node, "/run", "execute", s.catalog["version"])
    assert "/run" not in token
    valid = ExtensionEvent.parse(s.identity, interaction(config, token=token), NOW)
    for payload in [interaction(config, actor="other", token=token), interaction(config, target="other", token=token)]:
        with pytest.raises(V2Error):
            s.service.redeem(token, ExtensionEvent.parse(s.identity, payload, NOW))
    with pytest.raises(V2Error):
        s.service.redeem(token + "x", valid)
    assert s.service.redeem(token, valid)["handler"] == "fixture.command"
    with pytest.raises(V2Error):
        s.service.redeem(token, valid)
    next_token = s.service.issue(s.route, "user-one", s.node, "/run", "execute", s.catalog["version"])
    s.settings["applied_revision"] = 2
    with pytest.raises(V2Error):
        s.service.redeem(next_token, valid)


@pytest.mark.parametrize("change", ["expired", "renamed", "disabled", "permission", "parameters", "source"])
def test_ticket_live_command_contract_revalidated(config, tickets, change):
    s = tickets
    token = s.service.issue(s.route, "user-one", s.node, "/run", "execute", s.catalog["version"])
    event = ExtensionEvent.parse(s.identity, interaction(config, token=token), NOW)
    if change == "expired":
        s.clock[0] += 121
    elif change == "renamed":
        s.node["command"] = "/renamed"
    elif change == "disabled":
        s.node["enabled"] = False
    elif change == "permission":
        s.node["permission"] = ["admin"]
    elif change == "parameters":
        s.node["parameters"] = [{"name": "secret", "required": True}]
    else:
        s.node["binding"] = "replacement-same-name"
    with pytest.raises(V2Error):
        s.service.redeem(token, event)
