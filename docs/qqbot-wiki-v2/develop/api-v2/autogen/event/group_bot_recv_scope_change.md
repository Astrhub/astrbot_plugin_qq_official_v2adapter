<!-- 来源: https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_bot_recv_scope_change.html · 抓取 2026-12-17 -->

# 机器人接收消息范围变更

机器人的消息接收范围发生变化时触发。

## 事件

| 字段 | 值 |
| --- | --- |
| 事件名 | GROUP_BOT_RECV_SCOPE_CHANGE |
| Intent | GROUP_AND_C2C_EVENT (1<<25) |

### 事件体

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| timestamp | integer | 事件时间戳（Unix 秒） |
| group_openid | string | 群 OpenID |
| bot_openid | string | 机器人 OpenID |
| op_member_openid | string | 操作者 OpenID |
| recv_msg_setting | string | 变更后：all / only_mention / mention_and_context |
| previous_recv_msg_setting | string | 变更前 |

### 事件示例

**机器人接收消息范围变更**

```text
{
  "timestamp": 1796119332,
  "group_openid": "C9E1A2F3B4D5E6F7A8B9C0D1E2F3A4B5",
  "bot_openid": "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4",
  "op_member_openid": "E7F8A9B0C1D2E3F4A5B6C7D8E9F0A1B2",
  "recv_msg_setting": "all",
  "previous_recv_msg_setting": "only_mention"
}
```
