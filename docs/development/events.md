# 事件模型与订阅

## 宿主聊天事件

聊天消费者只把以下六类事件送入 AstrBot 标准消息管线：

| QQ 事件 | 场景 | 身份字段 |
| --- | --- | --- |
| `GROUP_AT_MESSAGE_CREATE` | `group` | `member_openid` |
| `GROUP_MESSAGE_CREATE` | `group` | `member_openid` |
| `C2C_MESSAGE_CREATE` | `c2c` | `user_openid` |
| `AT_MESSAGE_CREATE` | `channel` | channel user ID |
| `MESSAGE_CREATE` | `channel` | channel user ID |
| `DIRECT_MESSAGE_CREATE` | `dm` | channel user ID |

`V2MessageEvent` 绑定当前代次、会话和客户端。宿主回复继续用 `event.send(...)`；需要调用插件服务时，从 `event.get_extra("qq_v2_ref")` 取得同一实例的 JSON 引用。有核实过的事件来源时引用中才有 `source`。普通聊天的真实 `ReplySource` 另放在 `qq_v2_reply_ref`，不改 `qq_v2_ref`；它只含平台、代次和签名来源，交给 `send_menu_keyboard` 时附上消费方自己的 `owner_token`。服务持有键盘票据，扩展不接触票据或客户端。没有 `ReplySource`，或来源是互动 `EventReplySource` 时，不生成该字段。引用消息只能根据官方提供的合法索引或引用元素还原，不能凭 ID 猜正文或作者。

引用机器人已确认发送的消息（含 `ext_info.ref_idx`）时，`Reply.sender_id` 会对齐 `self_id` 并触发与 @ 等同的唤醒；判定只来自本机器人自身的发送记录。插件经 StarTools 重建的同会话消息在 `adapter.create_event` 时按当前代次恢复来源与原始载荷，无法恢复时保持主动发送。

入站附件只保留结构化元数据和 URL，按需消费：图片映射 `Image`，voice 与 `audio/wav`、`audio/x-wav`、`audio/mpeg` 映射 `Record`，`video/mp4` 映射 `Video`，未知类型映射 `File` 或 `Unknown`。

## 平台内部的 NativeEvent

同一核心事件（包括聊天事件）也会通过平台视图 `client.qq.events` 暴露；其中六类聊天事件还会进入 AstrBot 宿主消息管线。`NativeEvent.payload`/`d` 是递归冻结视图；`raw()` 返回隔离的可写副本。`typed` 只有在事件形状校验通过时才返回 TypedDict 视图；缺字段、类型错误或未知事件仍保留 raw，但 `typed` 为 `None`。群聊事件的 `mentions` 使用 `GroupMentionsUser`，包含官方 `is_you` 与 `scope` 字段；频道与单聊仍是 `User`。

事件目录复用 `qq_v2_sdk` 的 `EVENT_NAMES` 和 `EVENT_FAMILIES`，当前登记 60 个业务事件以及 READY/RESUMED 等连接通知。SDK 订阅不会新增 QQ Intents，也不会为 Webhook 自动打开管理端监听。

## 第三方服务订阅

先[注册消费方并完成绑定](sdk.md#最小接入示例)，再调用 `subscription_id = await events.subscribe(owned_ref, ["GROUP_MEMBER_ADD", "GROUP_MEMBER_REMOVE"])`。运行时使用 `on_event(notice)` 反向交付 JSON，不传递 `NativeEvent`、客户端或回调函数。

- `payload` 是 QQ 信封；`context` 包含 `receipt` 和 `recovered`。`subscription_id` 区分订阅，`schema_valid`、`schema_missing` 和 `schema_invalid` 描述事件形状。
- `ref` 属于本次订阅的接收方。只有可验证的实时聊天事件才附带聊天回复来源；恢复事件和普通管理通知不因此获得被动回复权限。按原样使用这个私有引用，不记录整个通知。
- 签发的按钮被点击后，接收方另从 `on_button(notice)` 取得 `ref`、`interaction` 和 `data`。该引用属于这次通过检查的点击。按钮无需通过 `subscribe` 接收，详见[按钮说明](../BUTTONS.md)。

每个订阅默认最多排队 64 项，单次回调默认超时 5 秒；每个实例最多 32 个订阅，共享 16 MiB 待消费预算。队列或字节预算溢出时该订阅会关闭，并计入 `gaps`；普通回调异常或超时会计入 `failures`，不阻塞 QQ ACK 或宿主聊天投递。

`include_recovered=True` 只允许观察启动时仍未被核心处置的收件。它不提供进程崩溃后的 exactly-once、全局顺序或历史事件回放。

## 进度与所有权

`await events.progress(ref, notice["context"]["receipt"])` 查询本实例收件的核心处理和宿主投递阶段，`await events.diagnostics(ref)` 查询队列、缺口和失败计数。receipt 不代表 QQ 业务写入成功。

`await events.unsubscribe(owned_ref, subscription_id)` 只取消本绑定和实例的订阅。消费方卸载或平台换代会关闭相应订阅；要继续观察，请使用当前绑定和代次重新订阅。
