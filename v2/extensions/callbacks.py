"""Durable callback tickets bound to one consumer service registration."""
import copy
import functools
import hashlib
import json
import secrets
from types import SimpleNamespace

from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.message.components import ButtonInteraction
from astrbot.core.pipeline.whitelist_check.stage import WhitelistCheckStage
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_type import MessageType
from astrbot.core.star.filter.command import CommandFilter
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import (
    COMMAND_PERMISSION_TYPES,
    PermissionTypeFilter,
)
from astrbot.core.star.star_handler import EventType, star_handlers_registry
from qq_v2_sdk import V2Error, unsupported

from ..commands import binding_fingerprint
from ..event import V2MessageEvent
from ..messaging.store import robot_key
from ..messaging.source import mark_trusted
from ..models import SessionRoute, text_id
from .events import EventReplySource


CALLBACK_TICKET_CAPACITY = 4096

def _session_enabled(config, umo, group_id=""):
    raw = config.get("platform_settings", {}).get("id_blacklist")
    if not raw:
        return True
    blacklist = {str(item).strip() for item in raw}
    blacklist.discard("")
    return umo not in blacklist and str(group_id or "").strip() not in blacklist


def _plugin_enabled(config, plugin):
    if plugin.reserved:
        return True
    disabled = config.get("disabled_plugins", [])
    if isinstance(disabled, list) and plugin.name in disabled:
        return False
    allowed = config.get("plugin_set", ["*"])
    if isinstance(allowed, list) and "*" not in allowed and plugin.name not in allowed:
        return False
    return True


class CallbackEvent(V2MessageEvent):
    def __init__(self, adapter, interaction):
        route = interaction.route(adapter.identity, isolated=adapter.session_isolated)
        source = mark_trusted(EventReplySource(
            route, adapter.identity.generation, interaction.event_id, interaction.interaction_id,
            interaction.sent_at, interaction.received_at))
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE if route.scene == "group" else MessageType.FRIEND_MESSAGE
        message.session_id = route.public_session(adapter.identity.platform_id, sender=interaction.actor).session_id
        message.self_id, message.message_id = adapter.bot_id, ""
        message.sender = MessageMember(interaction.actor, None)
        message.group_id = route.target if route.scene == "group" else ""
        if session_names := getattr(adapter, "session_names", None):
            session_names.apply(route, message)
        message.message, message.message_str = [], ""
        message.raw_message = {**copy.deepcopy(interaction.payload), "derived_from_interaction": True}
        message.timestamp, message.v2_source = int(interaction.sent_at), source
        # Host filters only need the instance ref; the consumer reply ref is issued after admission.
        ref = adapter.owner.plugin_services.runtime.reference(adapter.identity)
        super().__init__(message, adapter.meta(), adapter.client, route, ref=ref)
        self.set_extra("qq_interaction", interaction.metadata())
        self.set_extra("qq_source_kind", "interaction_callback")
        self.should_call_llm(False)

    def should_call_llm(self, call_llm):
        super().should_call_llm(False)


class PortableButtonEvent(V2MessageEvent):
    """A host portable button click delivered through the normal chat pipeline."""

    def __init__(self, adapter, interaction, click):
        route = interaction.route(adapter.identity, isolated=adapter.session_isolated)
        source = mark_trusted(EventReplySource(
            route, adapter.identity.generation, interaction.event_id, interaction.interaction_id,
            interaction.sent_at, interaction.received_at))
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE if route.scene == "group" else MessageType.FRIEND_MESSAGE
        message.session_id = route.public_session(adapter.identity.platform_id, sender=interaction.actor).session_id
        message.self_id, message.message_id = adapter.bot_id, ""
        message.sender = MessageMember(interaction.actor, None)
        message.group_id = route.target if route.scene == "group" else ""
        if session_names := getattr(adapter, "session_names", None):
            session_names.apply(route, message)
        message.message = [ButtonInteraction(action_id=click.action_id, data=copy.deepcopy(click.data),
                                             interaction_id=interaction.interaction_id,
                                             source_message_id=interaction.message_id,
                                             callback_data=click.callback_data)]
        message.message_str = ""
        message.raw_message = {**copy.deepcopy(interaction.payload), "derived_from_interaction": True}
        message.timestamp, message.v2_source = int(interaction.sent_at), source
        self.click_source, self.ledger_owned = interaction, False
        self.button_admitted = False
        super().__init__(message, adapter.meta(), adapter.client, route)
        self.set_extra("qq_interaction", interaction.metadata())
        self.set_extra("qq_source_kind", "interaction_button")
        self.should_call_llm(False)

    def set_extra(self, key, value):
        if key == "activated_handlers" and value:
            self.button_admitted = True
        super().set_extra(key, value)

    def should_call_llm(self, call_llm):
        super().should_call_llm(False)


class CallbackTickets:
    def __init__(self, adapter):
        self.adapter, self.store = adapter, adapter.owner.messages
        self.store.db.execute("CREATE TABLE IF NOT EXISTS callback_tickets(token TEXT PRIMARY KEY,robot TEXT NOT NULL,expires REAL NOT NULL,used INTEGER NOT NULL,published INTEGER NOT NULL,operation_id TEXT,body TEXT NOT NULL)")
        self.store.db.execute("CREATE INDEX IF NOT EXISTS callback_ticket_expiry ON callback_tickets(expires)")
        self.store.db.commit()

    def _config(self, route):
        sender = self.store.target(route)["sender"] if route.scene == "dm" else None
        return self.adapter.owner.context.get_config(str(route.public_session(self.adapter.identity.platform_id, sender=sender)))

    def _settings(self):
        self.adapter.check_generation()
        value = self.adapter.owner.store.get(self.adapter.identity.settings_key)
        if not value["applied"].get("extensions", {}).get("keyboard_enabled", False):
            raise V2Error("keyboard_disabled", "Enable QQ V2 keyboards before issuing callback buttons.", status=403)
        return value

    def _plugin(self, binding, route):
        plugin = next((p for p in self.adapter.owner.context.get_all_stars()
                       if p.star_cls is binding.star and p.plugin_id == binding.plugin_id and p.activated), None)
        if plugin is None or not callable(getattr(binding.handle, "on_button", None)):
            raise V2Error("callback_unavailable", "The bound plugin has no live button service.", status=409)
        if not _plugin_enabled(self._config(route), plugin):
            raise V2Error("callback_unavailable", "Callback plugin is disabled for this session.", status=403)
        return plugin

    def _filter_policy(self, plugin, full_name):
        if full_name is None:
            return (), None
        handler = star_handlers_registry.get_handler_by_full_name(text_id(full_name))
        if (handler is None or not handler.enabled or handler.event_type != EventType.AdapterMessageEvent
                or handler.handler_module_path != plugin.module_path or full_name not in plugin.star_handler_full_names
                or type(handler.handler) is not functools.partial
                or any(isinstance(item, (CommandFilter, CommandGroupFilter)) for item in handler.event_filters)):
            raise V2Error("callback_unavailable", "Specify a live non-command filter handler owned by the consumer.", status=409)
        filters = tuple(handler.event_filters)
        fingerprint = binding_fingerprint(plugin, handler, [], [id(handler), *map(id, filters)])
        if fingerprint is None:
            raise V2Error("callback_unavailable", "Filter handler no longer belongs to the bound Star.", status=409)
        return filters, fingerprint

    def _contract(self, body, *, session_route=None):
        settings = self._settings()
        identity = self.adapter.identity
        if body["platform"] != identity.platform_id or body["generation"] != identity.generation or body["revision"] != settings["applied_revision"]:
            raise V2Error("ticket_stale", "Callback platform, generation or settings changed.", status=409)
        route = SessionRoute.decode(body["route"])
        if route.robot != identity.robot or route.scene not in {"group", "c2c"}:
            raise V2Error("identity_mismatch", "Callback ticket belongs to another robot.", status=403)
        if "ticket_id" not in body:
            raise V2Error("ticket_stale", "This ticket has no consumer registration fingerprint.", status=409)
        runtime = self.adapter.owner.plugin_services.runtime
        binding = runtime.binding_for_ticket(body["plugin_id"], body["service_id"], body["ticket_id"])
        plugin = self._plugin(binding, session_route or route)
        filters, fingerprint = self._filter_policy(plugin, body["filter_handler"])
        if body["filter_binding"] != fingerprint:
            raise V2Error("ticket_stale", "Callback filter registration changed.", status=409)
        return route, binding, filters

    def issue(self, route, actor, owner_token, *, label, data=None, audience="actor", permission="member",
              filter_handler=None):
        settings = self._settings()
        if route.robot != self.adapter.identity.robot or route.scene not in {"group", "c2c"}:
            raise unsupported("Callbacks require an owned group/C2C event route.")
        actor = text_id(actor)
        if not isinstance(label, str) or not 1 <= len(label) <= 10 or audience not in ("actor", "all"):
            raise V2Error("invalid_callback", "Use a short button label and an explicit actor or all audience.")
        if type(permission) is not str or permission not in COMMAND_PERMISSION_TYPES:
            raise V2Error("invalid_callback", "Use a named AstrBot button permission.")
        runtime = self.adapter.owner.plugin_services.runtime
        binding = runtime.binding({"owner_token": owner_token})
        if data is not None:
            try:
                encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
                size = len(encoded.encode())
            except (TypeError, ValueError, RecursionError):
                raise V2Error("invalid_callback", "Callback data must be bounded JSON.") from None
            if size > 2048:
                raise V2Error("invalid_callback", "Callback data exceeds 2 KiB.")
            if binding.token in encoded:
                raise V2Error("invalid_callback", "Callback data cannot contain its consumer credential.")
            data = json.loads(encoded)
        plugin = self._plugin(binding, route)
        _, fingerprint = self._filter_policy(plugin, filter_handler)
        wire = {"type": 0, "specify_user_ids": [actor]} if audience == "actor" else {"type": 2}
        body = {"platform": self.adapter.identity.platform_id, "generation": self.adapter.identity.generation,
                "route": route.encode(), "actor": actor, "audience": audience, "ticket_id": binding.ticket_id,
                "plugin_id": binding.plugin_id, "service_id": binding.service_id, "permission": permission,
                "filter_handler": filter_handler, "filter_binding": fingerprint,
                "revision": settings["applied_revision"], "data": data}
        token = "qv2cb." + secrets.token_urlsafe(24)
        with self.store.transaction():
            self.store.db.execute("DELETE FROM callback_tickets WHERE expires<=?", (self.store.now(),))
            if self.store.db.execute("SELECT count(*) FROM callback_tickets WHERE robot=?", (robot_key(route.robot),)).fetchone()[0] >= CALLBACK_TICKET_CAPACITY:
                raise V2Error("ticket_capacity", "Callback tickets reached their bounded capacity.", status=429)
            self.store.db.execute("INSERT INTO callback_tickets VALUES(?,?,?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), robot_key(route.robot), self.store.now() + settings["applied"]["extensions"].get("ticket_ttl", 120), 0, 0, None, json.dumps(body, ensure_ascii=False)))
        return {"id": secrets.token_hex(6), "render_data": {"label": label, "visited_label": label, "style": 1},
                "action": {"type": 1, "permission": wire, "data": token}}

    def _lookup(self, token):
        if not isinstance(token, str) or not token.startswith("qv2cb.") or len(token) > 80:
            raise V2Error("unowned_callback", "Callback is not an issued button ticket.", status=404)
        key = hashlib.sha256(token.encode()).hexdigest()
        row = self.store.db.execute("SELECT * FROM callback_tickets WHERE token=? AND robot=?", (key, robot_key(self.adapter.identity.robot))).fetchone()
        if not row or row["used"] or row["expires"] <= self.store.now():
            raise V2Error("ticket_unavailable", "Callback ticket expired or was consumed.", status=409)
        return key, row, json.loads(row["body"])

    def validate(self, route, token, permission=None, *, allow_published=False, operation_id=None):
        _, row, body = self._lookup(token)
        if row["published"] and (not allow_published or row["operation_id"] != operation_id):
            raise V2Error("ticket_already_published", "Callback ticket cannot be attached to another message.", status=409)
        expected, _, _ = self._contract(body)
        if route != expected:
            raise V2Error("ticket_scope_mismatch", "Callback button cannot cross event routes.", status=403)
        wire = {"type": 0, "specify_user_ids": [body["actor"]]} if body["audience"] == "actor" else {"type": 2}
        if permission is not None and permission != wire:
            raise V2Error("ticket_scope_mismatch", "Callback wire permission differs from the local ticket.", status=403)

    def publish(self, actions, operation_id):
        with self.store.transaction():
            changed = []
            for token, _, group_id in actions:
                key = hashlib.sha256(token.encode()).hexdigest()
                row = self.store.db.execute("SELECT used,published,operation_id FROM callback_tickets WHERE token=? AND robot=?",
                                            (key, robot_key(self.adapter.identity.robot))).fetchone()
                if not row or row["used"] or row["operation_id"] not in (None, operation_id):
                    raise V2Error("ticket_already_published", "Callback ticket is bound to another send operation.", status=409)
                changed.append(not row["published"])
                # Bind the group from the validated card, never from the incoming click.
                self.store.db.execute(
                    "UPDATE callback_tickets SET published=1,operation_id=?,"
                    "body=CASE WHEN published=1 OR ? IS NULL THEN body ELSE json_set(body,'$.group_id',?) END "
                    "WHERE token=?", (operation_id, group_id, group_id, key))
        return all(changed)

    def revoke(self, tokens, *, definite=False, operation_id=None):
        if self.store.closed:
            return
        with self.store.transaction():
            clause = " AND operation_id=?" if definite else " AND published=0"
            args = ((hashlib.sha256(t.encode()).hexdigest(), operation_id) if definite
                    else (hashlib.sha256(t.encode()).hexdigest(),) for t in tokens)
            self.store.db.executemany("DELETE FROM callback_tickets WHERE token=? AND used=0" + clause, args)

    def _check_click(self, token, event):
        _, row, body = self._lookup(token)
        route, _, _ = self._contract(body)
        if (route.scene, route.target) != (event.scene, event.target) or body["audience"] == "actor" and event.actor != body["actor"]:
            raise V2Error("ticket_scope_mismatch", "Callback actor or destination changed.", status=403)
        if not row["published"]:
            raise V2Error("ticket_unpublished", "Button was not submitted for delivery.", status=409)
        return body

    def _consume(self, token):
        with self.store.transaction():
            # Another click may have won, or the ticket expired, during async admission.
            key, row, body = self._lookup(token)
            if group_id := body.get("group_id"):
                # Clients can submit both choices. Consume the whole group before dispatch.
                self.store.db.execute(
                    "UPDATE callback_tickets SET used=1 WHERE robot=? AND operation_id=? "
                    "AND published=1 AND used=0 AND json_extract(body,'$.group_id')=?",
                    (row["robot"], row["operation_id"], group_id))
            else:
                self.store.db.execute("UPDATE callback_tickets SET used=1 WHERE token=? AND used=0", (key,))

    async def dispatch(self, event, token):
        body = self._check_click(token, event)
        projected = CallbackEvent(self.adapter, event)
        source = projected.bot._source
        try:
            config = self._config(projected.route)
            projected.role = "admin" if event.actor in config.get("admins_id", []) else "member"
            if not _session_enabled(config, projected.unified_msg_origin, projected.get_group_id()):
                raise V2Error("callback_session_disabled", "The host disabled this session.", status=403)
            settings = {**DEFAULT_CONFIG["platform_settings"], **config.get("platform_settings", {})}
            gate = WhitelistCheckStage()
            await gate.initialize(SimpleNamespace(astrbot_config={"platform_settings": settings}))
            await gate.process(projected)
            if projected.is_stopped():
                raise V2Error("callback_session_denied", "The host session allowlist denied this callback.", status=403)
            _, binding, filters = self._contract(body, session_route=projected.route)
            projected.set_extra("_session_isolated", self.adapter.session_isolated)
            projected.set_extra("qq_button_data", copy.deepcopy(body["data"]))
            permission = PermissionTypeFilter(COMMAND_PERMISSION_TYPES[body["permission"]])
            try:
                allowed = all(item.filter(projected, config) is True for item in (permission, *filters))
            except Exception:
                raise V2Error("callback_filtered", "Callback host filter evaluation failed.", status=403) from None
            if not allowed:
                raise V2Error("callback_filtered", "The click did not pass its host permission or filter.", status=403)
            if filters:
                self._contract(body, session_route=source.route)
            self._consume(token)
            self.store.register_event_source(source)
            await self.adapter.owner.plugin_services.events._dispatch_button(
                self.adapter, binding, event, source, body["data"])
            return "finished_unconfirmed"
        finally:
            projected.cleanup_temporary_local_files()
