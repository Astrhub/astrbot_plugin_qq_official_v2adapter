"""Bounded admission to the host queue; admission is not handler completion."""
import asyncio
import sqlite3

from qq_v2_sdk import RawEnvelope, V2Error
from qq_v2_sdk.protocol import CHAT_EVENTS

from ..models import text_id
from ..profiles.display import enrich_chat
from ..profiles.session_names import valid_display_name
from .convert import author_nickname, convert_chat
from .history import apply_reply_time, record_chat


class DeliverySlots:
    def __init__(self, capacity=32, queue_limit=128):
        self.capacity, self.queue_limit = capacity, queue_limit
        self.events = set()

    def available(self, queue):
        return len(self.events) < self.capacity and queue.qsize() < self.queue_limit and not queue.full()

    def admit(self, event):
        if len(self.events) >= self.capacity:
            raise asyncio.QueueFull
        self.events.add(event)
        event.delivery_finished = lambda: self.events.discard(event)

    def close(self):
        # Host pipeline tasks remain host-owned; old send clients are revoked separately.
        for event in tuple(self.events):
            event.stop_event()


class ChatConsumer:
    def __init__(self, adapter, *, sleep=asyncio.sleep):
        self.adapter, self.sleep = adapter, sleep
        self.inbox, self.store = adapter.owner.inbox, adapter.owner.messages
        self.owner_key = adapter.identity.settings_key
        self.slots = adapter.owner.delivery_slots
        self.task = None
        self.closed = False
        self.state = "configured"
        self.last_error = None
        self.enqueued = set()

    def start(self):
        if self.task is None:
            self.task = asyncio.create_task(self.run(), name="qq-v2-chat-consumer")

    def step(self):
        self.adapter.check_generation()
        core = getattr(self.adapter, "core", None)
        did_core = core.step() if core is not None and core.task is None else False
        if core is not None:
            confirmed = self.inbox.completed_nonchat(self.owner_key)
            if confirmed and confirmed["payload"].get("t") == "READY":
                self.state = "awaiting_ready"
                return False
        for item in self.inbox.pending(self.owner_key, 1, priority=getattr(self.adapter, "extensions", None) is not None, core_ready=core is not None):
            receipt, payload = item["receipt"], item["payload"]
            if not isinstance(payload, dict):
                self.inbox.retain(self.owner_key, receipt, "invalid_envelope", invalid=True)
                return True
            if payload.get("t") not in CHAT_EVENTS or payload.get("op") != 0:
                data = payload.get("d")
                if payload.get("op") == 0 and payload.get("t") == "READY" and isinstance(data, dict):
                    user = data.get("user", {})
                    try:
                        text_id(data.get("session_id"))
                        bot_id = text_id(user.get("id") if isinstance(user, dict) else None)
                    except V2Error:
                        self.inbox.retain(self.owner_key, receipt, "invalid_ready", invalid=True)
                        self.state = "connection_notice_invalid"
                        return True
                    self.adapter.bot_id = bot_id
                    self.inbox.acknowledge(self.owner_key, receipt)
                    self.state = "connection_notice_handled"
                    return True
                if payload.get("op") == 0 and payload.get("t") == "RESUMED":
                    self.inbox.acknowledge(self.owner_key, receipt)
                    self.state = "connection_notice_handled"
                    return True
                extensions = getattr(self.adapter, "extensions", None)
                if extensions and payload.get("op") == 0:
                    try:
                        handled = extensions.accept(payload, item["received_at"])
                    except V2Error as exc:
                        if exc.code in {"extension_capacity", "extension_state_full", "service_stopped", "stale_generation"}:
                            raise
                        self.inbox.retain(self.owner_key, receipt, exc.code, invalid=True)
                        self.last_error, self.state = exc.code, "extension_quarantined"
                        return True
                    if handled:
                        self.inbox.acknowledge(self.owner_key, receipt)
                        self.state = "extension_dispatched"
                        return True
                self.inbox.retain(self.owner_key, receipt, "non_chat_event")
                self.state = "extension_retained"
                return True
            try:
                chat = convert_chat(self.adapter.identity, RawEnvelope(payload, item["received_at"]),
                                    isolated=self.adapter.session_isolated, bot_id=self.adapter.bot_id, store=self.store)
                apply_reply_time(self.adapter.owner.history, chat)
                record_chat(self.adapter.owner.history, chat)
                if self.store.delivered(chat) or receipt in self.enqueued:
                    if not self.store.delivered(chat):
                        self.store.mark_delivered(chat)
                    self.inbox.acknowledge(self.owner_key, receipt)
                    self.enqueued.discard(receipt)
                    return True
                if not self.slots.available(self.adapter._event_queue):
                    self.state = "backpressured"
                    return False
                self.store.observe(chat)
            except V2Error as exc:
                if exc.code in {"message_state_full", "service_stopped"}:
                    raise
                self.inbox.retain(self.owner_key, receipt, exc.code, invalid=True)
                self.last_error, self.state = exc.code, "chat_quarantined"
                return True
            if session_names := getattr(self.adapter, "session_names", None):
                if (
                    chat.route.scene in {"group", "channel"}
                    and chat.message.group
                    and valid_display_name(chat.message.group.group_name)
                ):
                    session_names.remember(
                        chat.route.scene,
                        chat.route.target,
                        name=chat.message.group.group_name,
                        member_count=chat.message.group.member_count,
                    )
                elif (
                    chat.route.scene == "c2c"
                    and chat.message.sender
                    and valid_display_name(chat.message.sender.nickname)
                ):
                    session_names.remember("c2c", chat.route.target, name=chat.message.sender.nickname)
                session_names.apply(chat.route, chat.message)
            if profiles := getattr(self.adapter.owner, "profiles", None):
                enrich_chat(chat, profiles)
            event = self.adapter.create_event(chat.message)
            self.slots.admit(event)
            unpin = self.store.pin_delivery(chat)
            release_slot = event.delivery_finished
            def finished():
                unpin()
                release_slot()
            event.delivery_finished = finished
            try:
                self.adapter.commit_event(event)
            except BaseException:
                event.delivery_finished()
                raise
            # No await between queue admission and the durable delivery marker.
            self.enqueued.add(receipt)
            self.store.mark_delivered(chat)
            self.adapter.session_sources.record(chat, self.store.now())
            self.inbox.acknowledge(self.owner_key, receipt)
            self.enqueued.discard(receipt)
            self.state, self.last_error = "delivered_to_host", None
            return True
        self.state = "idle"
        return did_core

    def _has_cached_c2c_nickname(self, user_id):
        profiles = getattr(self.adapter.owner, "profiles", None)
        if profiles is None:
            return False
        try:
            profile = profiles.get_member(
                self.adapter.identity.robot, "c2c", user_id, user_id, kind="user_openid"
            )
            if profile.get("stale"):
                return False
            entry = profile["fields"].get("nickname")
            return bool(entry and valid_display_name(entry.get("value")))
        except (V2Error, sqlite3.Error):
            return False

    def _schedule_warm_next(self):
        names = getattr(self.adapter, "session_names", None)
        if names is None or not self.slots.available(self.adapter._event_queue):
            return None
        core = getattr(self.adapter, "core", None)
        if core is not None:
            confirmed = self.inbox.completed_nonchat(self.owner_key)
            if confirmed and confirmed["payload"].get("t") == "READY":
                return None
        pending = self.inbox.pending(
            self.owner_key,
            1,
            priority=getattr(self.adapter, "extensions", None) is not None,
            core_ready=core is not None and core.task is not None,
        )
        if not pending:
            return None
        payload = pending[0]["payload"]
        if not isinstance(payload, dict) or payload.get("op") != 0 or payload.get("t") not in CHAT_EVENTS:
            return None
        data = payload.get("d")
        if not isinstance(data, dict):
            return None
        _, scene, field = CHAT_EVENTS[payload["t"]]
        if scene == "group":
            if valid_display_name(data.get("group_name")):
                return None
            target = data.get("group_openid")
        elif scene == "channel":
            if valid_display_name(data.get("channel_name")):
                return None
            target = data.get("channel_id")
        elif scene == "c2c":
            author = data.get("author")
            if not isinstance(author, dict) or valid_display_name(author_nickname(author, scene)):
                return None
            target = author.get(field)
            if isinstance(target, str) and target and self._has_cached_c2c_nickname(target):
                return None
        else:
            return None
        if not isinstance(target, str) or not target:
            return None
        return names.schedule_warm(scene, target)

    async def run(self):
        while not self.closed:
            try:
                self.adapter.check_generation()
                if self.adapter.runtime_status()["message_ready"]:
                    self._schedule_warm_next()
                    if self.step():
                        await self.sleep(0)
                        continue
            except asyncio.QueueFull:
                self.state = "backpressured"
            except sqlite3.Error:
                self.last_error, self.state = "message_storage_unavailable", "backpressured"
            except V2Error as exc:
                if exc.code == "stale_generation":
                    raise
                self.last_error, self.state = exc.code, "backpressured"
            self.inbox.changed.clear()
            try:
                await asyncio.wait_for(self.inbox.changed.wait(), timeout=0.25)
            except TimeoutError:
                # Retry released host slots even without a new inbox notification.
                pass

    async def close(self):
        self.closed = True
        if self.task and self.task is not asyncio.current_task():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
