"""Auditable official HTTP targets; presence here never enables arbitrary writes."""

from qq_v2_sdk import HTTP_TARGETS, Endpoint

__all__ = (
    "Endpoint",
    "HTTP_TARGETS",
)
