"""Normalize owned platform configuration without writing the host configuration."""
import copy

from . import PLATFORM_TYPE, PLATFORM_TYPES, WEBHOOK_TYPE
from .errors import V2Error

DEFAULT_INTENTS = 1174409216
INTENT_BOOL_FIELDS = {"intent_public_guild_messages": 30, "intent_interaction": 26,
                      "intent_group_and_c2c_event": 25, "intent_direct_message": 12}
KNOWN_INTENTS = sum(1 << bit for bit in INTENT_BOOL_FIELDS.values())
MAX_AUTO_SHARDS = 32


def intent_switches(intents):
    """Project the canonical intents mask onto the four known switches."""
    return {name: bool(intents & (1 << bit)) for name, bit in INTENT_BOOL_FIELDS.items()}


def normalize_connection(config):
    value = copy.deepcopy(config)
    kind = value.get("type", PLATFORM_TYPE)
    if kind not in PLATFORM_TYPES:
        raise V2Error("invalid_transport", "Not an owned QQ V2 platform type.")
    transport = value.get("transport", "webhook" if kind == WEBHOOK_TYPE else "websocket")
    if transport not in {"websocket", "webhook"} or kind == WEBHOOK_TYPE and transport != "webhook":
        raise V2Error("config_conflict", "Platform type and legacy transport disagree.")
    # Legacy sandbox inputs are ignored outright: this adapter always connects to production.
    value.pop("is_sandbox", None)
    value.pop("environment", None)
    use_markdown = value.get("use_markdown", True)
    if type(use_markdown) is not bool:
        raise V2Error("invalid_config", "use_markdown must be a boolean.")
    image_material = value.get("markdown_image_material", True)
    if type(image_material) is not bool:
        raise V2Error("invalid_config", "markdown_image_material must be a boolean.")
    reply_markdown = value.get("reply_markdown", True)
    if type(reply_markdown) is not bool:
        raise V2Error("invalid_config", "reply_markdown must be a boolean.")
    mode = value.get("shard_mode", "manual" if "shard" in value else "auto")
    shard = value.get("shard", [0, 1])
    if mode not in {"auto", "manual"}:
        raise V2Error("invalid_shard", "Shard mode must be auto or manual.")
    if (not isinstance(shard, (list, tuple)) or len(shard) != 2
            or any(type(n) is not int for n in shard) or not 0 <= shard[0] < shard[1] <= 1024):
        raise V2Error("invalid_shard", "Expected [index, count], count at most 1024.")
    if (transport == "webhook" or mode == "auto") and list(shard) != [0, 1]:
        raise V2Error("invalid_shard", "Only manual WebSocket mode accepts an explicit shard pair.")
    intents = value.get("intents", DEFAULT_INTENTS)
    if type(intents) is not int or not 0 <= intents < 2**32:
        raise V2Error("invalid_intents", "Expected a uint32 intents mask.")
    # Stated switches win for known bits; unstated switches and custom bits stay with the mask.
    stated = {name: value.pop(name) for name in INTENT_BOOL_FIELDS if name in value}
    if stated:
        if any(type(flag) is not bool for flag in stated.values()):
            raise V2Error("invalid_intents", "Intent switches must be boolean.")
        for name, bit in INTENT_BOOL_FIELDS.items():
            if name in stated:
                intents = (intents | (1 << bit)) if stated[name] else intents & ~(1 << bit)
    value.update(type=WEBHOOK_TYPE if transport == "webhook" else PLATFORM_TYPE, transport=transport,
                 environment="production", use_markdown=use_markdown, reply_markdown=reply_markdown,
                 markdown_image_material=image_material, shard_mode=mode,
                 shard=list(shard), intents=intents, **intent_switches(intents))
    return value


def saved_connection(config):
    value = normalize_connection(config)
    for key in ("environment", "transport", "unified_webhook_mode", "logo_token", "onebot"):
        value.pop(key, None)
    return value


def receiver_conflict(left, right):
    if left.platform_id == right.platform_id:
        return True
    return left.robot == right.robot and (
        "webhook" in (left.transport, right.transport) or "auto" in (left.shard_mode, right.shard_mode)
        or left.shard[1] != right.shard[1] or left.shard[0] == right.shard[0])
