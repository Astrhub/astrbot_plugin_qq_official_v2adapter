"""Read the host command catalog through the QQ V2 provider.

Require a live owner_token on ref. platform_id and generation must name a
current instance. Pass scene as c2c, group, channel or dm. A normal chat
qq_v2_ref has no source; when source is present, scene must match it.

options accepts only unified_msg_origin. Pass the event session to use that
session's host config. Omit it to use the host default config. The result is
the catalog JSON: nodes (permission, parameters, binding, enabled, reasons),
scene, prefix, scope, warning and version. version is the catalog fingerprint.
The call does not execute filters or handlers, and it does not return a client,
database, HTTP session, token or async generator.
"""

from typing import Protocol

from astrbot.api.star import service_contract


@service_contract("qq-extension")
class QQExtension(Protocol):
    """Read the effective host command catalog for one bound QQ instance."""

    async def command_catalog(self, ref: dict, scene: str, options: dict | None = None) -> dict:
        """Return catalog nodes, permissions, parameter summaries and the catalog version."""
        ...
