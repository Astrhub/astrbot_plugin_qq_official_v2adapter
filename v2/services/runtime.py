"""Resolve QQ instance, ingress and consumer capabilities for AstrBot services."""

import asyncio
import hashlib
import hmac
import json
import secrets
from dataclasses import dataclass, field

from astrbot.api import logger
from astrbot.api.star import ServiceUnavailableError, Star
from astrbot.core.star.star import StarMetadata
from qq_v2_sdk import V2Error

from ..client import V2Client
from ..extensions.events import EventReplySource
from ..messaging.convert import ReplySource
from ..models import InstanceKey, SessionRoute, text_id
from ..messaging.source import is_trusted, mark_trusted


@dataclass(frozen=True, eq=False)
class Binding:
    token: str = field(repr=False)
    metadata: StarMetadata
    star: Star
    handle: object
    plugin_id: str
    service_id: str

    @property
    def ticket_id(self) -> str:
        return hashlib.sha256(self.token.encode("ascii")).hexdigest()


class Runtime:
    def __init__(self, owner):
        self.owner = owner
        self._bindings = {}
        self._pending = {}
        self._source_key = secrets.token_bytes(32)

    def _star(self, plugin_id):
        matches = [meta for meta in self.owner.context.get_all_stars() if meta.plugin_id == plugin_id]
        if len(matches) == 1:
            meta = matches[0]
            if meta.initialized and meta.activated and isinstance(meta.star_cls, Star):
                return meta
        return None

    def _current(self, binding):
        if self.owner.stopping:
            return False
        meta = self._star(binding.plugin_id)
        return (meta is binding.metadata and meta.star_cls is binding.star
                and self.owner.context.service.probe(binding.plugin_id, binding.service_id))

    async def bind(self, plugin_id: str, service_id: str, challenge: str) -> bool:
        if (self.owner.stopping or not all(type(s) is str and 0 < len(s) <= 512
                                           for s in (plugin_id, service_id, challenge))):
            return False
        meta = self._star(plugin_id)
        if meta is None:
            return False
        star = meta.star_cls
        key = plugin_id, service_id
        try:
            handle = await self.owner.context.service.require(plugin_id, service_id, timeout=0)
        except ServiceUnavailableError:
            return False
        accept = getattr(handle, "accept_binding", None)
        if accept is None or key in self._pending:
            return False
        existing = next((b for b in self._bindings.values() if (b.plugin_id, b.service_id) == key), None)
        if existing and existing.metadata is meta and existing.star is star and existing.handle is handle:
            binding = existing
        else:
            binding = Binding(secrets.token_urlsafe(32), meta, star, handle, plugin_id, service_id)
        if not self._current(binding):
            return False
        self._pending[key] = binding
        try:
            try:
                async with asyncio.timeout(5):
                    accepted = await accept(challenge, binding.token)
            except Exception:
                # A consumer exception may itself contain the token entrusted to that consumer.
                logger.warning("QQ service binding callback failed for %s:%s", plugin_id, service_id)
                return False
            if accepted is not True:
                return False
            try:
                current_handle = await self.owner.context.service.require(plugin_id, service_id, timeout=0)
            except ServiceUnavailableError:
                return False
            if (current_handle is not handle or self._pending.get(key) is not binding
                    or not self._current(binding)):
                return False
            if existing and existing is not binding:
                self._bindings.pop(existing.token, None)
            self._bindings[binding.token] = binding
            return True
        finally:
            if self._pending.get(key) is binding:
                del self._pending[key]

    def binding(self, ref: dict) -> Binding:
        token = ref.get("owner_token") if type(ref) is dict else None
        binding = self._bindings.get(token) if type(token) is str else None
        if binding is None or not self._current(binding):
            raise V2Error("stale_owner", "A live consumer binding is required.", status=409)
        return binding

    def binding_for_ticket(self, plugin_id: str, service_id: str, ticket_id: str) -> Binding:
        """Resolve a stored callback ticket without accepting its index as a bearer token."""
        for binding in self._bindings.values():
            if ((binding.plugin_id, binding.service_id) == (plugin_id, service_id)
                    and binding.ticket_id == ticket_id and self._current(binding)):
                return binding
        raise V2Error("stale_owner", "The original callback service binding is no longer active.", status=409)

    def list_instances(self) -> list[dict]:
        if self.owner.stopping:
            return []
        refs = []
        for instance in sorted(self.owner.instances, key=lambda i: i.identity.platform_id):
            try:
                instance.client.check()
            except V2Error as exc:
                if exc.code != "stale_generation":
                    raise
                continue
            refs.append(self.reference(instance.identity))
        return refs

    def _signature(self, identity, owner_token, payload):
        scope = json.dumps([identity.platform_id, identity.generation, identity.robot.appid,
                            identity.robot.environment, owner_token], separators=(",", ":"))
        return hmac.digest(self._source_key, (scope + "\0" + payload).encode("ascii"), "sha256").hex()

    def reference(self, identity: InstanceKey, route=None, source=None, actor=None, *, binding=None) -> dict:
        ref = {"platform_id": identity.platform_id, "generation": identity.generation}
        if binding is not None:
            ref["owner_token"] = binding.token
            if self.binding(ref) is not binding:
                raise V2Error("stale_owner", "The event consumer changed.", status=409)
        if route is None and source is None and actor is None:
            return ref
        if (not isinstance(route, SessionRoute) or not isinstance(source, (ReplySource, EventReplySource))
                or not is_trusted(source) or source.route != route
                or route.robot != identity.robot or source.generation != identity.generation):
            raise V2Error("stale_source", "The event source does not belong to this instance.", status=409)
        claims = {"route": [route.scene, route.target, route.user], "actor": text_id(actor),
                  "sent_at": source.sent_at, "received_at": source.received_at, "event_id": source.event_id}
        if isinstance(source, ReplySource):
            claims.update(message_id=source.message_id, ref_idx=source.ref_idx)
        else:
            claims["interaction_id"] = source.interaction_id
        payload = json.dumps(claims, separators=(",", ":"), allow_nan=False)
        signature = self._signature(identity, binding.token if binding else None, payload)
        return {**ref, "source": signature + "." + payload}

    def _read_source(self, identity, signed, binding):
        if len(signed) > 65536 or not signed.isascii():
            raise V2Error("stale_source", "Invalid QQ source encoding.", status=409)
        signature, separator, payload = signed.partition(".")
        # Public host events can acquire a binding; private events require their original owner.
        owners = (None, binding.token) if binding else (None,)
        if not separator or not any(hmac.compare_digest(signature, self._signature(identity, owner, payload))
                                    for owner in owners):
            raise V2Error("stale_source", "Invalid event reference for this instance or owner.", status=409)
        claims = json.loads(payload)
        route = SessionRoute(identity.robot, *claims.pop("route"))
        actor = claims.pop("actor")

        if "message_id" in claims:
            source = mark_trusted(ReplySource(route, identity.generation, interaction_id=None, **claims))
        else:
            source = mark_trusted(EventReplySource(route, identity.generation, **claims))
        return route, source, actor

    def client(self, ref: dict) -> V2Client:
        if (type(ref) is not dict or any(type(k) is not str or type(v) is not str for k, v in ref.items())
                or not {"platform_id", "generation"} <= ref.keys()
                or ref.keys() - {"platform_id", "generation", "source", "owner_token"}):
            raise V2Error("invalid_ref", "Supply a QQ instance or event reference.")
        instance = next((i for i in self.owner.instances if i.identity.platform_id == ref["platform_id"]
                         and i.identity.generation == ref["generation"]), None)
        if instance is None:
            raise V2Error("stale_generation", "No matching QQ instance generation is active.", status=409)
        binding = self.binding(ref) if "owner_token" in ref else None
        route = source = actor = None
        if "source" in ref:
            route, source, actor = self._read_source(instance.identity, ref["source"], binding)

        def guard():
            if self.owner.stopping or instance not in self.owner.instances:
                raise V2Error("stale_generation", "The QQ instance stopped.", status=409)
            if binding is not None:
                self.binding({"owner_token": binding.token})

        client = V2Client(instance.identity, state=instance.client._state, guard=guard,
                          route=route, source=source, actor=actor)
        client.check()
        return client

    def revoke_owner(self, star):
        for entries in (self._bindings, self._pending):
            for key, binding in tuple(entries.items()):
                if binding.star is star:
                    del entries[key]

    def close(self):
        self._pending.clear()
        self._bindings.clear()
        self._source_key = secrets.token_bytes(32)
