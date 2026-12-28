"""Authenticated, instance-scoped local configuration and preview API."""

import asyncio
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from types import SimpleNamespace

from typing import Any
from astrbot.api import logger
from astrbot.api.web import json_response, request
from qq_v2_sdk import V2Error, unsupported
from qq_v2_sdk.transport.webhook import bounded_body

from . import PLATFORM_TYPES, PLUGIN_NAME
from .commands import (
    capture_bindings,
    collect_catalog,
    layout_preview,
    panel_preview,
    routed_configs,
)
from .connection_config import normalize_connection
from .host_auth import require_admin
from .models import SCENES, InstanceKey
from .panels import export_panel_snapshot
from .settings import DEFAULTS, merge_patch, validate_settings

FLAGS = {"webui_enabled": True, "remote_menu_sync": False}


def log_control_error(operation, code, status, *, unexpected=False, error_type=None):
    if unexpected:
        logger.error("qq-v2 control unexpected operation=%s code=%s status=%s type=%s",
                     operation, code, status, error_type or "Exception")
        return
    logger.warning("qq-v2 control error operation=%s code=%s status=%s", operation, code, status)


def history_time(value, name):
    if value in (None, ""):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            raise V2Error("invalid_request", f"{name} must be a unix timestamp.")
    if type(value) not in (int, float):
        raise V2Error("invalid_request", f"{name} must be a unix timestamp.")
    return float(value)


def history_search_params(params):
    q = params.get("q")
    if q in (None, ""):
        q = params.get("keyword")
    return q or None, params.get("message_id") or None


class ControlAPI:
    def __init__(self, owner):
        self.owner = owner
        self.routes = []
        self.secret = secrets.token_bytes(32)
        self.lock = asyncio.Lock()
        self.active = 0

    def flags(self):
        return {k: self.owner.config.get(k, default) is True for k, default in FLAGS.items()}

    def fingerprint(self, value):
        return hmac.new(self.secret, json.dumps(value, sort_keys=True).encode(), hashlib.sha256).hexdigest()

    def csrf(self, username, expires=None):
        expires = int(time.time()) + 900 if expires is None else expires
        signature = self.fingerprint([username, expires, "control"])
        return f"{expires}.{signature}"

    def check_csrf(self, username, token):
        try:
            expiry = int(token.split(".", 1)[0])
            if not time.time() < expiry <= time.time() + 901 or not hmac.compare_digest(token, self.csrf(username, expiry)):
                raise ValueError
        except (ValueError, AttributeError, TypeError):
            raise V2Error("csrf_expired", "Reload the page to obtain a management confirmation token.", status=403)

    def register(self):
        for path, method, operation in (("bootstrap", "GET", "bootstrap"), ("config", "GET", "get"),
                                       ("commands", "GET", "commands"), ("config/mutate", "POST", "mutate"),
                                       ("preview", "POST", "preview"), ("flags", "POST", "flags"),
                                       ("connection", "GET", "connection"), ("connection/save", "POST", "connection_save"),
                                       ("connection/reload", "POST", "connection_reload"),
                                       ("panels/plan", "POST", "panel_plan"), ("panels/enable", "POST", "panel_enable"),
                                       ("panels/sync", "POST", "panel_sync"), ("panels/disable", "POST", "panel_disable"),
                                       ("panels/status", "GET", "panel_status"), ("panels/export", "GET", "panel_export"),
                                       ("inbox/retained", "GET", "inbox_retained"), ("inbox/discard", "POST", "inbox_discard"),
                                       ("history/status", "GET", "history_status"), ("history/query", "GET", "history_query"),
                                       ("history/message", "GET", "history_message"), ("history/policy", "POST", "history_policy"),
                                       ("history/integrity", "POST", "history_integrity"),
                                       ("history/checkpoint", "POST", "history_checkpoint"),
                                       ("history/export", "POST", "history_export"),
                                       ("history/delete", "POST", "history_delete"),
                                       ("history/purge", "POST", "history_purge"),
                                       ("profile/status", "GET", "profile_status"),
                                       ("profile/policy", "POST", "profile_policy"),
                                       ("state/status", "GET", "state_status"),
                                       ("state/policy", "POST", "state_policy"),
                                       ("onboarding/start", "POST", "onboarding_start"), ("onboarding/status", "POST", "onboarding_status"),
                                       ("onboarding/cancel", "POST", "onboarding_cancel"), ("onboarding/commit", "POST", "onboarding_commit")):
            route = f"/{PLUGIN_NAME}/{path}"
            if any(api[0] == route for api in self.owner.context.registered_web_apis):
                raise V2Error("route_conflict", "Another owner already registered the management route.", status=409)

            async def handler(_operation=operation):
                return await self.handle(_operation)

            self.owner.context.register_web_api(route, handler, [method], "QQ V2 local control")
            self.routes.append(handler)

    def close(self):
        apis = self.owner.context.registered_web_apis
        apis[:] = [api for api in apis if all(api[1] is not h for h in self.routes)]
        self.routes.clear()
        self.secret = b""

    def platform(self, platform_id):
        matches = [c for c in self.owner.context.get_config().get("platform", []) if c.get("id") == platform_id]
        if len(matches) != 1 or matches[0].get("type") not in PLATFORM_TYPES:
            raise V2Error("instance_not_owned", "Target is not a unique V2 platform configuration.", status=404)
        config = matches[0]
        identity = InstanceKey.from_config(config)
        return config, identity, self.fingerprint(config)

    def view(self, platform_id):
        config, identity, fingerprint = self.platform(platform_id)
        state = self.owner.store.get(identity.settings_key)
        instance = next((i for i in self.owner.instances if i.identity.platform_id == platform_id), None)
        remote = {scene: self.owner.panels.state(SimpleNamespace(identity=identity), scene) for scene in SCENES} if self.owner.panels else {}
        if instance:
            try:
                audit = self.owner.messages.delivery_audit(instance.identity.robot)
            except (sqlite3.Error, V2Error) as exc:
                logger.warning("qq-v2 control audit unavailable platform=%s type=%s", platform_id, type(exc).__name__)
                audit = {"available": False, "summary": {}, "operations": [], "debug_log": [], "retry_count_total": 0}
            runtime = {**instance.runtime_status(), "delivery_audit": audit}
        else:
            runtime = {"state": "not_loaded"}
        raw_audit = runtime.get("delivery_audit")
        audit: dict[str, Any] = raw_audit if isinstance(raw_audit, dict) else {}
        extension_operations = []
        extension_events = []
        extension_state_available = True
        if instance:
            try:
                extension_operations = self.owner.extension_state.safe_recent(instance.identity.robot)
            except sqlite3.Error as exc:
                extension_state_available = False
                logger.warning("qq-v2 control extension operations unavailable platform=%s type=%s", platform_id, type(exc).__name__)
            try:
                extension_events = instance.extensions.records(10)
            except sqlite3.Error as exc:
                extension_state_available = False
                logger.warning("qq-v2 control extension events unavailable platform=%s type=%s", platform_id, type(exc).__name__)
        return {**state, "platform_id": platform_id, "fingerprint": fingerprint,
                "identity": {"appid": identity.robot.appid, "environment": identity.robot.environment},
                "credentials_configured": bool(config.get("secret")), "enabled": bool(config.get("enable")),
                "connection": {"transport": identity.transport, "intents": identity.intents, "shard": identity.shard},
                "runtime": runtime, "runtime_state": runtime.get("state", "not_loaded"),
                "remote_state": remote, "panel_worker_error": self.owner.panels.last_error if self.owner.panels else None,
                "extension_state": {"available": extension_state_available, "events": extension_events, "last_error": instance.extensions.last_error,
                    "operations": extension_operations,
                    "audit_summary": audit["summary"],
                    "debug_log": audit["debug_log"],
                    "stream_cleanup_error": getattr(instance.streaming, "last_cleanup_error", None),
                    "media_pending": len(instance.media.tasks), "stream_pending": len(instance.streaming.tasks)} if instance else {"state": "not_loaded"},
                "versions": self.owner.store.versions(identity.settings_key)}

    async def handle(self, operation):
        if self.active >= 16:
            log_control_error(operation, "control_capacity", 429)
            return json_response({"status": "error", "code": "control_capacity"}, status_code=429)
        self.active += 1
        try:
            if self.owner.stopping:
                raise V2Error("service_stopped", "Plugin is stopped.", status=503)
            username = require_admin(self.owner.context)
            if not self.flags()["webui_enabled"]:
                raise V2Error("webui_disabled", "Enable WebUI from the host plugin settings.", status=403)
            body = {}
            if request.method == "POST":
                current = request._get_current()
                raw = await bounded_body(getattr(current, "_request", current), 256 * 1024)
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise V2Error("invalid_request", "Expected a JSON object.")
                self.check_csrf(username, body.get("csrf"))
            if operation.startswith(("connection", "onboarding_")):
                result = await self.dispatch_connection(operation, username, body)
            elif operation.startswith("panel_"):
                result = await self.dispatch_panels(operation, body)
            else:
                async with self.lock:
                    if self.owner.stopping:
                        raise V2Error("service_stopped", "Plugin is stopped.", status=503)
                    result = self.dispatch(operation, username, body)
            return json_response(result, headers={"Cache-Control": "no-store"})
        except V2Error as exc:
            log_control_error(operation, exc.code, exc.status)
            return json_response({**exc.as_dict(), "status": "error"}, status_code=exc.status)
        except sqlite3.Error:
            log_control_error(operation, "storage_unavailable", 503)
            return json_response({"status": "error", "code": "storage_unavailable", "message": "Local storage is unavailable; inspect retained operation state before retrying any write."}, status_code=503)
        except (ValueError, TypeError, RecursionError):
            log_control_error(operation, "invalid_request", 400)
            return json_response({"status": "error", "code": "invalid_request", "message": "Invalid request data."}, status_code=400)
        except TimeoutError:
            log_control_error(operation, "control_timeout", 503)
            return json_response({"status": "error", "code": "control_timeout", "message": "Management request timed out; read current state before retrying."}, status_code=503)
        except Exception as exc:
            log_control_error(operation, "control_internal_error", 500, unexpected=True, error_type=type(exc).__name__)
            return json_response({"status": "error", "code": "control_internal_error", "message": "Management request failed; inspect current state before retrying."}, status_code=500)
        finally:
            self.active -= 1

    async def dispatch_panels(self, operation, body):
        platform_id = body.get("platform_id") if request.method == "POST" else request.query.get("platform_id")
        config, identity, fingerprint = self.platform(platform_id)
        if operation == "panel_export":
            return export_panel_snapshot(self.owner, platform_id, identity)
        scene = body.get("scene", "group") if request.method == "POST" else request.query.get("scene", "group")
        if scene not in SCENES:
            raise V2Error("invalid_scene", "Unknown panel scene.")
        if self.owner.panels is None:
            raise V2Error("service_stopped", "Panel synchronization is unavailable.", status=503)
        instance = next((i for i in self.owner.instances if i.identity.platform_id == platform_id and i.identity.robot == identity.robot), None)
        target = instance or SimpleNamespace(identity=identity)
        if operation == "panel_status":
            return self.owner.panels.state(target, scene)
        if body.get("fingerprint") != fingerprint:
            raise V2Error("config_conflict", "Platform identity changed; reload first.", status=409)
        options = {"target_type": body.get("target_type", "all"), "targets": body.get("targets", []), "menu_only": body.get("menu_only", False)}
        if operation == "panel_plan":
            return self.owner.panels.plan(target, scene, **options)
        if instance is None:
            raise V2Error("instance_not_loaded", "Load this configured instance before managing its remote panels.", status=409)
        if operation == "panel_enable":
            return await self.owner.panels.enable(instance, scene, body.get("plan_fingerprint"), confirm=body.get("confirm"), **options)
        if operation == "panel_disable":
            return self.owner.panels.disable(instance, scene, confirm=body.get("confirm"))
        if operation == "panel_sync":
            if body.get("confirm") is not True:
                raise V2Error("confirmation_required", "Confirm reconciliation of this managed scope.")
            return await self.owner.panels.sync(instance, scene)
        raise unsupported()

    async def dispatch_connection(self, operation, username, body):
        platform_id = body.get("platform_id") if request.method == "POST" else request.query.get("platform_id")
        connections, onboarding = self.owner.connections, self.owner.onboarding
        if operation == "connection":
            return connections.view(platform_id)
        if operation == "connection_save":
            runtime_policy = body.get("runtime_policy")
            previous_identity = None
            if runtime_policy is not None:
                current_config, previous_identity, _ = self.platform(platform_id)
                patch = body.get("patch", {})
                if isinstance(patch, dict) and patch.get("appid", current_config.get("appid")) != current_config.get("appid"):
                    raise V2Error("runtime_policy_rebind_required", "Save the new identity and reload before saving runtime policy.", status=409)
                self.owner.store.validate_runtime_policy(previous_identity.settings_key, body.get("settings_revision"), runtime_policy)
            result = await connections.save(platform_id, body.get("fingerprint"), body.get("patch", {}),
                secret_action=body.get("secret_action", "keep"), secret=body.get("secret"), confirm=body.get("confirm"),
                confirm_identity=body.get("confirm_identity"), confirm_secret=body.get("confirm_secret"))
            if runtime_policy is None:
                return result
            _, current_identity, _ = self.platform(platform_id)
            try:
                settings = self.owner.store.apply_runtime_policy(
                    previous_identity.settings_key, body.get("settings_revision"), username, runtime_policy)
            except Exception as exc:
                logger.error("qq-v2 connection save partial platform=%s code=%s type=%s",
                             platform_id, getattr(exc, "code", "unknown"), type(exc).__name__)
                raise V2Error("settings_save_partial", "Connection saved but runtime policy was not applied; reload state before retrying.", status=503) from exc
            for instance in self.owner.instances:
                if instance.identity.settings_key == previous_identity.settings_key:
                    instance.local_settings = settings["applied"]
            # The console uses this as its next config snapshot. Its fingerprint
            # belongs to the menu API, not the connection editor.
            return {**result, "settings": self.view(platform_id)}
        if operation == "connection_reload":
            return await connections.reload(platform_id, body.get("fingerprint"), confirm=body.get("confirm"))
        if operation == "onboarding_start":
            return await onboarding.start(username, platform_id, body.get("fingerprint"), confirm=body.get("confirm"))
        if operation == "onboarding_status":
            return await onboarding.status(username, platform_id, body.get("ticket"), renew=body.get("renew") is True)
        if operation == "onboarding_cancel":
            return await onboarding.cancel(username, platform_id, body.get("ticket"))
        if operation == "onboarding_commit":
            return await onboarding.commit(username, platform_id, body.get("ticket"), body.get("commit_handle"),
                confirm=body.get("confirm"), confirm_identity=body.get("confirm_identity"), confirm_secret=body.get("confirm_secret"))
        raise unsupported()

    def dispatch_inbox(self, operation, username, body, identity, fingerprint):
        inbox, owner_key = self.owner.inbox, identity.settings_key
        if operation == "inbox_retained":
            expires = int(time.time()) + 60
            entries = inbox.retained_summary(owner_key)
            for entry in entries:
                entry["confirmation"] = self.fingerprint(["discard_retained", username, owner_key, fingerprint, expires, entry["receipt"], entry["version"]])
            return {"platform_id": identity.platform_id, "fingerprint": fingerprint, "expires": expires,
                    "entries": entries, "counts": inbox.diagnostics(owner_key)}
        if body.get("fingerprint") != fingerprint:
            raise V2Error("config_conflict", "Platform identity changed; inspect retained records again.", status=409)
        if body.get("confirm") is not True:
            raise V2Error("confirmation_required", "Explicitly confirm permanent discard of the selected retained events.")
        expires = body.get("expires")
        if type(expires) is not int or not time.time() < expires <= time.time() + 61:
            raise V2Error("inbox_snapshot_expired", "Inspect retained records again; confirmation has expired.", status=409)
        selected = body.get("entries")
        if not isinstance(selected, list) or not 1 <= len(selected) <= 256:
            raise V2Error("invalid_selection", "Select 1 to 256 retained records.")
        for entry in selected:
            if not isinstance(entry, dict) or type(entry.get("receipt")) is not int or not isinstance(entry.get("version"), str) or not isinstance(entry.get("confirmation"), str):
                raise V2Error("invalid_selection", "Invalid retained record confirmation.")
            expected = self.fingerprint(["discard_retained", username, owner_key, fingerprint, expires, entry["receipt"], entry["version"]])
            if not hmac.compare_digest(expected, entry["confirmation"]):
                raise V2Error("inbox_snapshot_changed", "Use the confirmation for this user, instance and record snapshot.", status=409)
        discarded = inbox.discard_retained(owner_key, selected)
        return {"discarded": discarded, "counts": inbox.diagnostics(owner_key)}

    def dispatch_profile(self, operation, username, body):
        store = getattr(self.owner, "profiles", None)
        if store is None or getattr(store, "closed", True):
            raise V2Error("profile_not_ready", "Profile store is not attached.", status=503)
        if operation == "profile_status":
            return store.policy_status()
        if body.get("confirm") is not True:
            raise V2Error("confirmation_required", "Confirm saving profile store settings.")
        result = store.save_policy(body.get("policy") or {})
        return {**result, **store.policy_status()}


    def dispatch_state(self, operation, body):
        store = getattr(self.owner, "messages", None)
        if store is None or getattr(store, "closed", True):
            raise V2Error("message_state_not_ready", "Message state is not attached.", status=503)
        if operation == "state_status":
            return store.policy_status()
        if body.get("confirm") is not True:
            raise V2Error("confirmation_required", "Confirm saving message-state settings.")
        result = store.save_policy(body.get("policy") or {})
        return {**result, **store.policy_status()}


    def _history_store(self):
        history = getattr(self.owner, "history", None)
        if history is None or history.closed:
            raise V2Error("history_not_ready", "Local message history is not attached.", status=503)
        return history

    def dispatch_history(self, operation, username, body, identity, fingerprint):
        history = self._history_store()
        owner = identity.settings_key
        scene = (body if request.method == "POST" else request.query).get("scene") if operation in {"history_query", "history_message"} else body.get("scene")
        if scene in ("", None):
            scene = None
        elif scene not in SCENES:
            raise V2Error("invalid_scene", "Unknown scene.")
        if operation == "history_status":
            return {"platform_id": identity.platform_id, "fingerprint": fingerprint, **history.status(owner)}
        if operation == "history_query":
            params = body if request.method == "POST" else request.query
            limit = params.get("limit", 50)
            if isinstance(limit, str) and limit.isdigit():
                limit = int(limit)
            since = history_time(params.get("since"), "since")
            until = history_time(params.get("until"), "until")
            q, message_id = history_search_params(params)
            rows = history.query(
                owner,
                message_id=message_id,
                scene=scene,
                target=params.get("target") or None,
                since=since,
                until=until,
                q=q or None,
                limit=limit,
            )
            return {
                "platform_id": identity.platform_id,
                "entries": rows,
                "search_mode": history.last_query_mode(),
                "search_pending": history.search_pending(owner),
            }
        if operation == "history_message":
            params = body if request.method == "POST" else request.query
            event = history.get_msg(owner, params.get("message_id"), scene=scene, target=params.get("target") or None)
            return {"platform_id": identity.platform_id, "event": event}
        if body.get("fingerprint") != fingerprint:
            raise V2Error("config_conflict", "Platform identity changed; reload first.", status=409)
        if operation == "history_integrity":
            return history.integrity()
        if body.get("confirm") is not True:
            raise V2Error("confirmation_required", "Confirm this message-history maintenance action.")
        if operation == "history_policy":
            result = history.save_policy(owner, body.get("policy") or {})
            return {"platform_id": identity.platform_id, **result, **history.status(owner)}
        if operation == "history_checkpoint":
            return history.checkpoint()
        if operation == "history_export":
            q, message_id = history_search_params(body)
            return history.export_rows(
                owner,
                scene=scene,
                target=body.get("target") or None,
                since=history_time(body.get("since"), "since"),
                until=history_time(body.get("until"), "until"),
                q=q,
                message_id=message_id,
                limit=body.get("limit", 1000) if type(body.get("limit", 1000)) is int else 1000,
            )
        if operation == "history_delete":
            if body.get("confirm_delete") is not True:
                raise V2Error("confirmation_required", "Confirm deletion of the selected message history range.")
            result = history.delete_range(
                owner,
                scene=scene,
                target=body.get("target") or None,
                since=history_time(body.get("since"), "since"),
                until=history_time(body.get("until"), "until"),
            )
            return {**result, **history.status(owner)}
        if operation == "history_purge":
            if body.get("confirm_text") != "DELETE_MESSAGE_HISTORY":
                raise V2Error("confirmation_required", "Type DELETE_MESSAGE_HISTORY to purge local message history.")
            result = history.purge(owner)
            return {**result, **history.status(owner)}
        raise unsupported()

    def dispatch(self, operation, username, body):
        if operation == "bootstrap":
            configs = self.owner.context.get_config().get("platform", [])
            return {"csrf": self.csrf(username), "flags": self.flags(), "flags_revision": self.fingerprint(self.flags()),
                    "instances": [{"id": c.get("id"), "appid": c.get("appid"), "environment": c.get("environment", "production")}
                                  for c in (normalize_connection(c) for c in configs if c.get("type") in PLATFORM_TYPES)],
                    "defaults": DEFAULTS, "phase": "P5", "remote_state": "opt_in_managed_panels"}
        if operation == "flags":
            if body.get("confirm") is not True:
                raise V2Error("confirmation_required", "Confirm the basic switch change.")
            if body.get("revision") != self.fingerprint(self.flags()):
                raise V2Error("config_conflict", "Basic switches changed; reload first.", status=409)
            patch = body.get("patch")
            if not isinstance(patch, dict):
                raise V2Error("invalid_settings", "Basic switch patch must be an object.")
            patch = {key: value for key, value in patch.items() if key in FLAGS}
            if any(type(v) is not bool for v in patch.values()):
                raise V2Error("invalid_settings", "Basic switches must be boolean.")
            if not patch:
                return {"flags": self.flags(), "revision": self.fingerprint(self.flags())}
            old = dict(self.owner.config)
            try:
                self.owner.config.update(patch)
                self.owner.config.save_config()
            except Exception as exc:
                self.owner.config.clear()
                self.owner.config.update(old)
                raise V2Error("config_save_failed", "Host switch save failed; reload to verify disk state.", status=503) from exc
            return {"flags": self.flags(), "revision": self.fingerprint(self.flags())}
        if operation in {"state_status", "state_policy"}:
            return self.dispatch_state(operation, body)
        if operation in {"profile_status", "profile_policy"}:
            return self.dispatch_profile(operation, username, body)
        platform_id = body.get("platform_id") if request.method == "POST" else request.query.get("platform_id")
        config, identity, fingerprint = self.platform(platform_id)
        if operation.startswith("history_"):
            return self.dispatch_history(operation, username, body, identity, fingerprint)
        if operation in {"inbox_retained", "inbox_discard"}:
            return self.dispatch_inbox(operation, username, body, identity, fingerprint)
        if operation == "get":
            return self.view(platform_id)
        scene = body.get("scene", "group") if request.method == "POST" else request.query.get("scene", "group")
        if scene not in SCENES:
            raise V2Error("invalid_scene", "Unknown scene.")
        cfgs = routed_configs(self.owner.context, identity, scene)
        scene_cfg = next((c for c in cfgs if isinstance(c, dict) and c.get("plugin_set") != []), cfgs[0])
        catalog = collect_catalog(scene_cfg, scene, context=self.owner.context)
        if operation == "commands":
            return catalog
        if body.get("fingerprint") != fingerprint:
            raise V2Error("config_conflict", "Host platform configuration changed; reload first.", status=409)
        current = self.owner.store.get(identity.settings_key)
        if body.get("revision") != current["revision"]:
            raise V2Error("config_conflict", "Draft changed; reload first.", status=409)
        if operation == "preview":
            settings = validate_settings(merge_patch(current["draft"], body.get("patch", {})))
            return {"panel": panel_preview(catalog, settings),
                    "card": layout_preview(catalog, settings, layer=body.get("layer", "home"), node=body.get("node"), page=body.get("page", 0))}
        action = body.get("operation")
        if action == "apply" and body.get("confirm") is not True:
            raise V2Error("confirmation_required", "Confirm local application; this does not publish to QQ.")
        bindings = capture_bindings(
            self.owner.context, self.owner.store, identity, current["draft"],
            confirm=body.get("confirm_bindings")) if action == "apply" else None
        state = self.owner.store.mutate(identity.settings_key, body.get("revision"), username,
                                        operation=action, patch=body.get("patch"), restore_revision=body.get("restore_revision"), bindings=bindings)
        if action == "apply":
            for instance in self.owner.instances:
                if instance.identity.settings_key == identity.settings_key:
                    instance.local_settings = state["applied"]
        return self.view(platform_id)
