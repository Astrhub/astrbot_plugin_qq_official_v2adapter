"""JSON service boundaries over the instance- and owner-bound V2 client."""

import base64
import inspect
import math
from functools import wraps
from typing import Any

from astrbot.core.message.components import ActionRow, Json
from qq_v2_sdk import RequestSpec, V2Error, unsupported

from ..client import ACTION_PARAMS, COMPAT_ACTIONS, LOCAL_ACTIONS
from .native_contract import QQNative, QQOneBot

__all__ = ["QQNative", "QQOneBot", "NativeService", "OneBotService"]

_ONEBOT_ACTIONS = frozenset(COMPAT_ACTIONS | LOCAL_ACTIONS)
_FILE_DATA_BYTES = 5 * 1024 * 1024
_PAGE_METHODS = {
    "iter_group_members": "get_group_member_list",
    "iter_group_member_blacklist": "get_group_member_blacklist",
    "iter_group_join_requests": "get_group_join_requests",
    "iter_group_announces": "get_group_announces",
    "iter_join_approval_strategies": "get_join_approval_strategies",
    "iter_panels": "get_panels",
    "iter_guild_role_members": "get_guild_role_members",
    "iter_reaction_users": "get_reaction_users",
    "iter_guild_members": "get_guild_members",
    "iter_me_guilds": "me_guilds",
}


def _json_copy(value: Any) -> Any:
    """Detach plain JSON containers without invoking object conversion hooks."""
    kind = type(value)
    if value is None or kind is str or kind is int or kind is bool:
        return value
    if kind is float and math.isfinite(value):
        return value
    if kind is list:
        return [_json_copy(item) for item in value]
    if kind is dict and all(type(key) is str for key in value):
        return {key: _json_copy(item) for key, item in value.items()}
    raise ValueError("Expected finite, plain JSON values and string object keys.")


def _arguments(value: Any) -> Any:
    try:
        return _json_copy(value)
    except (ValueError, RecursionError):
        raise V2Error("invalid_params", "Service arguments must be plain, finite JSON.") from None


def _result(value) -> Any:
    try:
        return _json_copy(value)
    except (ValueError, RecursionError):
        raise V2Error("invalid_service_result", "The operation did not return plain JSON.",
                      status=502, phase="result_unknown") from None


def _client(runtime, ref):
    if type(ref) is not dict:
        raise V2Error("invalid_params", "An instance reference object is required.")
    return runtime.client(_arguments(ref))


def _file_data(encoded):
    if type(encoded) is not str or not encoded:
        raise V2Error("invalid_media_input", "file_data must be nonempty standard base64 text.")
    if len(encoded) > 4 * ((_FILE_DATA_BYTES + 2) // 3):
        raise V2Error("media_too_large", "Decoded file_data exceeds 5 MiB.", status=413)
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise V2Error("invalid_base64", "file_data is not valid standard base64.") from None
    if len(data) > _FILE_DATA_BYTES:
        raise V2Error("media_too_large", "Decoded file_data exceeds 5 MiB.", status=413)
    return data


def _native_segment(segment):
    if type(segment) is not dict or segment.keys() != {"type", "data"} or type(segment["type"]) is not str:
        raise V2Error("invalid_message", "Supply a message segment with type and data.")
    kind, data = segment["type"], segment["data"]
    if type(data) is not dict:
        raise V2Error("invalid_message", "Segment data must be an object.")
    if kind == "json":
        payload = data["data"] if data.keys() == {"data"} else data
        if type(payload) is not dict:
            raise V2Error("invalid_message", "A native Json card requires a JSON object.")
        return Json(payload)
    if kind == "actionrow":
        try:
            return ActionRow(**data)
        except (ValueError, TypeError):
            raise V2Error("invalid_message", "Invalid portable action row.") from None
    if kind in {"image", "record", "video", "file", "_qq_file"}:
        if "url" in data:
            url = data.pop("url")
            if data.get("file") and url and data["file"] != url:
                raise V2Error("invalid_message", "A media segment must identify one source.")
            data["file"] = data.get("file") or url
        return {"type": "_qq_file" if kind == "file" else kind, "data": data}
    return segment


class NativeService:
    def __init__(self, runtime):
        self._runtime = runtime

    async def list_instances(self) -> list[dict]:
        return _result(self._runtime.list_instances())

    async def capabilities(self, ref: dict) -> dict:
        return _result(_client(self._runtime, ref).capabilities())

    async def get_status(self, ref: dict) -> dict:
        return _result(await _client(self._runtime, ref).call_action("get_status"))

    async def request(self, ref: dict, spec: dict) -> dict:
        client = _client(self._runtime, ref)
        spec = _arguments(spec)
        if (type(spec) is not dict or not {"method", "path"} <= spec.keys()
                or spec.keys() - {"method", "path", "params", "json_body", "environment"}):
            raise V2Error("invalid_request", "Specify method, path and optional params, json_body or environment.")
        if spec["method"] not in ("GET", "HEAD"):
            raise unsupported("Arbitrary writes are unavailable; use a named QQ operation.")
        environment = client.identity.robot.environment
        if spec.get("environment", environment) != environment:
            raise V2Error("invalid_request", "The request must use the referenced instance's environment.")
        if spec.get("params") is not None and type(spec["params"]) is not dict:
            raise V2Error("invalid_request", "Query parameters must be a JSON object.")
        request = RequestSpec(environment, spec["method"], spec["path"], spec.get("params"), spec.get("json_body"))
        response = await client.qq.request(request)
        return _result({"data": response.data, "status": response.status,
                        "trace_id": response.trace_id, "phase": response.phase})

    async def send(self, ref: dict, scene: str, target: str, message: str | dict | list, *,
                   markdown: bool | None = None, operation_id: str | None = None) -> dict:
        client = _client(self._runtime, ref)
        scene, target, message, markdown, operation_id = _arguments([scene, target, message, markdown, operation_id])
        if not isinstance(message, str):
            parts = message if isinstance(message, list) else [message]
            if not 1 <= len(parts) <= 64:
                raise V2Error("invalid_message", "Supply between 1 and 64 message segments.")
            message = [_native_segment(p) for p in parts]
        return _result(await client.qq.send(scene, target, message, markdown=markdown, operation_id=operation_id))


def _forward(declaration):
    name = declaration.__name__
    profile = name.startswith("profiles_")
    target = name.removeprefix("profiles_") if profile else _PAGE_METHODS.get(name, name)
    signature = inspect.signature(declaration)
    signature = signature.replace(parameters=list(signature.parameters.values())[2:])
    extra = next((p.name for p in signature.parameters.values() if p.kind == p.VAR_KEYWORD), None)

    @wraps(declaration)
    async def call(self, ref, *args, **kwargs):
        try:
            bound = signature.bind(*args, **kwargs)
        except TypeError as exc:
            raise V2Error("invalid_params", str(exc)) from None
        bound.apply_defaults()
        params = _arguments(bound.arguments)
        if extra:
            fields = params.pop(extra)
            if fields.keys() & {"self", "guard", "_guard", "owner"}:
                raise V2Error("invalid_params", "Only documented mutation fields are accepted.")
            params.update(fields)
        client = _client(self._runtime, ref)
        if name in {"post_group_file", "post_c2c_file"} and params["file_data"] is not None:
            params["file_data"] = _file_data(params["file_data"])
        view = client.qq.profiles if profile else client.qq
        value = getattr(view, target)(**params)
        return _result(await value if inspect.isawaitable(value) else value)

    return call


# Only methods explicitly declared on QQNative become entry points, including management aliases.
for _name, _declaration in vars(QQNative).items():
    if not _name.startswith("_") and _name not in vars(NativeService) and inspect.iscoroutinefunction(_declaration):
        setattr(NativeService, _name, _forward(_declaration))


class OneBotService:
    def __init__(self, runtime):
        self._runtime = runtime

    async def call_action(self, ref: dict, action: str, params: dict) -> dict | list:
        if type(action) is not str or not action:
            raise V2Error("invalid_action", "Action must be a nonempty string.")
        if action not in _ONEBOT_ACTIONS:
            raise unsupported("Not a supported OneBot action; use qq-native for named QQ operations.")
        if type(params) is not dict:
            raise V2Error("invalid_params", "OneBot parameters must be a JSON object.")
        params = _arguments(params)
        if params.keys() - ACTION_PARAMS.get(action, {}):
            raise V2Error("invalid_params", "Unsupported OneBot action parameters.")
        client = _client(self._runtime, ref)
        return _result(await client.call_action(action, **params))
