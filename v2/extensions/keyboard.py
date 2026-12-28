"""Short-lived, actor-bound keyboard tickets; only approved host handlers may run."""
import copy
import hashlib
import json
import secrets
from dataclasses import dataclass

from astrbot.core.message.components import ActionRow, Button
from astrbot.core.platform.button_interaction import decode_button_callback
from qq_v2_sdk import V2Error, unsupported

from ..commands import collect_catalog
from ..help import menu_command, permitted
from ..messaging.cards import portable_keyboard
from ..messaging.store import robot_key
from ..models import SessionRoute, text_id

KEYBOARD_TICKET_CAPACITY = 4096

MENU_NAVIGATE_HANDLER = "qq-v2-menu-navigate"


class TicketStore:
    def __init__(self, adapter, *, catalog_provider=None):
        self.adapter, self.store = adapter, adapter.owner.messages
        self.catalog_provider = catalog_provider
        self.store.db.execute("CREATE TABLE IF NOT EXISTS keyboard_tickets(token TEXT PRIMARY KEY,robot TEXT,expires REAL,used INTEGER,body TEXT)")
        self.store.db.commit()

    def config(self, route):
        sender = self.store.target(route)["sender"] if route.scene == "dm" else None
        return self.adapter.owner.context.get_config(str(route.public_session(self.adapter.identity.platform_id, sender=sender)))

    def catalog(self, route):
        return self.catalog_provider(route) if self.catalog_provider else collect_catalog(self.config(route), route.scene, context=self.adapter.owner.context)

    def settings(self):
        self.adapter.check_generation()
        value = self.adapter.owner.store.get(self.adapter.identity.settings_key)
        if not value["applied"].get("extensions", {}).get("keyboard_enabled", False):
            raise V2Error("keyboard_disabled", "Keyboard cards require the explicit advanced switch.", status=403)
        return value

    def issue(self, route, actor, node, command, intent, version):
        value = self.settings()
        if route.robot != self.adapter.identity.robot or route.scene not in {"group", "c2c"}:
            raise unsupported("Owned callback cards have a verified contract only for group/C2C.")
        text_id(actor)
        if not isinstance(command, str) or not 1 <= len(command) <= 100 or intent not in {"navigate", "confirm", "execute"}:
            raise V2Error("invalid_keyboard_command", "Keyboard commands must be complete bounded invocations.")
        if intent == "navigate":
            if (not isinstance(node, dict) or type(node.get("command")) is not str or not node["command"]
                    or not command.startswith(node["command"] + " kb ")
                    or not command[len(node["command"]) + 4:].strip()):
                raise V2Error("invalid_keyboard_command", "Navigation must target a kb menu query.")
            handler, binding = MENU_NAVIGATE_HANDLER, None
        else:
            if (not value["applied"]["extensions"].get("keyboard_execute") or node["parameters"]
                    or node["group"] or command != node["command"]):
                raise unsupported("Execution is opt-in and restricted to complete no-argument leaf commands.")
            if not node.get("binding"):
                raise V2Error("command_unavailable", "The command source is unavailable.", status=409)
            handler, binding = node["id"], node["binding"]
        expires = self.store.now() + value["applied"]["extensions"].get("ticket_ttl", 120)
        body = {"platform": self.adapter.identity.platform_id, "generation": self.adapter.identity.generation,
                "route": route.encode(), "actor": actor, "handler": handler, "binding": binding,
                "command": command, "node_command": node["command"], "intent": intent,
                "revision": value["applied_revision"], "catalog_version": version}
        token = "qv2." + secrets.token_urlsafe(24)
        with self.store.transaction():
            self.store.db.execute("DELETE FROM keyboard_tickets WHERE expires<=?", (self.store.now(),))
            if self.store.db.execute("SELECT count(*) FROM keyboard_tickets").fetchone()[0] >= KEYBOARD_TICKET_CAPACITY:
                raise V2Error("ticket_capacity", "Keyboard tickets reached their bounded capacity.", status=429)
            self.store.db.execute("INSERT INTO keyboard_tickets VALUES(?,?,?,?,?)", (hashlib.sha256(token.encode()).hexdigest(), robot_key(route.robot), expires, 0, json.dumps(body)))
        return token

    def check_contract(self, body):
        value = self.settings()
        identity = self.adapter.identity
        if body["platform"] != identity.platform_id or body["generation"] != identity.generation or body["revision"] != value["applied_revision"]:
            raise V2Error("ticket_stale", "Keyboard generation or applied settings changed.", status=409)
        route = SessionRoute.decode(body["route"])
        if route.robot != identity.robot:
            raise V2Error("identity_mismatch", "Keyboard belongs to another robot.", status=403)
        catalog = self.catalog(route)
        if catalog["version"] != body["catalog_version"]:
            raise V2Error("ticket_command_changed", "The command source, scope or permissions changed.", status=409)
        if body["intent"] == "navigate":
            menu_cmd = menu_command(catalog)
            cmd = body.get("command")
            if (body.get("handler") != MENU_NAVIGATE_HANDLER or body.get("binding") is not None
                    or body.get("node_command") != menu_cmd or type(cmd) is not str
                    or not cmd.startswith(menu_cmd + " kb ") or not cmd[len(menu_cmd) + 4:].strip()):
                raise V2Error("ticket_command_changed", "The menu navigation target changed.", status=409)
            return route
        nodes = [n for n in catalog["nodes"] if n["id"] == body["handler"]]
        admin = body["actor"] in self.config(route).get("admins_id", [])
        if (len(nodes) != 1 or not permitted(nodes[0], route.scene, admin)
                or nodes[0]["binding"] != body["binding"] or nodes[0]["command"] != body["node_command"]):
            raise V2Error("ticket_command_changed", "The command source, scope or permissions changed.", status=409)
        node = nodes[0]
        if not value["applied"]["extensions"].get("keyboard_execute") or node["parameters"] or node["group"] or body["command"] != node["command"]:
            raise V2Error("ticket_command_changed", "Execution is disabled or now requires explicit parameters.", status=409)
        return route

    def redeem(self, token, event, *, consume=True):
        if not isinstance(token, str) or not token.startswith("qv2.") or len(token) > 80:
            raise V2Error("unowned_callback", "This callback is not an owned command ticket.", status=404)
        hashed = hashlib.sha256(token.encode()).hexdigest()
        with self.store.transaction():
            row = self.store.db.execute("SELECT * FROM keyboard_tickets WHERE token=? AND robot=?", (hashed, robot_key(self.adapter.identity.robot))).fetchone()
            if not row or row["used"] or row["expires"] <= self.store.now():
                raise V2Error("ticket_unavailable", "Keyboard ticket expired, changed or was already consumed.", status=409)
            body = json.loads(row["body"])
            route = self.check_contract(body)
            if (route.scene, route.target, body["actor"]) != (event.scene, event.target, event.actor):
                raise V2Error("ticket_scope_mismatch", "Keyboard click does not match its actor and target.", status=403)
            if consume:
                self.store.db.execute("UPDATE keyboard_tickets SET used=1 WHERE token=?", (hashed,))
            return body

    def revoke(self, tokens):
        if self.store.closed:
            return
        with self.store.transaction():
            self.store.db.executemany("DELETE FROM keyboard_tickets WHERE token=? AND used=0", ((hashlib.sha256(token.encode()).hexdigest(),) for token in tokens))


@dataclass
class OwnedKeyboard:
    service: TicketStore
    route: SessionRoute
    actor: str
    revision: int
    generation: str
    body: dict
    tokens: list

    def validate(self, route):
        settings = self.service.settings()
        if (route.robot != self.service.adapter.identity.robot or route != self.route
                or self.generation != self.service.adapter.identity.generation or self.revision != settings["applied_revision"]):
            raise V2Error("keyboard_scope_mismatch", "Keyboard cannot cross routes, generations or applied versions.", status=409)
        content = self.body.get("content") if isinstance(self.body, dict) else None
        rows = content.get("rows") if isinstance(content, dict) else None
        if not isinstance(rows, list) or not 1 <= len(rows) <= 5:
            raise V2Error("keyboard_limit", "Use 1..5 keyboard rows.")
        ids = set()
        for row in rows:
            buttons = row.get("buttons") if isinstance(row, dict) else None
            if not isinstance(buttons, list) or not 1 <= len(buttons) <= 5:
                raise V2Error("keyboard_limit", "Use 1..5 buttons in every row.")
            for button in buttons:
                if not isinstance(button, dict) or not isinstance(button.get("render_data"), dict) or not isinstance(button.get("action"), dict):
                    raise V2Error("invalid_keyboard", "Keyboard buttons require render and action objects.")
                render, action = button["render_data"], button["action"]
                if (not isinstance(button.get("id"), str) or button["id"] in ids or not isinstance(render.get("label"), str)
                        or not 1 <= len(render["label"]) <= 10 or type(render.get("style")) is not int or render["style"] not in {0, 1, 3, 4}):
                    raise V2Error("invalid_keyboard", "Keyboard IDs, labels or official styles are invalid.")
                ids.add(button["id"])
                permission = action.get("permission")
                if (type(action.get("type")) is not int or action["type"] not in {1, 2}
                        or action.get("enter", False) is not False or not isinstance(permission, dict)):
                    raise V2Error("invalid_keyboard", "Owned keyboards carry callbacks or prefill commands and cannot auto-enter.")
                if action["type"] == 2:
                    if permission != {"type": 0, "specify_user_ids": [self.actor]}:
                        raise V2Error("keyboard_scope_mismatch", "Prefill buttons belong to the issuing actor.", status=403)
                    continue
                # Portable callbacks carry the owned ticket inside the host button token; the actor is checked by redeem.
                if permission != {"type": 2}:
                    raise V2Error("keyboard_scope_mismatch", "Portable buttons never name explicit users.", status=403)
                try:
                    action_id, token = decode_button_callback(action.get("data"), allow_expired=True)
                except ValueError:
                    raise V2Error("invalid_keyboard", "Callback data is not a host portable button token.") from None
                if action_id != button["id"] or not isinstance(token, str) or token not in self.tokens:
                    raise V2Error("invalid_keyboard", "Callback data must be owned by this card.")
                record = self.service.store.db.execute("SELECT expires,used,body FROM keyboard_tickets WHERE token=?",
                                                       (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
                if not record or record["used"] or record["expires"] <= self.service.store.now():
                    raise V2Error("ticket_unavailable", "A keyboard ticket is no longer publishable.", status=409)
                ticket = json.loads(record["body"])
                if ticket["actor"] != self.actor or self.service.check_contract(ticket) != route:
                    raise V2Error("keyboard_scope_mismatch", "Keyboard ticket does not match its actor or route.", status=403)
        return copy.deepcopy(self.body)

    def revoke(self):
        self.service.revoke(self.tokens)


def make_keyboard(service, event, catalog, page, *, confirmation=None):
    """Build one owned keyboard from the event route and sender."""
    return build_owned_keyboard(
        service, event.route, event.get_sender_id(), catalog, page, confirmation=confirmation)


def build_owned_keyboard(service, route, actor, catalog, page, *, confirmation=None):
    """Build one owned keyboard for a verified route and actor."""
    settings = service.settings()
    nodes = {node["id"]: node for node in catalog["nodes"]}
    menu_cmd = menu_command(catalog)
    menu = {"command": menu_cmd}
    ttl = settings["applied"]["extensions"].get("ticket_ttl", 120)
    native_style = 1 if page["layout"]["style"] == "heading" else 0
    style = Button.Style.SUCCESS if native_style else Button.Style.DEFAULT
    entries, tokens = [], []
    def prefill(label, command):
        if not command or len(command) > 100:
            return
        entries.append({"id": str(len(entries)),
                        "render_data": {"label": label[:10], "visited_label": label[:10], "style": native_style},
                        "action": {"type": 2, "permission": {"type": 0, "specify_user_ids": [actor]},
                                   "data": command, "enter": False, "unsupport_tips": "请使用文本帮助"}})
    def callback(label, command, node, intent):
        if not command or len(command) > 100:
            return
        token = service.issue(route, actor, node, command, intent, catalog["version"])
        tokens.append(token)
        entries.append(Button(id=str(len(entries)), label=label[:10], style=style,
                              action=Button.CallbackAction(data=token)))
    try:
        if confirmation:
            node = nodes[confirmation["handler"]]
            callback("确认执行", node["command"], node, "execute")
            callback("返回首页", menu_cmd + " kb home 0", menu, "navigate")
        else:
            prefix = menu_cmd + (" md " if page["markdown"] else " ")
            for item in page["items"]:
                command = item["command"]
                if not command:
                    continue
                node = nodes.get(item["id"])
                if node and command == node["command"]:
                    prefill("预填指令", command)
                    if settings["applied"]["extensions"].get("keyboard_execute") and not node["parameters"] and not node["group"]:
                        callback("请求执行", command, node, "confirm")
                else:
                    if not command.startswith(prefix):
                        raise V2Error("invalid_keyboard_command", "Navigation must come from the real menu.")
                    callback(item["label"], menu_cmd + " kb " + command[len(prefix):], menu, "navigate")
            for label, command in page.get("navigation", []):
                if not command.startswith(prefix):
                    raise V2Error("invalid_keyboard_command", "Navigation must come from the real menu.")
                callback(label, menu_cmd + " kb " + command[len(prefix):], menu, "navigate")
        columns = page["layout"]["columns"]
        if len(entries) > columns * 5 or not entries:
            raise V2Error("keyboard_limit", "Navigation and confirmation must fit the real button budget.")
        rows = []
        for start in range(0, len(entries), columns):
            chunk = entries[start:start + columns]
            portable = [item for item in chunk if isinstance(item, Button)]
            wire = (portable_keyboard([ActionRow(buttons=portable, action_timeout=ttl)])["content"]["rows"][0]["buttons"]
                    if portable else [])
            converted = iter(wire)
            rows.append({"buttons": [next(converted) if isinstance(item, Button) else item for item in chunk]})
        body = {"content": {"rows": rows}}
        return OwnedKeyboard(service, route, actor, settings["applied_revision"], service.adapter.identity.generation, body, tokens)
    except BaseException:
        service.revoke(tokens)
        raise


async def handle_owned_button(event):
    """Send one owned portable click into the ticket lane; every other button is left alone."""
    from .callbacks import PortableButtonEvent

    if not isinstance(event, PortableButtonEvent):
        return
    dispatcher = getattr(getattr(event.bot, "_state", None), "extensions", None)
    if dispatcher is None:
        return
    await dispatcher.handle_owned_click(event)
