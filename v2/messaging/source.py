"""Private trust markers for host-created QQ message sources."""

_TRUST_TOKEN = object()


def mark_trusted(source):
    object.__setattr__(source, "_qq_v2_trust", _TRUST_TOKEN)
    return source


def is_trusted(source):
    return getattr(source, "_qq_v2_trust", None) is _TRUST_TOKEN
