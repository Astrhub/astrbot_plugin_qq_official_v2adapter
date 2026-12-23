"""QQ envelope, request, replay and response contracts."""

from qq_v2_sdk import RawEnvelope, RequestSpec, avatar_url, decode_response
from qq_v2_sdk.protocol import (
    CHAT_EVENTS,
    ONCE_RETRY_CODES,
    OPENAPI_BASE,
    RATE_LIMIT_CODES,
    ExpiringSet,
    extract_trace_id,
    openapi_base,
    validate_openapi_url,
)

__all__ = (
    "CHAT_EVENTS",
    "ExpiringSet",
    "ONCE_RETRY_CODES",
    "OPENAPI_BASE",
    "RATE_LIMIT_CODES",
    "RawEnvelope",
    "RequestSpec",
    "avatar_url",
    "decode_response",
    "extract_trace_id",
    "openapi_base",
    "validate_openapi_url",
)
