"""JSON command catalog, v2menu pages, signed menu-keyboard sends and read-only panel status."""

from typing import Protocol

from astrbot.api.star import service_contract
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from qq_v2_sdk import V2Error

from ..commands import collect_catalog, routed_configs
from ..models import SCENES, SessionRoute, text_id
from ..panels import legacy_panel_rows, unresolved_panel_sync
from .native import _arguments, _result


@service_contract("qq-extension")
class QQExtension(Protocol):
    """Read the effective host command catalog for one bound QQ instance."""

    async def command_catalog(self, ref: dict, scene: str, options: dict | None = None) -> dict:
        """Return catalog nodes, permissions, parameter summaries and the catalog version."""
        ...

    async def menu_page(self, ref: dict, scene: str, query: str, options: dict | None = None) -> dict:
        """Return one text or Markdown help page. Does not send or issue keyboard tickets."""
        ...

    async def send_menu_keyboard(self, ref: dict, scene: str, query: str, options: dict | None = None) -> dict:
        """Send one kb menu for a signed chat reply. Does not return tickets or a client."""
        ...

    async def routed_catalogs(self, ref: dict, scene: str) -> dict:
        """Return the primary scene catalog and unique routed config variants for conflict checks."""
        ...

    async def observed_targets(self, ref: dict, scene: str, targets: list[str]) -> dict:
        """Check whether target OpenIDs have active, unexpired observations for this robot and scene."""
        ...

    async def panel_status(self, ref: dict, scene: str) -> dict:
        """Report applied panel write and remote sync switches plus legacy managed-panel blockers.

        Read-only. Returns no panel ID, operation ID, platform ID, token or configuration.
        """
        ...


class ExtensionService:
    def __init__(self, runtime):
        self._runtime = runtime

    def _bound(self, ref, scene, options, allowed, message):
        if type(ref) is not dict:
            raise V2Error("invalid_params", "An instance reference object is required.")
        ref = _arguments(ref)
        if "owner_token" not in ref:
            raise V2Error("stale_owner", "A live consumer binding is required.", status=409)
        client = self._runtime.client(ref)
        if type(scene) is not str or scene not in SCENES:
            raise V2Error("invalid_scene", "Unknown scene.")
        # Normal chat refs omit source. A signed source still fixes the scene.
        if client._route is not None and client._route.scene != scene:
            raise V2Error("stale_source", "Scene does not match the event reference.", status=409)
        if options is None:
            options = {}
        else:
            options = _arguments(options)
        if type(options) is not dict or options.keys() - allowed:
            raise V2Error("invalid_params", message)
        origin = options.get("unified_msg_origin")
        if origin is not None:
            if type(origin) is not str or not origin or len(origin) > 2048 or any(ord(c) < 32 for c in origin):
                raise V2Error("invalid_params", "unified_msg_origin must be one session string.")
            try:
                session = MessageSession.from_str(origin)
            except (ValueError, TypeError):
                raise V2Error("invalid_session", "unified_msg_origin is not a host session.") from None
            expected = MessageType.GROUP_MESSAGE if scene in {"group", "channel"} else MessageType.FRIEND_MESSAGE
            if session.platform_id != client.identity.platform_id or session.message_type is not expected:
                raise V2Error("identity_mismatch", "The session does not belong to this instance and scene.", status=409)
        return client, options, origin

    async def command_catalog(self, ref: dict, scene: str, options: dict | None = None) -> dict:
        client, _options, origin = self._bound(
            ref, scene, options, {"unified_msg_origin"}, "Options accept only unified_msg_origin.")
        config = self._runtime.owner.context.get_config(origin)
        return _result(collect_catalog(config, scene, context=self._runtime.owner.context))

    async def menu_page(self, ref: dict, scene: str, query: str, options: dict | None = None) -> dict:
        client, options, origin = self._bound(
            ref, scene, options, {"unified_msg_origin", "plain"},
            "Options accept only unified_msg_origin and plain.")
        plain = options.get("plain", False)
        if type(plain) is not bool:
            raise V2Error("invalid_params", "plain must be a boolean.")
        from ..help import render_menu_page
        return _result(render_menu_page(self._runtime.owner, client, scene, origin, query, plain=plain))

    async def send_menu_keyboard(self, ref: dict, scene: str, query: str, options: dict | None = None) -> dict:
        """Send one kb menu for a signed chat reply. Does not return tickets or a client."""
        client, _options, origin = self._bound(
            ref, scene, options, {"unified_msg_origin"}, "Options accept only unified_msg_origin.")
        if origin is not None and client._route is not None:
            expected = client._route.public_session(
                client.identity.platform_id,
                sender=client.qq._actor if client._route.scene == "dm" else None,
            )
            if origin != str(expected):
                raise V2Error("identity_mismatch", "The session does not match the signed reply source.", status=409)
        from ..help import deliver_menu_keyboard
        return _result(await deliver_menu_keyboard(self._runtime.owner, client, scene, origin, query))

    async def routed_catalogs(self, ref: dict, scene: str) -> dict:
        """Return the primary scene catalog and unique routed config variants for conflict checks."""
        client, _options, _origin = self._bound(
            ref, scene, None, set(), "routed_catalogs accepts no options.")
        context = self._runtime.owner.context
        catalogs = [collect_catalog(cfg, scene, context=context) for cfg in routed_configs(context, client.identity, scene)]
        primary = catalogs[0]
        seen, variants = set(), []
        for catalog in catalogs:
            version = catalog["version"]
            if version not in seen:
                seen.add(version)
                variants.append(catalog)
        return _result({"scene": scene, "primary": primary, "variants": variants})

    async def observed_targets(self, ref: dict, scene: str, targets: list[str]) -> dict:
        """Check whether target OpenIDs have active, unexpired observations for this robot and scene."""
        client, _options, _origin = self._bound(
            ref, scene, None, set(), "observed_targets accepts no options.")
        targets = _arguments(targets)
        if type(targets) is not list or len(targets) > 20 or any(type(t) is not str for t in targets):
            raise V2Error("invalid_params", "Supply at most 20 string target identifiers.")
        checked = [text_id(t) for t in targets]
        if len(set(checked)) != len(checked):
            raise V2Error("invalid_params", "Duplicate target identifiers are not accepted.")
        store = getattr(self._runtime.owner, "messages", None)
        if store is None or getattr(store, "closed", False):
            raise V2Error("service_stopped", "Message state is unavailable.", status=503)
        observed, missing = [], []
        for target in checked:
            if store.has_target(SessionRoute(client.identity.robot, scene, target)):
                observed.append(target)
            else:
                missing.append(target)
        return _result({"scene": scene, "observed": observed, "missing": missing})

    async def panel_status(self, ref: dict, scene: str) -> dict:
        """Report applied panel write and remote sync switches plus legacy managed-panel blockers."""
        client, _options, _origin = self._bound(ref, scene, None, set(), "panel_status accepts no options.")
        owner = self._runtime.owner
        managed = legacy_panel_rows(owner, client.identity.platform_id, client.identity, require_messages=True)
        row = managed[scene]
        applied = owner.store.get(client.identity.settings_key)["applied"]
        robot_blockers = {blocker for item in managed.values() for blocker in item["blockers"]}
        if unresolved_panel_sync(owner, client.identity):
            robot_blockers.add("unresolved_legacy_op")
        return _result({
            "scene": scene,
            "panel_writes": applied.get("extensions", {}).get("panel_writes") is True,
            "remote_menu_sync": owner.config.get("remote_menu_sync") is True,
            "legacy": {
                "state": row["state"],
                "enabled": row["enabled"],
                "foreign_owner": row["platform_id"] not in (None, client.identity.platform_id),
                "has_panel": row["panel_id"] is not None,
                "has_pending": row["has_pending"],
                "has_manual": row["has_manual"],
                "migratable": row["migratable"],
                "blockers": list(row["blockers"]),
            },
            "robot_legacy_migratable": not robot_blockers,
            "robot_legacy_blockers": sorted(robot_blockers),
        })
