# QQ V2 按钮与卡片

本文说明如何从 AstrBot 插件发送 QQ 原生 Json 卡片和受控按钮。按钮回调默认关闭，先在 Pages 本地设置中启用 `keyboard_enabled`。

宿主消息链里的便携 `ActionRow`/`Button` 不受 `keyboard_enabled` 影响：群和 C2C 的 Markdown 消息会把它们转换成 QQ 内联键盘，回调数据由宿主注册表编码成不透明令牌。
用户点击后 QQ 回调先 ACK 再进入宿主管线：`astrbot:` 令牌解出 action_id 与 data，交给 `register_button_action` 注册的处理器；外部模板按钮的裸数据按官方模型取 button_id 或 button_data 作为 action_id。
本插件的帮助菜单与确认卡就用这套构造：票据按钮是便携 `CallbackAction`（data 为 `qv2.` 票据），预填按钮保留原生 type 2 与 actor 绑定，两类按钮排在同一行。点击回到宿主管线后由插件注册的 `button_action` 处理器接管，票据在处理器内完成 actor、单次消费与合约复验；便携行 permission 是 type 2，失效票据只回一句提示。

## 发送一张卡片

```python
from astrbot.api.event import MessageChain
from astrbot.core.message.components import Json

card = {
    "msg_type": 2,
    "markdown": {"content": "## 功能菜单\n请选择操作"},
    "keyboard": {"content": {"rows": [{"buttons": [{
        "id": "help",
        "render_data": {"label": "查看帮助", "style": 1},
        "action": {"type": 2, "permission": {"type": 2},
                   "data": "/帮助", "enter": False}
    }]}]}}
}
yield event.chain_result([Json(card)])
```

一次发送只允许一条完整 Json 组件。`keyboard` 使用模板 ID 或自定义 rows 二选一；不接受伪造 `msg_id`、`event_id`、`file_info` 或未知字段。群聊不能自动替用户执行指令；C2C 可以按 QQ 规则使用 `enter=true`。

## 绑定插件回调

```python
from data.plugins.astrbot_plugin_qq_official_v2adapter.api import button_callback

class MyStar(Star):
    @button_callback("confirm")
    async def confirm(self, event):
        data = event.get_extra("qq_button_data")
        yield event.plain_result(f"已确认 {data['item_id']}")

@filter.command("菜单")
async def menu(self, event):
    button = event.qq.callback_button(
        self.confirm, label="确认", data={"item_id": "42"}
    )
```

票据绑定当前 route、generation、设置 revision 和 handler fingerprint，默认只允许原点击者使用；`audience="all"` 才允许所有人点击。票据单次使用、TTL 默认 120 秒，单机器人最多保留 4096 条未过期票据。互动先 ACK，再进入最多 8 并发的业务队列；队列满时不会自动重放。

媒体卡片可使用 AstrBot 的 `Image`、`Record`、`Video`、`File` 或 `media_card` 辅助。流式消息不能包含按钮；需要在流结束后另发卡片。发送 `unknown` 时先查询 operation ID，不要重新发布旧票据。
