"""Validate opaque string identifiers without importing AstrBot models."""

from qq_v2_sdk import text_id
from qq_v2_sdk.identifiers import child_operation_id

__all__ = (
    "child_operation_id",
    "text_id",
)
