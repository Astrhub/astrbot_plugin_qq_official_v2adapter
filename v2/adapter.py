"""Owned QQ connections; transport readiness is separate from P3 message delivery."""

import asyncio
import sqlite3
import uuid
from dataclasses import replace
from typing import Any, ClassVar

from astrbot.api import logger
from astrbot.core.platform.platform import Platform, PlatformStatus
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.utils.http_ssl import build_ssl_context_with_certifi
import qq_v2_sdk
from qq_v2_sdk import EventBus, RequestSpec, V2Error
from qq_v2_sdk.api.groups import GroupReads
from qq_v2_sdk.protocol import CHAT_EVENTS
from qq_v2_sdk.transport.config import TransportConfig
from qq_v2_sdk.transport.http import HTTPTransport
from qq_v2_sdk.transport.shards import GatewayGroup, IdentifyBudget
from qq_v2_sdk.transport.webhook import Webhook

from . import PLATFORM_TYPE, VERSION, WEBHOOK_TYPE
from .client import V2Client
from .connection_config import (
    DEFAULT_INTENTS,
    MAX_AUTO_SHARDS,
    normalize_connection,
    receiver_conflict,
)
from .extensions.interactions import ExtensionDispatcher
from .extensions.management import Management
from .media.materials import MaterialLibrary
from .media.service import MediaService
from .messaging.delivery import ChatConsumer
from .messaging.diagnostics import log_send_failure
from .messaging.outbound import SendingCore
from .messaging.session_sources import SessionSendPolicy, SessionSourceIndex
from .messaging.store import IdentityView
from .messaging.streaming import StreamingCore
from .messaging.typing import TypingCore
from .models import InstanceKey
from .profiles.service import Profiles
from .profiles.session_names import SessionDisplayNames
from .sdk.ingress import CoreConsumer
from .transport.inbox import Ingress

DEFAULT_PLATFORM_CONFIG = {
    "id": "qq_v2", "type": PLATFORM_TYPE, "enable": False,
    "qq_v2_scan_login": False,
    "appid": "", "secret": "", "use_markdown": True, "reply_markdown": True, "markdown_image_material": True,
    "intents": DEFAULT_INTENTS, "shard_mode": "auto", "webhook_uuid": "",
}


class _WebhookReceiver:
    """Bind received Webhook envelopes to this adapter's connection generation."""

    def __init__(self, ingress, identity):
        self.ingress, self.identity = ingress, identity

    async def accept(self, envelope):
        return await self.ingress.accept(replace(envelope, generation=self.identity.generation))


class V2Adapter(Platform):
    owner: ClassVar[Any] = None

    def __init__(self, platform_config, platform_settings, event_queue):
        if self.owner is None or self.owner.stopping:
            raise V2Error("service_stopped", "Plugin owner is unavailable.", status=503)
        super().__init__(normalize_connection(platform_config), event_queue)
        self._terminated = False
        self._run_task = None
        self.started = asyncio.Event()
        self.ready = asyncio.Event()
        self.session_isolated = platform_settings.get("unique_session", False) is True
        self._binding = None
        self._scan_fingerprint = None
        self._scan_saved = False
        self._resource_closing = None
        self.identity: Any = None
        self.client: Any = None
        self.webhook: Any = None
        self.state = "configured"
        self.failure = None
        self.failure_details = None
        if platform_config.get("appid", "") == "" and platform_config.get("secret", "") == "":
            # The host persists edits before reloading. Keep an unbound bot editable
            # without registering a receiver or starting a scan without consent.
            self.state = "awaiting_credentials"
            if platform_config.get("qq_v2_scan_login") is True:
                self.state = "awaiting_scan"
                self._scan_fingerprint = self.owner.connections.fingerprint(platform_config["id"], platform_config)
            self.owner.pending_logins.add(self)
            return
        self._configure(platform_config)

    def _configure(self, platform_config):
        if not all(isinstance(platform_config.get(key), str) and platform_config[key] for key in ("appid", "secret")):
            raise V2Error("missing_credentials", "Configure both QQ AppID and AppSecret or enable QR login with both fields empty.")
        identity = InstanceKey.from_config(platform_config)
        for instance in self.owner.instances:
            if receiver_conflict(instance.identity, identity):
                raise V2Error("duplicate_receiver", "This robot's receive mode or shard conflicts with a running instance.", status=409)
        budget = None
        if identity.transport == "websocket":
            budget = self.owner.identify_budgets.get(identity.robot)
            if budget is None:
                if len(self.owner.identify_budgets) >= 256:
                    raise V2Error("identify_capacity", "At most 256 robot Identify budgets per plugin lifetime.", status=503)
                budget = IdentifyBudget()
        if identity.transport == "webhook":
            self.owner.connections.ensure_webhook(platform_config)
            try:
                uuid.UUID(platform_config.get("webhook_uuid", ""))
                if any(c.get("webhook_uuid") == platform_config["webhook_uuid"] and c.get("id") != identity.platform_id
                       for c in self.owner.context.get_config().get("platform", [])):
                    raise ValueError
            except (ValueError, AttributeError):
                raise V2Error("invalid_webhook_config", "Save a unique V2 unified webhook configuration before loading.") from None
        self.local_settings = self.owner.store.get(identity.settings_key)["applied"]
        self.config = normalize_connection(platform_config)
        self._revoked = False
        self._stop = asyncio.Event()
        self._close_lock = asyncio.Lock()
        self._termination = None
        # QR setup can fail between constructors. Only close services that were created.
        self.consumer: Any = None
        self.core: Any = None
        self.profiles: Any = None
        self.session_names: Any = None
        self.extensions: Any = None
        self.ack_http: Any = None
        self.management: Any = None
        self.streaming: Any = None
        self.typing: Any = None
        self.sender: Any = None
        self.media: Any = None
        self.gateway: Any = None
        self.ingress: Any = None
        self.http: Any = None
        self.identity = identity
        self.config_fingerprint = self.owner.control.fingerprint(platform_config)
        self.markdown_default = self.config["use_markdown"]
        self.markdown_image_material = self.config["markdown_image_material"]
        self.reply_markdown = self.config["reply_markdown"]
        self.session_sources = SessionSourceIndex(identity, capacity=self.owner.messages.source_capacity)
        self.client = V2Client(identity)
        self.client._state.runtime = self.owner.plugin_services.runtime
        self.bot_id = ""
        self.client._state.cache = IdentityView(self.owner.messages, identity.robot)
        self.client._state.events = EventBus(self.check_generation,
            owner_guard=self.client._state.check_owner,
            progress=lambda receipt: self.owner.inbox.progress(identity.settings_key, receipt))
        self.client._state.history = self.owner.history
        self.consumer = ChatConsumer(self)
        self.client._state.guard = self.check_generation
        self.client._state.status = self.runtime_status
        self.http = HTTPTransport(identity, platform_config["secret"], guard=self.check_generation,
                                  ssl_context=build_ssl_context_with_certifi(), transport_config=TransportConfig())
        self.client._state.http = self.http
        self.session_names = SessionDisplayNames(identity, self.http, guard=self.check_generation)
        self.client._state.session_names = self.session_names
        self.reads = GroupReads(identity, self.http, RequestSpec)
        self.client._state.reads = self.reads
        self.profiles = Profiles(identity, self.owner.profiles, self.reads,
                                 continuity_check=lambda: (tuple((g.shard, g.session_id) for g in self.gateway.gateways)
                                     if self.gateway and self.gateway.online and identity.intents & (1 << 24) else None),
                                 guard=self.check_generation)
        self.client._state.profiles = self.profiles
        self.ingress = Ingress(self.owner.inbox, identity.settings_key, guard=self.check_generation, identity=identity)
        if budget is not None:
            self.gateway = GatewayGroup(self.http, self.ingress, budget, guard=self.check_generation,
                                        on_fresh=self._profile_fresh, ssl_context=build_ssl_context_with_certifi(),
                                        max_auto_shards=MAX_AUTO_SHARDS)
        self.webhook = (Webhook(identity.robot.appid, platform_config["secret"], _WebhookReceiver(self.ingress, identity),
                                guard=self.check_generation, transport_config=TransportConfig())
                        if identity.transport == "webhook" else None)
        self.media = MediaService(identity, self.http, self.owner.extension_state, self.owner.media_pool,
            settings=lambda: self.owner.store.get(identity.settings_key)["applied"].get("extensions", {}), guard=self.check_generation)
        self.materials = MaterialLibrary(identity, self.http, self.owner.extension_state, self.owner.media_pool,
                                         guard=self.check_generation, transfer=self.media.transfer)
        self.sender = SendingCore(identity, self.http, self.owner.messages, guard=self.check_generation,
            is_online=lambda: self.runtime_status()["message_ready"],
            ws_online=lambda: self.runtime_status()["ws_available"], media=self.media,
            markdown_default=self.markdown_default, materials=self.materials,
            materials_enabled=self.markdown_image_material, reply_markdown=self.reply_markdown)
        self.client._state.sender = self.sender
        self.streaming = StreamingCore(self.sender, self.owner.extension_state, settings=self.media.settings)
        self.typing = TypingCore(self.sender, settings=self.media.settings)
        self.client._state.streaming, self.client._state.typing = self.streaming, self.typing
        self.management = Management(identity, self.http, self.owner.extension_state, self.owner.messages, settings=self.media.settings)
        self.client._state.management = self.management
        self.client._state.extension_state = self.owner.extension_state
        self.ack_http = HTTPTransport(identity, platform_config["secret"], guard=self.check_generation, token_provider=self.http.token,
                                      ssl_context=build_ssl_context_with_certifi())
        self.extensions = ExtensionDispatcher(self, self.ack_http)
        self.client._state.extensions = self.extensions
        self.client._state.panels = self.owner.panels
        self.sender.callbacks = self.extensions.callbacks
        self.core = CoreConsumer(self)
        if budget is not None:
            self.owner.identify_budgets[identity.robot] = budget
        self.owner.instances.add(self)

    def _profile_fresh(self):
        self.check_generation()
        try:
            self.owner.profiles.mark_gap(self.identity.robot, reason="ws_identify_required")
        except sqlite3.Error:
            self.owner.profiles.remember_robot_gap(self.identity.robot, "profile_storage_unavailable")
            logger.warning("QQ V2 profile gap could not be persisted; cached rosters for this robot need a fresh read.")

    def check_generation(self):
        current = [c for c in self.owner.context.get_config().get("platform", []) if c.get("id") == self.identity.platform_id]
        if (self._terminated or self._revoked or self.owner.stopping or len(current) != 1
                or self.owner.control.fingerprint(current[0]) != self.config_fingerprint):
            self._revoked = True
            raise V2Error("stale_generation", "Connection configuration changed; reload the platform.", status=409)

    def runtime_status(self):
        valid = not self._revoked and not self._terminated and not self.owner.stopping
        current = [c for c in self.owner.context.get_config().get("platform", []) if c.get("id") == self.identity.platform_id]
        same = len(current) == 1 and self.owner.control.fingerprint(current[0]) == self.config_fingerprint
        online = valid and same and bool(self.gateway.online if self.gateway else self.webhook.online)
        ws_available = valid and same and bool(self.gateway and self.gateway.available)
        message_ready = ws_available or (valid and same and self.state == "webhook_ready" and bool(self.webhook and not self.webhook.stopped))
        state = self.gateway.state if self.gateway and self.state == "connecting" else self.state
        if not same or self._revoked:
            state = "reload_required"
        if self._terminated:
            state = "stopped"

        return {"online": online, "good": online and self.consumer.state != "backpressured" and self.core.state != "backpressured" and not self.consumer.last_error and not self.sender.storage_failed, "state": state, "failure": self.failure,
                "message_ready": message_ready, "ws_available": ws_available,
                "send_storage_failed": self.sender.storage_failed,
                "gateway_group": self.gateway.status() if self.gateway else None,
                "failure_details": self.failure_details,
                "last_transport_failure": self.gateway.last_failure if self.gateway else None,
                "platform_id": self.identity.platform_id, "generation": self.identity.generation,
                "transport": self.identity.transport, "message_delivery": self.consumer.state,
                "delivery_error": self.consumer.last_error,
                "sdk_core": self.core.state, "sdk_core_error": self.core.last_error,
                "sdk_events": self.client._state.events.diagnostics(),
                "profiles": {"state": "ready", "last_error": self.owner.profiles.last_error,
                             "max_profiles": self.owner.profiles.max_profiles, "max_bytes": self.owner.profiles.max_bytes}
                            if self.owner.profiles and not self.owner.profiles.closed else {"state": "closed"},
                "raw_disposition": self.owner.inbox.diagnostics(self.identity.settings_key) if not self.owner.inbox.closed else {},
                "pending_raw": self.owner.inbox.count(self.identity.settings_key) if not self.owner.inbox.closed else None,
                "challenge_answered": bool(self.webhook and self.webhook.challenge_answered),
                "last_transport_error": self.gateway.last_error if self.gateway else None,
                "webhook_evidence": "recent_authenticated_callback" if self.webhook and online else "not_proven",
                "versions": {"adapter": VERSION, "qq_v2_sdk": qq_v2_sdk.__version__}}

    def revoke(self):
        self._revoked = True
        self.owner.plugin_services.revoke_instance(self.identity)
        self.session_sources.revoke()
        self.client._state.events.invalidate()
        self._stop.set()
        if self._run_task and self._run_task is not asyncio.current_task():
            self._run_task.cancel()

    async def _watch_config(self):
        while True:
            await asyncio.sleep(1)
            try:
                self.check_generation()
            except V2Error:
                self.revoke()
                raise

    async def run(self):
        if self._terminated:
            return
        self._run_task = asyncio.current_task()
        tasks = set()
        try:
            if self.state == "awaiting_credentials":
                self.status = PlatformStatus.PENDING
                self.started.set()
                # Saving credentials or enabling QR replaces this instance via terminate().
                await asyncio.Future()
                return
            if self.state == "awaiting_scan":
                await self._login_by_qr()
            self.check_generation()
            self.state = "connecting"
            self.ingress.start()
            self.core.start()
            tasks.add(self.core.task)
            self.consumer.start()
            tasks.add(self.consumer.task)
            self.started.set()
            watch = asyncio.create_task(self._watch_config(), name="qq-v2-generation-watch")
            tasks.add(watch)
            if self.gateway:
                tasks.add(asyncio.create_task(self.gateway.run(), name="qq-v2-gateway"))
            else:
                await self.http.token()
                self.state = "webhook_ready"
                self.ready.set()
                tasks.add(asyncio.create_task(self._stop.wait(), name="qq-v2-webhook-lifetime"))
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                await task
        except asyncio.CancelledError:
            self.state = "stopped"
            raise
        except V2Error as exc:
            self.state, self.failure = "failed", exc.code
            self.failure_details = exc.as_dict()
            raise
        except Exception:
            self.state, self.failure = "failed", "transport_failure"
            raise V2Error("transport_failure", "QQ transport failed; inspect configuration and reload.", status=503) from None
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                if self.identity is not None:
                    if self._scan_fingerprint and self not in self.owner.instances:
                        self._revoked = True
                        self.identity = None
                    await self._close_resources()
            finally:
                self.started.set()

    async def _login_by_qr(self):
        platform_id = self.config["id"]
        self.status = PlatformStatus.PENDING
        try:
            self._binding = await self.owner.onboarding.start_native(platform_id, self._scan_fingerprint)
            await self._binding.task
            if self._terminated or self.owner.stopping:
                raise asyncio.CancelledError
            if self._binding.state != "configured":
                raise V2Error(self._binding.error or "binding_failed",
                              "QQ QR login failed or expired. Disable and re-enable the bot to retry.")
            self._scan_saved = True
            config = self.owner.connections.checked(platform_id, self._binding.fingerprint)
            self._configure(config)
            self.owner.pending_logins.discard(self)
            self.owner.connections.reload_results.pop(platform_id, None)
            self.status = PlatformStatus.RUNNING
        finally:
            if self._binding:
                self.owner.onboarding.bindings.pop(self._binding.ticket, None)
                self._binding.erase()
                self._binding = None

    async def _close_resources(self):
        if self._resource_closing is None or (self._resource_closing.done() and (self._resource_closing.cancelled() or self._resource_closing.exception() is not None)):
            self._resource_closing = asyncio.create_task(self._close_resources_owned(), name="qq-v2-resources-close")
            self._resource_closing.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        await asyncio.shield(self._resource_closing)

    async def _close_resources_owned(self):
        async with self._close_lock:
            async def close_one(service):
                try:
                    async with asyncio.timeout(2):
                        await (service.aclose() if service is self.webhook else service.close())
                except Exception:
                    return type(service).__name__
                return None
            # The dispatcher owns ack_http only after its constructor returns.
            services = (self.consumer, self.core, self.client._state.events if self.client else None,
                        self.profiles, self.session_names, self.extensions or self.ack_http,
                        self.management, self.streaming, self.typing, self.sender, self.media,
                        self.webhook, self.gateway, self.ingress, self.http)
            if self.identity is None and self.client is not None:
                await self.client.close()
            failures = await asyncio.gather(*(close_one(s) for s in services if s is not None))
            if any(failures):
                self.failure = "cleanup_failed"
                raise V2Error("cleanup_failed", "Some QQ resources exceeded or failed cleanup: " + ", ".join(f for f in failures if f), status=503)
            if self.identity is None:
                self.client = None

    async def terminate(self):
        self._terminated = True
        if self.identity is None or (self._scan_fingerprint and self not in self.owner.instances):
            if self._run_task and self._run_task is not asyncio.current_task() and not self._run_task.done():
                self._run_task.cancel()
                await asyncio.gather(self._run_task, return_exceptions=True)
            if self._resource_closing is not None:
                await self._close_resources()
            self.owner.pending_logins.discard(self)
            self.status = PlatformStatus.STOPPED
            return
        self.revoke()
        if self._termination is None or (self._termination.done() and (self._termination.cancelled() or self._termination.exception() is not None)):
            self._termination = asyncio.create_task(self._terminate_owned(asyncio.current_task()), name="qq-v2-instance-close")
            self._termination.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
        await asyncio.shield(self._termination)

    async def _terminate_owned(self, caller):
        if self._run_task and self._run_task is not caller:
            await asyncio.gather(self._run_task, return_exceptions=True)
        await self._close_resources()
        await self.client.close()
        self.status = PlatformStatus.STOPPED
        self.owner.instances.discard(self)

    def meta(self):
        if self.identity is None:
            kind, platform_id = self.config["type"], self.config["id"]
        else:
            kind = WEBHOOK_TYPE if self.identity.transport == "webhook" else PLATFORM_TYPE
            platform_id = self.identity.platform_id
        title = "QQ 官方 V2（Webhook）" if kind == WEBHOOK_TYPE else "QQ 官方 V2（WebSocket）"
        return PlatformMetadata(kind, title, platform_id,
                                adapter_display_name=title,
                                support_streaming_message=True, support_proactive_message=True)

    def get_stats(self):
        """Expose the pending QR target to AstrBot's native bot editor."""
        stats = super().get_stats()
        if self.state == "awaiting_credentials" and not self._terminated:
            stats["status"] = PlatformStatus.PENDING.value
            stats["qq_v2"] = {"state": self.state, "hint": "请填写 QQ AppID 和 AppSecret，或开启扫码接入。"}
        if self._scan_fingerprint:
            url = self._binding.qr_url if self._binding and not self._terminated else None
            if self.state == "awaiting_scan" and not self._terminated:
                stats["status"] = PlatformStatus.PENDING.value
            if self.failure and self.identity is not None:
                hint = "机器人连接异常，请查看实例错误。"
            elif self.failure and self._scan_saved:
                hint = "凭据已保存，但连接启动失败。请刷新页面并检查实例错误。"
            elif self.failure:
                hint = "扫码未完成，请停用后重新启用机器人以获取新二维码。"
            elif self.identity is not None:
                hint = "绑定成功。请刷新机器人页面以加载最新配置。"
            else:
                hint = "请用手机 QQ 扫码并确认授权。" if url else "正在申请二维码。"
            stats["qq_v2"] = {
                "qrcode_img_content": url,
                "qr_status": hint,
                "qr_error": self.failure,
            }
        return stats

    def get_client(self):
        return self.client if self.identity is not None else None

    def create_event(self, message):
        from .event import V2MessageEvent
        if self.identity is None:
            raise V2Error("transport_not_ready", "Configure QQ credentials or finish QR login first.", status=503)
        source = getattr(message, "v2_source", None)
        route = source.route if source is not None else self.owner.messages.resolve_session(self.identity.robot, message.type, message.session_id)
        observed, raw = self.owner.messages.source_for_message(route, self.identity.generation, getattr(message, "message_id", None))
        runtime = self.owner.plugin_services.runtime
        ref = runtime.reference(self.identity)
        if observed is not None:
            if source is None:
                # StarTools replays lose the source and raw payload; restore the host event as before.
                message.v2_source = observed
                if getattr(message, "raw_message", None) is None:
                    message.raw_message = raw
            actor = raw["d"]["author"][CHAT_EVENTS[raw["t"]][2]]
            expected_user = actor if self.session_isolated and route.scene in {"group", "channel"} else None
            if message.sender.user_id == actor and route.user == expected_user:
                ref = runtime.reference(self.identity, route, observed, actor)
        return V2MessageEvent(message, self.meta(), self.client, route, ref=ref)

    async def send_by_session(self, session, message_chain):
        if self.identity is None:
            raise V2Error("transport_not_ready", "Configure QQ credentials or finish QR login first.", status=503)
        if session.platform_id != self.identity.platform_id:
            raise V2Error("identity_mismatch", "Session belongs to another platform.", status=409)
        self.client.check()
        binding = getattr(session, "_qq_v2_route", None)
        if binding is not None:
            identity, route, public_id, bound_source = binding
            if identity.platform_id != self.identity.platform_id or route.robot != self.identity.robot:
                raise V2Error("identity_mismatch", "Session belongs to another instance or robot.", status=409)
            if identity != self.identity:
                raise V2Error("stale_generation", "The event session belongs to a previous generation.", status=409)
            if session.session_id != public_id or session.message_type != route.message_type:
                raise V2Error("invalid_session", "The bound event session was changed.")
            policy = None
            if bound_source is not None:
                # A bound non-chat source neither becomes a candidate nor borrows the index.
                policy = self.session_sources.policy_for_bound_session(route, bound_source)
            if policy is None:
                policy = SessionSendPolicy(None, "none")
        else:
            route = self.owner.messages.resolve_session(self.identity.robot, session.message_type, session.session_id)
            policy = self.session_sources.policy_for_route(route) or SessionSendPolicy(None, "none")
        try:
            await self.client._send_session(route, message_chain, policy)
        except V2Error as exc:
            log_send_failure(logger, exc, boundary="send_by_session")
            raise
        await super().send_by_session(session, message_chain)

    def unified_webhook(self):
        return self.identity is not None and self.identity.transport == "webhook" and bool(self.config.get("webhook_uuid"))

    async def webhook_callback(self, request):
        if not self.webhook or self._terminated or self._revoked or self.state != "webhook_ready":
            return {"code": "webhook_not_ready"}, 503
        inbox = self.owner.inbox
        if inbox.callback_active >= 32:
            return {"code": "callback_capacity"}, 503
        raw = getattr(request, "_request", request)
        if not hasattr(raw, "stream"):
            return {"code": "host_contract_mismatch"}, 503
        inbox.callback_active += 1
        try:
            return await self.webhook.handle(raw)
        finally:
            inbox.callback_active -= 1
