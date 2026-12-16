<!-- 来源: https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_bot_proactive_msg_change.html · 抓取 2026-12-17 -->

# 机器人主动消息开关变更

群主或管理员开启或关闭机器人主动消息能力时触发。

## 事件

| 字段 | 值 |
| --- | --- |
| 事件名 | GROUP_BOT_PROACTIVE_MSG_CHANGE |
| Intent | GROUP_AND_C2C_EVENT (1<<25) |

### 事件体

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| timestamp | integer | 事件时间戳（秒） |
| group_openid | string | 群 openid |
| bot_openid | string | 机器人 openid |
| op_member_openid | string | 操作者 openid |
| allow_proactive_msg | boolean | 变更后是否允许主动消息 |
| previous_allow_proactive_msg | boolean | 变更前是否允许主动消息 |

### 事件示例

**机器人主动消息开关变更**

```text
{
  "timestamp": 1796119332,
  "group_openid": "C9E1A2F3B4D5E6F7A8B9C0D1E2F3A4B5",
  "bot_openid": "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4",
  "op_member_openid": "E7F8A9B0C1D2E3F4A5B6C7D8E9F0A1B2",
  "allow_proactive_msg": false,
  "previous_allow_proactive_msg": true
}
```
