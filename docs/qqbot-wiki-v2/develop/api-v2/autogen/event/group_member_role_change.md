<!-- 来源: https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_member_role_change.html · 抓取 2026-12-17 -->

# 群成员角色变更

机器人在群内的角色发生变化（被设为管理员或取消管理员）时触发；被设为管理员时携带当前管理员权限快照。

## 事件

| 字段 | 值 |
| --- | --- |
| 事件名 | GROUP_MEMBER_ROLE_CHANGE |
| Intent | GROUP_AND_C2C_EVENT (1<<25) |

### 事件体

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| timestamp | integer | 事件时间戳（Unix 秒） |
| group_openid | string | 群 OpenID |
| member_openid | string | 被变更成员的 openid |
| op_member_openid | string | 操作者 openid |
| member_role | string | 变更后角色：member / admin / owner |
| previous_member_role | string | 变更前角色 |
| admin_permissions | [][BotPermissionItem](#botpermissionitem) | 当前管理员权限快照（查询失败时为空） |

#### BotPermissionItem

| 名称 | 类型 | 描述 |
| --- | --- | --- |
| permission | string | 权限项：remove_member / recall_others_message / at_all_members |
| group_authorized | boolean | 群主是否授权机器人使用该项 |

### 事件示例

**群成员角色变更**

```text
{
  "timestamp": 1796119332,
  "group_openid": "C9E1A2F3B4D5E6F7A8B9C0D1E2F3A4B5",
  "member_openid": "A1B2C3D4E5F6A1B2C3D4E5F6A1B2C3D4",
  "op_member_openid": "E7F8A9B0C1D2E3F4A5B6C7D8E9F0A1B2",
  "member_role": "admin",
  "previous_member_role": "member",
  "admin_permissions": [
    {
      "permission": "remove_member",
      "group_authorized": true
    },
    {
      "permission": "recall_others_message",
      "group_authorized": true
    },
    {
      "permission": "at_all_members",
      "group_authorized": false
    }
  ]
}
```
