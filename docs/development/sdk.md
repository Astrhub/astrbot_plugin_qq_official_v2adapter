# QQ 插件服务接入指南

从适配器 v1.0.0 起，第三方插件通过 AstrBot 的 `ctx.service` 调用 QQ，不需要导入适配器的 Python 模块。提供方 ID 是 `astrhub/astrbot_plugin_qq_official_v2adapter`。在事件处理函数中，如果只想回复当前消息，仍然可以直接用 `event.send(...)` 或 `yield event.plain_result(...)`。

| 服务 | 用途 |
| --- | --- |
| [`qq-native`](../../contract/qq-native/__init__.pyi) | 发现实例、调用 QQ 具名 API、发送消息、读取资料和操作状态 |
| [`qq-onebot`](../../contract/qq-onebot/__init__.pyi) | 通过 `call_action(ref, action, params)` 调用支持的 OneBot v11 OpenID 子集 |
| [`qq-events`](../../contract/qq-events/__init__.pyi) | 绑定消费插件、订阅事件、查询收件进度、签发按钮 |
| [`qq-transfers`](../../contract/qq-transfers/__init__.pyi) | 使用任务 ID 分片上传或分段输入文本流 |
| [`qq-extension`](../../contract/qq-extension/__init__.pyi) | 读取命令目录与路由变体、检查已观测目标、返回 v2menu 帮助文本，代发已签名回复引用上的 kb 键盘，并只读查询面板写入开关与旧托管阻断 |

表中的 `.pyi` 供查阅签名和静态类型检查，不是运行时导入入口。例如，在宿主事件处理函数中查询当前 QQ 实例的状态，不需要先绑定消费方：

```python
ref = event.get_extra("qq_v2_ref")
if ref is not None:
    native = await self.context.service.require("astrhub/astrbot_plugin_qq_official_v2adapter", "qq-native", timeout=0)
    status = await native.get_status(ref)
```

`timeout=0` 表示服务不可用就立即抛出 `ServiceUnavailableError`。需要跟随服务加载和卸载时，在组件上声明 `@requires_services`，在插件 `initialize()` 中调用 `ctx.service.attach(组件)`。宿主在服务齐备后注入句柄并调用 `on_services_ready()`，服务丢失时移除句柄并调用 `on_services_lost()`。

## 选择实例和回复来源

- **宿主 QQ 事件**：从 `event.get_extra("qq_v2_ref")` 取 `ref`；其他平台的事件没有这个字段。`ref` 带 `platform_id`、`generation`，只有适配器能核实来源时才带 `source`。把原引用传给服务即可保留回复来源；不要用消息 ID 或会话字符串拼造 `source`。
- **聊天回复引用**：有真实 `ReplySource` 的普通聊天另给出 `qq_v2_reply_ref`（`platform_id`、`generation` 和签名 `source`），不写入 `qq_v2_ref`。交给 `send_menu_keyboard` 时附上消费方自己的 `owner_token`。没有来源，或来源是互动 `EventReplySource` 时，不生成。
- **后台任务**：`await native.list_instances()` 返回当前实例引用。按配置的 `platform_id` 选定实例，使用返回的 `generation`。实例根引用没有聊天来源。平台重载后要重新选择代次，不能据此重发旧操作。
- **订阅、回调按钮、分片与流任务**需要消费插件的绑定。把令牌加到宿主事件或实例引用的**副本**：`owned_ref = {**ref, "owner_token": token}`。反向回调的 `notice["ref"]` 已经绑定到接收方，后续 QQ 调用直接沿用它。不要把令牌或完整私有引用放进宿主事件、卡片、按钮数据、日志或对外响应。

## 最小接入示例

下面的插件给指定测试群提供“查状态”按钮。启用 `keyboard_enabled` 和群 @、按钮互动所需的 Intents 后，AstrBot 管理员在目标群执行 `/qqwatch` 开始订阅；平台重载后再次执行即可绑定新代次。

在消费插件目录 `astrbot_plugin_qq_status_demo/` 中放置以下两个文件。先写 `metadata.yaml`：

```yaml
name: astrbot_plugin_qq_status_demo
author: example
desc: 在测试群查看 QQ 实例状态
version: v1.0.0
astrbot_version: ">=4.30.4"
dependencies:
  astrhub/astrbot_plugin_qq_official_v2adapter: ">=1,<2"
```

`astrbot_version` 约束宿主；`dependencies` 里的 `>=1,<2` 约束**适配器插件版本**。如果 QQ 只是可选功能，可以不声明这项硬依赖，通过 `attach` 等待服务，或在调用时处理服务不可用。

消费插件的 `main.py`（把 `PLATFORM` 和 `GROUP` 换成实际的平台实例 ID 和群 OpenID）：

```python
import secrets
from typing import Protocol

from astrbot.api.event import filter
from astrbot.api.star import ServiceRequirement, Star, requires_services, service_contract

PROVIDER = "astrhub/astrbot_plugin_qq_official_v2adapter"
CONSUMER = "example/astrbot_plugin_qq_status_demo"
PLATFORM = "my-qq"
GROUP = "测试群的 OpenID"


@service_contract("observer")
class Observer(Protocol):
    """接收此插件的 QQ 绑定、群事件和按钮点击。"""

    async def accept_binding(self, challenge: str, token: str) -> bool:
        """校验本次绑定挑战。"""
        ...

    async def on_event(self, notice: dict) -> None:
        """接收订阅的 QQ 事件。"""
        ...

    async def on_button(self, notice: dict) -> None:
        """处理已经通过权限检查的按钮点击。"""
        ...


@requires_services([
    ServiceRequirement("native", PROVIDER, "qq-native"),
    ServiceRequirement("events", PROVIDER, "qq-events"),
])
class Demo(Star):
    async def initialize(self):
        self._challenge = self._token = self._ref = self._subscription = None
        self.context.service.provide((Observer, self))
        self.context.service.attach(self)

    async def on_services_ready(self):
        self._challenge = secrets.token_urlsafe(32)
        try:
            if not await self.events.bind(CONSUMER, "observer", self._challenge):
                self._token = None
                raise RuntimeError("QQ 服务绑定失败")
        finally:
            self._challenge = None

    @filter.permission_type(filter.PermissionType.ADMIN)
    @filter.command("qqwatch")
    async def watch_group(self, event):
        ref = event.get_extra("qq_v2_ref")
        if not self._token or not ref or ref["platform_id"] != PLATFORM or event.get_group_id() != GROUP:
            return
        current = {"platform_id": PLATFORM, "generation": ref["generation"], "owner_token": self._token}
        if self._ref == current:
            await self.events.unsubscribe(current, self._subscription)
        self._subscription = await self.events.subscribe(current, ["GROUP_AT_MESSAGE_CREATE"])
        self._ref = current
        yield event.plain_result("已开始订阅本群的状态按钮。")

    async def accept_binding(self, challenge, token):
        if self._challenge is None or challenge != self._challenge:
            return False
        self._challenge = None
        self._token = token
        return True

    async def on_event(self, notice):
        ref = notice["ref"]
        if not self._token or ref.get("owner_token") != self._token or "source" not in ref:
            return
        if notice["payload"]["d"].get("group_openid") != GROUP:
            return
        button = await self.events.callback_button(ref, label="查状态")
        card = {"msg_type": 2, "markdown": {"content": "查看本机器人状态"},
                "keyboard": {"content": {"rows": [{"buttons": [button]}]}}}
        await self.native.send(ref, "group", GROUP, {"type": "json", "data": card})

    async def on_button(self, notice):
        ref = notice["ref"]
        if not self._token or ref.get("owner_token") != self._token:
            return
        onebot = await self.context.service.require(PROVIDER, "qq-onebot", timeout=0)
        status = await onebot.call_action(ref, "get_status", {})
        click = notice["interaction"]
        await self.native.send(ref, click["scene"], click["target"], status["state"])

    async def on_services_lost(self):
        self._challenge = self._token = self._ref = self._subscription = None
```

`bind` 的前两个参数是**消费方自己的插件 ID 和服务名**。它只返回布尔值：适配器通过宿主反向调用消费方的 `accept_binding(challenge, token)`，只有消费方校验并一次性消费待处理的随机挑战后才建立绑定。`on_event` 和 `on_button` 都接收 JSON；后者带的是这次点击的回复来源，不是发布卡片时的聊天来源。

若要在服务仍可用时提前停止观察，调用 `await self.events.unsubscribe(self._ref, self._subscription)`。消费方卸载或平台换代时适配器会关闭相应订阅。仅重载平台不会重新发布已注册的插件服务；要继续观察，使用新代次重新订阅。

## 命令目录

`qq-extension.command_catalog(ref, scene, options)` 读取当前宿主命令目录，不执行过滤器和处理器。`ref` 必须带活的 `owner_token`，并且 `platform_id` 和 `generation` 指向当前实例。普通聊天事件的 `qq_v2_ref` 没有 `source`，调用方传入 `c2c`、`group`、`channel` 或 `dm`。引用里已经有 `source` 时，`scene` 必须和来源一致。

`options` 只接受 `unified_msg_origin`。传入时使用该会话的宿主配置，并要求会话平台和消息类型与实例、场景一致；不传则使用宿主默认配置。返回体是目录 JSON，包含 `nodes`（含 `permission`、`parameters`、`binding`、`enabled`、`reasons`）、`scene`、`prefix` 和 `version`。`version` 是这份目录的指纹。`panel_menu` 只用于面板展示和计划，不是可执行 handler，没有 binding，也不授权键盘或命令执行。服务不返回客户端、数据库、HTTP session、内部 token 或异步生成器。
`menu_page(ref, scene, query, options)` 使用同一套引用检查。`query` 只接受普通查询和 `md` 前缀。`options` 只接受 `unified_msg_origin` 和 `plain`；`plain` 只关闭 Markdown。管理员由已验证 source 的 actor 对照该会话 `admins_id` 计算，没有 source 或 actor 时不是管理员。返回 `text` 与 `markdown`，不发送消息，也不签发键盘票据。

`send_menu_keyboard(ref, scene, query, options)` 只接受带 `owner_token` 的 `qq_v2_reply_ref`，`source` 必须是真实聊天 `ReplySource`。`query` 只能是 `kb` 或 `kb` 开头的菜单查询。`options` 只接受 `unified_msg_origin`，不能代替 `source`。服务持有键盘票据，经现有发送账本发出；扩展不接触票据、`OwnedKeyboard` 或客户端。场景不是 group/c2c，或键盘开关关闭时，发送说明性 Markdown，不签发票据。QQ 明确拒绝 Markdown/键盘，或本地 `ticket_capacity`、`keyboard_limit`、`keyboard_disabled`，先撤销未使用票据，再用同一来源发送纯文本。超时、5xx、unknown、partial、权限、内容和来源错误直接抛出，不补发，也不撤销 unknown 或 partial。返回 `sent`、`fallback`、`markdown`、`keyboard` 和 `operation_id`。键盘按钮的后续翻页与确认卡由本体在互动点击管线内直接处理，执行类确认票据仍经 `CommandProjection` 走宿主管线。

15 个 `qq_v2_*` 群工具与 `v2menu`（普通文本、Markdown 与 `kb`）聊天菜单入口已全部迁移至可选扩展插件，本体不再注册 `v2menu` 命令或群工具，继续保留 `qq-native`、`qq-extension`、键盘票据与点击分发、平台账本及托管面板。

`qq-extension.routed_catalogs(ref, scene)` 返回该实例在当前场景下的主目录 `primary` 与按 `version` 去重后的宿主路由配置变体 `variants`（仅传普通目录 JSON，不暴露底层配置映射）。`qq-extension.observed_targets(ref, scene, targets)` 核对最多 20 个不重复目标 OpenID 是否存在本机器人未过期的实聊观测，分别返回 `observed` 与 `missing` 列表，不暴露原始会话或消息元数据。

`qq-extension.panel_status(ref, scene)` 只读返回三组状态：已应用设置中的 `panel_writes`（草稿未 apply 时仍为 `false`）、本体开关 `remote_menu_sync`，以及该机器人在所选场景的旧托管摘要 `legacy`（`state`、`enabled`、`foreign_owner`、`has_panel`、`has_pending`、`has_manual`、`migratable`、`blockers`）和四场景汇总 `robot_legacy_migratable`、`robot_legacy_blockers`。该调用使用与导出快照相同的读取逻辑，不向 QQ 发送请求，不返回面板 ID、操作 ID、其他实例的平台 ID、token 或原始配置；消息库、面板协调器或扩展账本缺失、已关闭或不可靠时报错，不返回默认值。扩展账本中存在本机器人未完成的 `panel_sync` 操作时，`robot_legacy_migratable` 为 `false`，`robot_legacy_blockers` 包含 `unresolved_legacy_op`，且不返回对应的操作 ID。

## 具名调用与操作结果

`qq-native` 在 `ref` 后保留具名参数，例如 `await native.get_group_member_info(ref, group_openid, member_openid)` 返回 QQ 成员字段。`qq-onebot` 的同名 action 接受 `group_id`、`user_id` 并返回 OneBot 投影。所有服务方法都需要 `await`，包括 `send_status` 和 `profiles_get_roster_status`。服务只交换 JSON；领域异常保留 `code`、`phase`、`operation_id` 以及可用的 `business_code`、`http_status`、`trace_id`、`retry_after` 和 `details`。

`search_message_history(ref, group_openid, query="", limit=20)` 只接受带真实 `source` 的当前群引用；根引用或无来源的进程内绑定会返回 `route_mismatch`。它只查询本实例当前群的本地保留历史，返回 `messages`（`message_id`、`sender_openid`、`sent_at`、截断到 512 字符的 `text`）、`search_mode` 和该群的 `search_pending`；历史未挂载时报 `history_not_ready`，参数越界时报 `invalid_query` 或 `invalid_limit`。

原生服务的 `iter_*` 每次返回一页 JSON，不返回异步迭代器。例如 `iter_group_members(ref, group_openid, cursor=...)` 返回 `members` 和 `next_cursor`；下一次传回该游标，空串表示结束。`request(ref, spec)` 只接受当前实例的 QQ GET/HEAD 路径；写操作使用具名方法。群与频道管理写操作直接由 QQ 权限校验；面板与官方菜单写操作（`put_menu`、`create_panel`、`update_panel`、`delete_panel`、`set_panel_target`）受 `panel_writes` 和 QQ 权限控制。

发送结果不确定时，用原 `operation_id` 调用 `await native.send_status(ref, operation_id)`；管理、菜单与面板写入使用 `await native.extension_status(ref, operation_id)`，其中 `create_panel` 会保留 `result.panel_id`，`update_panel` 与 `put_menu` 会保留 `result.version`。`unknown`、`result_unknown` 或 `partial` 都不能换 ID 自动重发。`qq-onebot` 的 `get_msg` / `get_forward_msg` 查本实例的本地历史，不查询这些写入账本。

## 分片上传与文本流

通过 `qq-transfers` 开始任务，把返回的 `task_id` 和 `operation_id` 分开保存。每一步都用**同一份绑定引用**，包括开始时的事件来源（如果有）。

- **上传**：`begin_upload(ref, scene, target, file, ...)` 适用于群/C2C 本地文件或 `base64://` 输入。按返回的 `part_indices` 逐片调用 `put_part(ref, task_id, index)`，再 `finish_part(ref, task_id, index)`；不要假设首片编号为 0。所有片确认后调用 `complete_upload(ref, task_id)`，从回执取 `file_info` 和 `ttl`。需要随文件发消息时显式指定 `srv_send_msg=True`。放弃未完成的任务用 `close_upload`。
- **流式发送**：`begin_stream` 返回任务 ID 和实际模式，`append_stream` 的 `queued` 只表示片段入队。`stream_queue_full` 表示该片段没有入队。调用 `finish_stream` 关闭输入并等待最终发送回执；调用 `close_stream` 则中止任务，不撤销已经发出的片段。

任务 ID 只在当前进程、消费方绑定和平台代次内有效。空闲 120 秒、消费方卸载、平台撤销或服务停止都会清理相应任务；成功完成后也不能再次使用该 ID。关闭或换代不会撤销已到达 QQ 的写入。

## 依赖与边界

- **SDK 功能以官方文档为准**：`qq-v2-sdk` 自身的客户端用法、HTTP 接口目录、具名方法参数、事件模型和重试语义见 [`qq-v2-sdk` 官方文档](https://qq-v2-sdk.astrhub.org/)，本仓库文档不重复展开，只记录本适配器自身维护的服务契约、宿主账本与平台边界。本体内部复用 `qq-v2-sdk>=1.1.0,<2`（声明在 `requirements.txt` 中，插件 ZIP 不捆绑 SDK 源码）；第三方插件不需要也不应安装或导入 `qq_v2_sdk`，也不要导入本体 `v2.*` 内部模块，只通过 `ctx.service` 调用上述五项服务。
- **进程内平台视图与跨插件服务签名不同**：宿主事件内的 `event.send(...)`、`event.bot.qq` 和 `event.bot.api` 是平台接口；`client.qq`（`event.bot.qq`）对应本体的 `NativeView`（`v2/client.py`），跨插件 `qq-native` 以 `v2/services/native_contract.py` 和 [`contract/qq-native/__init__.pyi`](../../contract/qq-native/__init__.pyi) 声明为准。两者的主要差异是 `client.qq.iter_*` 返回有界异步迭代器而 `native.iter_*(ref, ...)` 每次只返回单页 JSON 和游标，且两者都不接受 `extra_body`、`extra_query`。
- **类型与权限不跨边界放宽**：`NativeView` 使用的 `MediaInput`、`FilePart` 等对象来自 `qq_v2_sdk`，只在进程内传递；`ctx.service` 只交换 JSON 可序列化数据，跨插件传来源用 `qq_v2_ref` 而不是 `event.bot`。两个入口都会执行宿主的实例代次、操作账本和管理权限检查；`qq-native` 额外校验 `ref` 对应的消费方绑定与 `owner_token`，`qq-onebot` 的 `call_action` 只接受白名单 action。

旧代码与服务入口的对应关系见[迁移指南](sdk-migration.md)，事件通知字段见[事件模型](events.md)，服务覆盖与 OneBot 兼容边界见[覆盖范围说明](../SDK_COVERAGE.md)。
