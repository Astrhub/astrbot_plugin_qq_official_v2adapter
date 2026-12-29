from types import SimpleNamespace

from astrbot.core.star.filter.command import CommandFilter, GreedyStr
from astrbot.core.star.filter.command_group import CommandGroupFilter
from astrbot.core.star.filter.permission import PermissionType, PermissionTypeFilter
from astrbot.core.star.star_handler import EventType, StarHandlerMetadata


def freeze(value):
    if isinstance(value, dict):
        return tuple((key, freeze(item)) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return tuple(freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(freeze(item) for item in value)
    return value


def fixtures():
    handlers, plugins = [], {}

    def add(name, *, module="astrbot.builtin_stars.builtin_commands.main", method=None, parent=None, group=False):
        async def fn(self, event):
            raise AssertionError("metadata reads must never execute a command")
        method = method or name
        md = StarHandlerMetadata(EventType.AdapterMessageEvent, module + "_" + method, method, module, fn, [], "description")
        command = CommandGroupFilter(name, parent_group=parent) if group else CommandFilter(name, alias={name + "alias"}, handler_md=md,
                          parent_command_names=parent.get_complete_command_names() if parent else None)
        if parent:
            parent.add_sub_command_filter(command)
        md.event_filters = [command]
        handlers.append(md)
        plugins[module] = SimpleNamespace(name=module, activated=True,
                                           star_cls=object(), reserved=module.startswith("astrbot.builtin_stars."))
        return md, command

    add("help")
    parent_md, parent = add("admin", group=True)
    parent_md.event_filters.append(PermissionTypeFilter(PermissionType.ADMIN))
    child_md, child = add("child", parent=parent)
    child.handler_params = {"required_optional": int | None, "default": 3, "token": "do-not-leak", "rest": GreedyStr}
    add("plugin", module="data.plugins.sample.main")
    return handlers, plugins, add, child_md, child
