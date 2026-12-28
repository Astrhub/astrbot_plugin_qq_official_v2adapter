"""Static Protocol conformance checks verified by Pyright."""

from .events import EventService, QQEvents
from .extension import ExtensionService, QQExtension
from .transfers import QQTransfers, TransferService


def _check_explicit_services(
    extension: ExtensionService,
    events: EventService,
    transfers: TransferService,
) -> tuple[QQExtension, QQEvents, QQTransfers]:
    return (extension, events, transfers)
