# 从平台 SDK 迁到插件服务

普通聊天回复可以继续 `await event.send(...)` 或 `yield event.plain_result(...)`。需要让第三方插件调用 QQ 具名接口、观察事件或管理长任务时，通过 `ctx.service` 获取对应服务。提供方、依赖声明、所有者绑定和完整消费插件见 [SDK 接入指南](sdk.md)。

## 保留当前来源

宿主 QQ 事件的 `event.get_extra("qq_v2_ref")` 包含平台 ID 和代次，只有核实过的事件才附带 `source`。把它传给服务，发送就会按当前目标和有效来源选择被动或主动路径。后台任务没有事件时，请从 `await native.list_instances()` 选择配置的实例；不要长期保存事件、`event.bot` 或旧代次的引用。

`event.bot.qq` 和 `event.bot.api` 仍是绑定当前事件的**平台接口**。下面的服务调用中，`native`、`onebot` 分别是 `qq-native`、`qq-onebot` 的句柄，`ref` 是本次调用使用的引用。

| 原平台入口或 OneBot action | 第三方服务调用 |
| --- | --- |
| `event.bot.qq.send(...)` | `await native.send(ref, scene, target, message, operation_id=...)`；消息使用文本或 JSON 消息段 |
| `event.bot.api.call_action(action, **params)` | `await onebot.call_action(ref, action, params)`；只接受已实现的 OneBot 子集和 `_qq_` 扩展，不转发任意原生方法名 |
| `get_group_info` | 原始字段用 `await native.get_group_info(ref, group_openid)`；OneBot 投影用 `await onebot.call_action(ref, "get_group_info", {"group_id": group_openid})` |
| `get_login_info` / `get_stranger_info` | QQ 机器人资料用 `await native.me(ref)`，C2C 用户用 `await native.get_user_info(ref, user_openid)`；需要兼容投影时保留原 action |
| `get_group_member_list` | `await native.get_group_member_list(ref, group_openid, cursor)` 返回单页和 `next_cursor`；需要 OneBot 列表时调用同名 action |
| `event.bot.qq.profiles.get_member(...)` | `await native.profiles_get_member(ref, group_openid, member_openid, mode="prefer_cache")` |
| `set_group_ban`、`delete_msg` | `await native.group_ban(ref, group, user, duration, operation_id=...)`、`await native.delete_message(ref, message_id, operation_id=...)`；仍执行管理写入检查 |
| `set_group_kick` / `set_group_add_request` | 移除成员用 `native.group_kick`，拉黑另用 `native.set_group_member_blacklist`；批准或拒绝已观察到的申请用 `native.approve(ref, flag, approve=...)` |
| `get_msg` / `get_forward_msg` | 继续调用对应的 OneBot action。只查询本实例已观察到的消息或转发节点，不用频道原生 `get_message` 代替 |
| `client.qq.send_status(id)` / `client.qq.extension_status(id)` | `await native.send_status(ref, id)` / `await native.extension_status(ref, id)` |
| `client.capabilities()` | `await native.capabilities(ref)` |

ID 仍是 QQ 返回的字符串 OpenID、频道 ID 或消息 ID。原生方法保留官方字段；选择 OneBot 投影不会扩大权限。两种服务共享平台既有的回复来源、媒体/Markdown 设置和操作账本。

## 需要改写的调用

- **分页**：平台视图的 `async for row in client.qq.iter_group_members(...)` 是异步迭代器。服务上的 `await native.iter_group_members(ref, group, cursor=...)` 只返回一页，调用方按游标继续。
- **事件**：把 `events.subscribe(..., callback=函数, owner=self)` 改为 `await events.subscribe(owned_ref, names)`；适配器通过消费方服务的 `on_event(notice)` 交付 JSON，返回的订阅 ID 用于取消订阅。
- **按钮**：私有 `@button_callback` 装饰器和 `event.qq.callback_button(处理函数, ...)` 已下线。改用 `qq-events.callback_button` 签发按钮，由消费方的 `on_button(notice)` 接收点击；升级前的私有回调票据失效，需要发布新卡片。宿主便携按钮不受这次迁移影响。
- **上传与流**：跨插件不再传上传对象或异步生成器。使用 `qq-transfers` 的 `begin_*`、分片或入队方法、`complete_upload` / `finish_stream` 和 `close_*`；任务归开始时的消费方、实例代次和来源所有。

平台换代后重新发现实例；提供方重载后重新获取服务，消费插件重新绑定。`unknown` / `partial` 时先按原 `operation_id` 查询状态，不自动重放，也不要通过换 ID 绕过账本。
