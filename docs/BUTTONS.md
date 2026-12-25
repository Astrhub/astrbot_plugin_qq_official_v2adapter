# QQ V2 按钮与卡片

普通按钮和插件私有回调有两条入口。宿主便携按钮交给 AstrBot 的 `button_action` 处理器；需要把一次点击交回指定插件、复验会话和权限时，使用 `qq-events` 签发单次票据，并在 Pages 本地设置中启用 `keyboard_enabled`。

宿主消息链里的便携 `ActionRow`/`Button` 不受 `keyboard_enabled` 影响：群和 C2C 的 Markdown 消息会把它们转换成 QQ 内联键盘，回调数据由宿主注册表编码成不透明令牌。
用户点击后 QQ 回调先 ACK 再进入宿主管线：`astrbot:` 令牌解出 action_id 与 data，交给 `register_button_action` 注册的处理器；外部模板按钮的裸数据按官方模型取 button_id 或 button_data 作为 action_id。
本插件的帮助菜单与确认卡就用这套构造：票据按钮是便携 `CallbackAction`（data 为 `qv2.` 票据），预填按钮保留原生 type 2 与 actor 绑定，两类按钮排在同一行。点击回到宿主管线后由插件注册的 `button_action` 处理器接管，票据在处理器内完成 actor、单次消费与合约复验；便携行 permission 是 type 2，失效票据只回一句提示。

## 在宿主事件中发送卡片

```python
from astrbot.core.message.components import Json

card = {
    "msg_type": 2,
    "markdown": {"content": "## 功能菜单\n请选择操作"},
    "keyboard": {"content": {"rows": [{"buttons": [{
        "id": "help",
        "render_data": {"label": "查看帮助", "visited_label": "查看帮助", "style": 1},
        "action": {"type": 2, "permission": {"type": 2},
                   "data": "/帮助", "enter": False}
    }]}]}}
}
yield event.chain_result([Json(card)])
```

一次发送只允许一条完整 Json 组件。`keyboard` 使用模板 ID 或自定义 rows 二选一；不接受伪造 `msg_id`、`event_id`、`file_info` 或未知字段。群聊不能自动替用户执行指令；C2C 可以按 QQ 规则使用 `enter=true`。

## 把点击交给消费插件

先按 [SDK 接入示例](development/sdk.md#最小接入示例)注册消费方服务并完成绑定。在有真实来源的群聊或 C2C 事件上调用 `await events.callback_button(owned_ref, label="确认", data={"item_id": "42"})`，把返回的按钮 JSON 放进卡片的 `keyboard.content.rows[].buttons`，通过 `native.send` 发送整张 Json 卡片。不要把 `owned_ref` 或 `owner_token` 放进按钮数据。

点击通过检查后，消费方的 `on_button(notice)` 收到 `ref`、`interaction` 和签发时的 `data`。用 `notice["ref"]` 可沿这次点击回复。默认 `audience="actor"` 只允许原事件操作者点击；`audience="all"` 放宽点击者范围，但不会跳过会话、插件和 `permission` 检查。可选 `filter_handler` 是消费插件自己已启用的非命令消息处理器全名：点击时只运行它的过滤器，不调用其处理方法。

票据绑定消费服务、会话、平台代次和设置版本，单次使用，默认有效期 120 秒。插件卸载、服务绑定失效或平台换代后，请重新签发。互动先 ACK 再处理业务，失败不会自动重放。v1.0.0 已移除私有 `@button_callback` 和 `event.qq.callback_button(处理函数, ...)`；升级前签发的私有回调票据不能迁移，需发布新卡片。

多个选项只能选一次时，给同一张卡片上每个相关的私有回调按钮设置相同的顶层 `group_id`，例如 `button["group_id"] = "choice"`。不同卡片可复用组名，未分组的按钮各自独立。新规则仅对更新后发送的卡片生效。

未通过会话、权限或插件过滤器检查的点击不会核销票据。检查通过后，适配器在同一事务中复查票据有效性并核销同组所有票据。即便客户端允许同时点击多个选项，也最多派发一次回调。核销后若处理失败，请重新发卡。

媒体卡片可使用 AstrBot 的 `Image`、`Record`、`Video`、`File` 或 `media_card` 辅助。流式消息不能包含按钮；需要在流结束后另发卡片。发送 `unknown` 时先查询 operation ID，不要重新发布旧票据。
