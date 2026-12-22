"""Deliver QQ notices to generation-bound AstrBot service handles."""

import asyncio
import secrets
from dataclasses import asdict, dataclass
from typing import Protocol

from astrbot.api.star import service_contract

from ..errors import V2Error, unsupported
from ..models import InstanceKey, text_id
from ..protocol import CHAT_EVENTS
from ..sdk.events import Subscription

JSONData = str | int | float | bool | list | dict | None


@service_contract("qq-events")
class QQEvents(Protocol):
    """Observe QQ events and issue single-use buttons for a bound consumer service."""

    async def bind(self, plugin_id: str, service_id: str, challenge: str) -> bool:
        """Ask the named service to accept its pending challenge and private owner token."""
        ...

    async def subscribe(self, ref: dict, names: list[str], *, capacity: int = 64,
                        timeout: float = 5, include_recovered: bool = False) -> str:
        """Return an ID for bounded on_event delivery to the consumer bound to ref."""
        ...

    async def unsubscribe(self, ref: dict, subscription_id: str) -> bool:
        """Stop a live subscription owned by this binding and instance."""
        ...

    async def progress(self, ref: dict, receipt: int) -> dict:
        """Read the retained inbox and host delivery checkpoints for one receipt."""
        ...

    async def diagnostics(self, ref: dict) -> dict:
        """Read this instance's subscription, queue, gap and failure counters."""
        ...

    async def callback_button(self, ref: dict, *, label: str, data: JSONData = None,
                              audience: str = "actor", permission: str = "member",
                              filter_handler: str | None = None) -> dict:
        """Issue a button bound to this event, consumer and optional host handler filters."""
        ...


@dataclass
class _Registration:
    identity: InstanceKey
    token: str
    sub: Subscription


class EventService:
    """Bridge the instance event bus and private button lane to live consumer handles."""

    def __init__(self, runtime):
        self._runtime = runtime
        self._subscriptions = {}
        self._tasks = set()
        self._buttons = {}
        self._closed = False

    def _check(self):
        if self._closed:
            raise V2Error("service_stopped", "QQ event service is closed.", status=503)

    async def bind(self, plugin_id: str, service_id: str, challenge: str) -> bool:
        """Complete the runtime challenge without returning the token to the caller."""
        self._check()
        return await self._runtime.bind(plugin_id, service_id, challenge)

    async def subscribe(self, ref: dict, names: list[str], *, capacity: int = 64,
                        timeout: float = 5, include_recovered: bool = False) -> str:
        """Attach one bounded EventBus worker to the current consumer registration."""
        self._check()
        self._prune()
        client = self._runtime.client(ref)
        binding = self._runtime.binding(ref)
        if type(names) is not list:
            raise V2Error("invalid_subscription", "Supply event names as a JSON list.")
        if not callable(getattr(binding.handle, "on_event", None)):
            raise V2Error("invalid_subscription", "The consumer service must declare on_event.")
        identity, token = client.identity, binding.token
        subscription_id = secrets.token_urlsafe(18)

        async def deliver(event):
            self._track(subscription_id, entry)
            try:
                live = self._runtime.binding({"owner_token": token})
            except V2Error:
                entry.sub._stop()
                raise
            source = event.reply_context
            actor = event.d["author"][CHAT_EVENTS[event.t][2]] if source is not None else None
            event_ref = self._runtime.reference(identity, route=source.route if source else None,
                                                source=source, actor=actor, binding=live)
            context = asdict(event.context)
            if context["shard"] is not None:
                context["shard"] = list(context["shard"])
            notice = {
                "subscription_id": subscription_id, "ref": event_ref,
                "payload": event.raw(), "context": context, "key": list(event.key),
                "known": event.known, "intent": event.intent, "diagnostic": event.diagnostic,
                "schema_valid": event.schema_valid, "schema_missing": list(event.schema_missing),
                "schema_invalid": list(event.schema_invalid),
            }
            try:
                await live.handle.on_event(notice)
            finally:
                # A consumer can finish cancellation cleanup without re-raising CancelledError.
                if entry.sub.closed:
                    raise asyncio.CancelledError

        sub = client.qq.events.subscribe(names, callback=deliver, owner=binding.star,
                                         capacity=capacity, timeout=timeout, include_recovered=include_recovered)
        entry = _Registration(identity, token, sub)
        self._subscriptions[subscription_id] = entry
        return subscription_id

    async def unsubscribe(self, ref: dict, subscription_id: str) -> bool:
        """Close a worker only when its owner and instance both match."""
        self._check()
        client = self._runtime.client(ref)
        binding = self._runtime.binding(ref)
        key = text_id(subscription_id)
        entry = self._subscriptions.get(key)
        if not entry or entry.identity != client.identity or entry.token != binding.token:
            return False
        if entry.sub.closed:
            self._subscriptions.pop(key, None)
            return False
        await entry.sub.close()
        self._subscriptions.pop(key, None)
        return True

    async def progress(self, ref: dict, receipt: int) -> dict:
        """Read one receipt from the referenced instance's raw inbox."""
        self._check()
        return self._runtime.client(ref).qq.events.progress(receipt)

    async def diagnostics(self, ref: dict) -> dict:
        """Return the referenced bus's live delivery counters."""
        self._check()
        return self._runtime.client(ref).qq.events.diagnostics()

    async def callback_button(self, ref: dict, *, label: str, data: JSONData = None,
                              audience: str = "actor", permission: str = "member",
                              filter_handler: str | None = None) -> dict:
        """Sign a service ticket for the actor and route carried by the verified source."""
        self._check()
        client = self._runtime.client(ref)
        binding = self._runtime.binding(ref)
        if client._source is None or client._route is None or client.qq._actor is None:
            raise unsupported("Callback buttons require a verified QQ event source and actor.")
        return client._state.extensions.callbacks.issue(client._route, client.qq._actor, binding.token,
                                                        label=label, data=data, audience=audience,
                                                        permission=permission, filter_handler=filter_handler)

    async def _dispatch_button(self, adapter, binding, event, source, data):
        self._check()
        ref = self._runtime.reference(adapter.identity, route=source.route, source=source, actor=event.actor,
                                      binding=binding)
        task = asyncio.current_task()
        self._buttons[task] = adapter.identity, binding.star
        try:
            await binding.handle.on_button({"ref": ref, "interaction": event.metadata(), "data": data})
        except Exception:
            # The consumer's exception may contain its private ref and must not enter the durable ledger.
            raise V2Error("callback_failed", "Consumer did not confirm button completion.",
                          status=502, phase="result_unknown") from None
        finally:
            self._buttons.pop(task, None)

    def _track(self, subscription_id, entry):
        task = asyncio.current_task()
        if task is None or task in self._tasks:
            return
        self._tasks.add(task)

        def finished(_):
            self._tasks.discard(task)
            if entry.sub.closed and self._subscriptions.get(subscription_id) is entry:
                self._subscriptions.pop(subscription_id, None)

        task.add_done_callback(finished)

    def _prune(self):
        for subscription_id, entry in tuple(self._subscriptions.items()):
            if entry.sub.closed:
                self._subscriptions.pop(subscription_id, None)

    def _revoke(self, matches):
        for subscription_id, entry in tuple(self._subscriptions.items()):
            if not matches(entry.identity, entry.sub.owner):
                continue
            entry.sub._stop()
            self._subscriptions.pop(subscription_id, None)
        for task, (identity, star) in tuple(self._buttons.items()):
            if matches(identity, star) and not task.cancelling():
                task.cancel()

    def revoke_owner(self, star):
        """Cancel deliveries owned by the stopping consumer Star."""
        self._revoke(lambda identity, owner: owner is star)

    def revoke_instance(self, identity):
        """Cancel deliveries from the stopping platform generation."""
        self._revoke(lambda instance, owner: instance == identity)

    async def close(self):
        """Stop admitting work and drain remaining delivery tasks."""
        self._closed = True
        tasks = self._tasks | set(self._buttons)
        tasks.update(entry.sub.task for entry in self._subscriptions.values() if entry.sub.task is not None)
        self._revoke(lambda identity, owner: True)
        tasks.discard(asyncio.current_task())
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._prune()
