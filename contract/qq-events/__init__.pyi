"""QQ event and button delivery to a service registered by the consumer plugin.

Declare async accept_binding(challenge: str, token: str) -> bool and async
on_event(notice: dict) -> None and/or on_button(notice: dict) -> None on the
consumer's own protocol. Accept and retain a token only for a pending challenge.
Use it as owner_token on an instance ref. Before acting on a notice, require
its ref.owner_token to match your live token: other plugins can also acquire
your service handle. Forward private notice refs intact.

on_event receives subscription_id, ref, payload (QQ envelope), context (with
receipt and recovered), key, known, intent, diagnostic and schema validation
fields. Only live chat sources include a reply source. on_button receives ref,
interaction (metadata for the confirmed click) and data (the value at issue).
Its reply source and actor belong to the admitted click.

Button permission values are member, admin, group_admin and shared_group_admin.
filter_handler is the full name of a live, non-command message handler owned by
the consumer. Its filters run on the click; its handler method is not invoked.
"""

from typing import Protocol

from astrbot.api.star import service_contract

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
