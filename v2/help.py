"""Read-only, permission-aware command navigation; clicks only prefill normal commands."""
import hashlib
import html
from urllib.parse import quote

from astrbot.core.message.components import Plain
from astrbot.core.message.message_event_result import MessageChain

from .commands import collect_catalog
from .errors import V2Error, unsupported
from .messaging.outbound import MARKDOWN_DENIED
from .messaging.convert import ReplySource
from .models import text_id
from .settings import effective_layout


def node_token(node):
    return hashlib.sha256((node["id"] + (node.get("binding") or "")).encode()).hexdigest()[:16]


def escape_markdown(text):
    text = html.escape(str(text), quote=False)
    for char in "\\`*_{}[]()#+-!|":
        text = text.replace(char, "\\" + char)
    return text


def text_link(command, show, *, scene, enter=False):
    if enter and scene in {"group", "channel"}:
        raise V2Error("unsupported", "cmd-enter is not supported in groups/channels.")
    encoded, label = quote(command, safe=""), quote(show, safe="")
    if max(len(command), len(show), len(encoded), len(label)) > 100:
        return None
    if enter:
        return f'<qqbot-cmd-enter text="{html.escape(encoded, quote=True)}" />'
    return f'<qqbot-cmd-input text="{html.escape(encoded, quote=True)}" show="{html.escape(label, quote=True)}" reference="false" />'


def permitted(node, scene, admin):
    return node["enabled"] and (admin or not any(p == "admin" or scene in {"group", "channel"} and p in {"group_admin", "shared_group_admin"} for p in node["permission"]))


def menu_command(catalog):
    """Resolve the display command prefix for catalog navigation links and buttons."""
    panel_menu = catalog.get("panel_menu")
    if isinstance(panel_menu, dict) and type(panel_menu.get("command")) is str and panel_menu["command"]:
        return panel_menu["command"]
    prefix = catalog.get("prefix", "")
    if type(prefix) is str:
        return prefix + "v2menu"
    raise V2Error("menu_unavailable", "The effective menu command is unavailable.")


def render_help(catalog, settings, query="", *, admin=False, markdown=False):
    nodes = [n for n in catalog["nodes"] if permitted(n, catalog["scene"], admin)]
    prefix = menu_command(catalog)
    query = query.strip()
    args = query.split(maxsplit=2)
    mode = args[0] if args else "home"
    key, page = "", 0
    if mode in {"plugin", "group", "detail"}:
        key = args[1] if len(args) > 1 else ""
        if len(args) > 2:
            try:
                page = int(args[2])
            except ValueError:
                raise V2Error("invalid_menu_page", "Page must be an integer.") from None
    elif mode == "search":
        try:
            page = int(args[1]) if len(args) > 1 else 0
        except ValueError:
            raise V2Error("invalid_menu_page", "Use search <page> <words>.") from None
        key = args[2] if len(args) > 2 else ""
    elif mode in {"home", "system", "plugins"}:
        try:
            page = int(args[1]) if len(args) > 1 else 0
        except ValueError:
            raise V2Error("invalid_menu_page", "Page must be an integer.") from None
    else:
        raise V2Error("invalid_menu_query", "Use home/system/plugins/plugin/group/detail/search.")
    if len(query) > 256 or page < 0:
        raise V2Error("invalid_menu_page", "Menu query exceeds the supported range.")
    selection = settings["panels"][catalog["scene"]]
    selected = selection["selected"] if selection["mode"] == "custom" else [n["id"] for n in nodes if n["system"]]
    rank = {identity: i for i, identity in enumerate(selected)}
    ordered = sorted(nodes, key=lambda n: (rank.get(n["id"], len(rank)), n["plugin"], n["name"], n["id"]))
    entries, breadcrumb, layer, layout_node = [], [settings["title"]], "home", None
    def command(arg):
        return prefix + (" md " if markdown else " ") + arg
    def node_entry(node):
        token = node_token(node)
        target = "group" if node["group"] else "detail"
        desc = node["description"].splitlines()[0][:160] if node["description"] else "未提供说明"
        name = node["name"] if len(node["name"]) <= 512 else "长指令（请在控制台查看完整用法）"
        return {"id": node["id"], "label": name, "description": desc, "command": command(f"{target} {token} 0")}
    if mode == "home":
        entries = [{"id": "system", "label": "系统指令", "description": "适用于当前会话的系统命令", "command": command("system 0")},
                   {"id": "plugins", "label": "插件分类", "description": "按插件浏览，或使用 search 0 关键词", "command": command("plugins 0")}]
        entries += [node_entry(n) for n in ordered if n["id"] in rank and not n.get("menu_entry")]
    elif mode == "plugins":
        plugins = sorted({n["plugin"] for n in nodes if not n["system"] and not n.get("menu_entry")})
        entries = [{"id": name, "label": name, "description": "插件指令", "command": command("plugin " + hashlib.sha256(name.encode()).hexdigest()[:16] + " 0")} for name in plugins]
        breadcrumb.append("插件分类")
        layer = "plugin"
    elif mode == "system":
        entries = [node_entry(n) for n in ordered if n["system"]]
        breadcrumb.append("系统指令")
        layer = "plugin"
    elif mode == "plugin":
        plugins = {n["plugin"] for n in nodes if hashlib.sha256(n["plugin"].encode()).hexdigest()[:16] == key}
        if len(plugins) != 1:
            raise V2Error("menu_node_expired", "This plugin entry is no longer available.")
        plugin = next(iter(plugins))
        entries = [node_entry(n) for n in ordered if n["plugin"] == plugin and n["parent"] is None]
        breadcrumb += ["插件分类", plugin]
        layer, layout_node = "plugin", plugin
    elif mode in {"group", "detail"}:
        matched = [n for n in nodes if node_token(n) == key]
        if len(matched) != 1:
            raise V2Error("menu_node_expired", "Command source, parameters or permission changed; reopen the menu.")
        node = matched[0]
        breadcrumb += [node["plugin"], node["name"]]
        layer, layout_node = mode, node["id"]
        if mode == "group":
            entries = [node_entry(n) for n in ordered if n["parent"] == node["id"]]
        else:
            usage = node["usage"] if len(node["usage"]) <= 1024 else "用法超过文字展示上限；请在控制台查看，不提供截断命令。"
            entries.append({"id": node["id"], "label": usage, "description": node["description"][:320],
                            "command": node["command"] if len(node["command"]) <= 100 else None})
            for param in node["parameters"]:
                label = param["name"] + (" 必填" if param["required"] else " 可选") + " · " + param["type"]
                if param["default_visible"]:
                    label += " · 默认 " + str(param["default"])
                entries.append({"id": "param:" + param["name"], "label": label, "description": param["description"], "command": None})
    else:
        layer = "plugin"
        breadcrumb.append("搜索: " + key)
        entries = [node_entry(n) for n in ordered if key.casefold() in (n["name"] + " " + n["plugin"] + " " + n["description"]).casefold()]
    layout, inheritance = effective_layout(settings, catalog["scene"], layer, layout_node)
    chunks, chunk, size = [], [], 0
    for entry in entries:
        weight = len(entry["label"]) + len(entry["description"]) + len(entry["command"] or "") * 3 + 120
        if chunk and (len(chunk) >= min(layout["page_size"], 5 * layout["columns"] - 4) or size + weight > 2400):
            chunks.append(chunk)
            chunk, size = [], 0
        chunk.append(entry)
        size += weight
    chunks.append(chunk)
    if page >= len(chunks):
        raise V2Error("invalid_menu_page", "Page is outside the available results.")
    title = " > ".join(breadcrumb)
    text_title = title if len(title) <= 512 else settings["title"] + " > 长指令详情"
    lines = [escape_markdown(text_title) if markdown else text_title]
    if markdown and layout["style"] == "heading":
        lines[0] = "## " + lines[0]
    elif markdown and layout["style"] == "quote":
        lines[0] = "> " + lines[0]
    for entry in chunks[page]:
        label, desc = entry["label"], entry["description"]
        link = text_link(entry["command"], label, scene=catalog["scene"]) if markdown and entry["command"] else None
        lines.append(link or (escape_markdown(label) if markdown else label))
        if layout["show_description"] and desc:
            lines.append(escape_markdown(desc) if markdown else desc)
        if entry["command"] and not link:
            lines.append("输入：" + (escape_markdown(entry["command"]) if markdown else entry["command"]))
    def page_arg(number):
        if mode == "search":
            return f"search {number} {key}"
        return f"{mode} {key} {number}" if mode in {"plugin", "group", "detail"} else f"{mode} {number}"
    nav = [("首页", command("home 0"))]
    if mode in {"group", "detail"}:
        node = next(n for n in nodes if node_token(n) == key)
        parent = next((n for n in nodes if n["id"] == node["parent"]), None)
        nav.append(("返回上级", command("group " + node_token(parent) + " 0") if parent else command("plugins 0")))
    if page:
        nav.append(("上一页", command(page_arg(page - 1))))
    if page + 1 < len(chunks):
        nav.append(("下一页", command(page_arg(page + 1))))
    lines += [f"第{page + 1}/{len(chunks)}页 · {len(entries)}项"]
    for label, invocation in nav:
        lines.append((text_link(invocation, label, scene=catalog["scene"]) if markdown else None) or f"{label}：{invocation}")
    if catalog["scene"] in {"group", "channel"}:
        lines.append("仅收@的场景请真实@机器人后发送；文字链只预填，执行仍经正常管线。")
    if mode == "detail":
        lines.append("参数只作提示/预填；权限和参数仍由正常指令管线校验。")
    body = "\n".join(lines)
    if len(body) > 4096 or len(body.encode()) > 16384:
        raise V2Error("menu_too_large", "Menu text exceeds the basic send limit; reduce page size or description.")
    return {"text": body, "page": page, "pages": len(chunks), "total": len(entries), "items": chunks[page],
            "breadcrumb": breadcrumb, "layout": layout, "inheritance": inheritance, "markdown": markdown, "navigation": nav}


def split_menu_query(query):
    keyboard_requested = query == "kb" or query.startswith("kb ")
    markdown = keyboard_requested or query == "md" or query.startswith("md ")
    body = query[2:].strip() if markdown else query
    return body, markdown, keyboard_requested


def load_menu(owner, client, scene, config, body, admin, *, markdown):
    catalog = collect_catalog(config, scene, context=owner.context)
    settings = owner.panels.filter_pins(client, owner.store.get(client.identity.settings_key)["applied"], catalog)
    page = render_help(catalog, settings, body, admin=admin, markdown=markdown)
    return page, settings, catalog


def menu_is_admin(config, actor):
    admins = config.get("admins_id", [])
    return type(actor) is str and bool(actor) and type(admins) is list and actor in admins


def render_menu_page(owner, client, scene, origin, query, *, plain):
    if type(query) is not str:
        raise V2Error("invalid_params", "Menu query must be one string.")
    if query == "kb" or query.startswith("kb "):
        raise V2Error("invalid_params", "Keyboard queries are not served by menu_page.")
    markdown = not plain and (query == "md" or query.startswith("md "))
    body = query[2:].strip() if query == "md" or query.startswith("md ") else query
    config = owner.context.get_config(origin)
    page, _, _ = load_menu(
        owner, client, scene, config, body, menu_is_admin(config, client.qq._actor), markdown=markdown)
    return {"text": page["text"], "markdown": markdown}


_KEYBOARD_BUSINESS = MARKDOWN_DENIED | {305007, 40034029}
_KEYBOARD_LOCAL = {"ticket_capacity", "keyboard_limit", "keyboard_disabled"}


def menu_text_fallback(exc, *, markdown):
    """Allow plain text only after a definite Markdown/keyboard rejection or a local keyboard limit."""
    if not markdown:
        return False
    denied = exc.phase == "rejected" and exc.business_code in _KEYBOARD_BUSINESS
    local = exc.phase == "not_sent" and exc.code in _KEYBOARD_LOCAL
    return denied or local


def _menu_send_result(result, *, fallback, markdown, keyboard):
    """Keep a sent receipt. Tokens, keyboards and ledger internals stay out of the result."""
    if type(result) is not dict or result.get("state") != "sent" or type(result.get("operation_id")) is not str:
        raise V2Error("invalid_service_result", "The menu send did not finish as sent.",
                      status=502, phase="result_unknown")
    message_id = result.get("message_id")
    if type(message_id) is not str or not message_id:
        raise V2Error("invalid_service_result", "The menu send did not finish as sent.",
                      status=502, phase="result_unknown")
    public = {"message_id": message_id, "operation_id": result["operation_id"], "state": "sent"}
    if type(result.get("msg_seq")) is int:
        public["msg_seq"] = result["msg_seq"]
    return {"sent": True, "fallback": fallback, "markdown": markdown, "keyboard": keyboard,
            "operation_id": result["operation_id"], "result": public}


async def _send_keyboard_page(tickets, route, actor, catalog, settings, page, body, admin, send_chain):
    """Send one rendered keyboard page and fall back once to plain text on definite keyboard rejection."""
    keyboard = None
    try:
        if route.scene not in {"group", "c2c"} or not settings["extensions"]["keyboard_enabled"]:
            text = "当前场景或开关未启用回调键盘；保留文字预填帮助。\n" + page["text"]
            result = await send_chain(text, markdown=True, keyboard=None)
            return result, False, True, False
        if tickets is None:
            raise unsupported("This instance has no keyboard service.")
        from .extensions.keyboard import build_owned_keyboard
        keyboard = build_owned_keyboard(tickets, route, actor, catalog, page)
        result = await send_chain(page["text"], markdown=True, keyboard=keyboard)
        return result, False, True, True
    except V2Error as exc:
        if keyboard is not None and exc.phase in {"not_sent", "rejected"}:
            keyboard.revoke()
        if not menu_text_fallback(exc, markdown=True):
            raise
        plain = render_help(catalog, settings, body, admin=admin, markdown=False)
        text = "键盘/Markdown被明确拒绝或不可用，改用纯文本帮助。\n" + plain["text"]
        result = await send_chain(text, markdown=False, keyboard=None)
        return result, True, False, False


async def deliver_menu_keyboard(owner, client, scene, origin, query):
    """Send one kb menu through the bound client. Tickets and the client stay here."""
    if type(query) is not str:
        raise V2Error("invalid_params", "Menu query must be one string.")
    body, _markdown, keyboard_requested = split_menu_query(query)
    if not keyboard_requested:
        raise V2Error("invalid_params", "Keyboard queries must start with kb.")
    source, route, actor = client._source, client._route, client.qq._actor
    if (type(source) is not ReplySource or route is None or route != source.route or route.scene != scene
            or route.robot != client.identity.robot or source.generation != client.identity.generation):
        raise V2Error("reply_source_required", "Menu keyboards require a signed chat reply reference.", status=409)
    text_id(actor)
    config = owner.context.get_config(origin)
    admin = menu_is_admin(config, actor)
    page, settings, catalog = load_menu(owner, client, scene, config, body, admin, markdown=True)
    tickets = getattr(getattr(client._state, "extensions", None), "tickets", None)

    async def send_chain(text, *, markdown, keyboard=None):
        chain = MessageChain([Plain(text)]).use_markdown(markdown)
        return await client.send(route, chain, keyboard=keyboard)

    result, fallback, used_markdown, used_keyboard = await _send_keyboard_page(
        tickets, route, actor, catalog, settings, page, body, admin, send_chain)
    return _menu_send_result(result, fallback=fallback, markdown=used_markdown, keyboard=used_keyboard)


async def deliver_navigation_menu(owner, event, ticket, tickets):
    """Deliver the next keyboard page for a redeemed navigation ticket using its interaction reply source."""
    menu_cmd = ticket.get("node_command")
    command = ticket.get("command")
    if type(menu_cmd) is not str or not menu_cmd or type(command) is not str or not command.startswith(menu_cmd + " kb "):
        raise V2Error("invalid_keyboard_command", "Navigation must target a kb menu query.")
    body, _markdown, keyboard_requested = split_menu_query(command[len(menu_cmd) + 1:])
    if not keyboard_requested:
        raise V2Error("invalid_keyboard_command", "Navigation must target a kb menu query.")
    catalog = tickets.catalog(event.route)
    settings = owner.store.get(event.bot.identity.settings_key)["applied"]
    if getattr(owner, "panels", None) is not None:
        settings = owner.panels.filter_pins(event.bot, settings, catalog)
    admin = menu_is_admin(tickets.config(event.route), ticket["actor"])
    page = render_help(catalog, settings, body, admin=admin, markdown=True)

    async def send_chain(text, *, markdown, keyboard=None):
        if keyboard is not None:
            return await event.send_card(text, keyboard)
        return await event.send(MessageChain([Plain(text)]).use_markdown(markdown))

    await _send_keyboard_page(tickets, event.route, ticket["actor"], catalog, settings, page, body, admin, send_chain)
