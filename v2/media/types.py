"""Explicit input policy; a chat string alone never authorizes a local read."""
from astrbot.core.message.components import File, Image, Record, Video
from qq_v2_sdk import FilePart, MediaInput

from ..errors import V2Error

__all__ = ("FilePart", "MediaInput", "native_media_input")


def native_media_input(value):
    """Map AstrBot components to the same validated media input used by ordinary sends."""
    if type(value) is MediaInput:
        return value.validate()
    kind = {Image: "image", Record: "record", Video: "video", File: "file"}.get(type(value))
    if kind is None:
        raise V2Error("invalid_media_input", "Use an AstrBot media component or MediaInput.")
    source = (value.file_ if type(value) is File else value.file) or value.url
    return MediaInput(kind, source, getattr(value, "name", None) or "upload").validate()
