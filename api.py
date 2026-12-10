"""Compatibility helpers for constructing QQ V2 media cards."""

from .v2.media.types import MediaInput
from .v2.messaging.cards import media_card

__all__ = ["media_card", "MediaInput"]
