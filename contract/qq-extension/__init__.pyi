"""Read the host command catalog and v2menu pages through the QQ V2 provider.

Require a live owner_token on ref. platform_id and generation must name a
current instance. Pass scene as c2c, group, channel or dm. A normal chat
qq_v2_ref has no source; when source is present, scene must match it.

command_catalog options accept only unified_msg_origin. menu_page options
accept unified_msg_origin and plain. Pass the event session to use that
session's host config. Omit it to use the host default config.

command_catalog returns the catalog JSON. menu_page returns text and markdown
for one plain or md help page. It does not send, execute a handler, or issue a
keyboard ticket. Admin state comes from the verified source actor and that
session's admins_id; no source or actor means not an admin. Neither call
returns a client, database, HTTP session, token or async generator.
send_menu_keyboard accepts only qq_v2_reply_ref plus the caller's owner_token.
The service holds the keyboard tickets and does not return them, the client, or a token.
A non-group/c2c scene or a disabled keyboard sends explanatory Markdown and issues no ticket.
Definite Markdown/keyboard rejection, ticket_capacity, keyboard_limit, or keyboard_disabled
revokes unused tickets and sends plain text from the same source. Timeouts, 5xx, unknown,
partial, permission, content, and source errors are raised without another send.

routed_catalogs returns primary plus deduplicated catalog variants across AstrBot routing
profiles for the bound instance and scene. observed_targets checks up to 20 target OpenIDs
against this robot's active, unexpired target observations without returning row metadata.

panel_status reads, for the bound instance and scene, whether panel writes are enabled in the
applied (not draft) settings, whether remote menu sync is on, and whether this robot's legacy
managed panels block a new owner. It sends nothing to QQ, changes no state and returns no
panel ID, operation ID, platform ID, token or configuration. An unfinished panel_sync
operation in the ledger blocks the robot-wide summary as unresolved_legacy_op without
exposing its operation ID. When the message store, the panel coordinator or the extension
ledger is unavailable, closed or unreliable it fails closed.
"""

from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("qq-extension")
class QQExtension(Protocol):
    """Read the host command catalog and one rendered v2menu page."""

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
        """Report the applied panel write switch, remote sync switch and legacy managed-panel blockers.

        Read-only: no panel ID, operation ID, platform ID, token or configuration is returned.
        """
        ...
