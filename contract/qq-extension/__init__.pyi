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
