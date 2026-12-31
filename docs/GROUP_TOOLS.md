# QQ V2 群工具与平台边界

15 个 `qq_v2_` 前缀的宿主群工具已迁移至可选扩展插件 `astrbot_plugin_qq_official_v2extensions`。扩展插件自行负责会话开关、群角色授权、入群审批凭证和操作结果记录，并通过本体公开的 `qq-native` 服务调用 QQ 原子读写接口。

本适配器不再注册任何 `qq_v2_*` LLM 工具入口，继续保留面向第三方插件的 `qq-native` 原生群管理读写方法、消息历史查询、`ProfileStore` 本地资料查询、平台 `extension_ops` 操作账本与既有持久化记录。

| 扩展工具 | 对应本体 `qq-native` 能力 |
| --- | --- |
| `get_group` | `group_info` 读取群名称与人数 |
| `get_member` | `group_member` 读取显式成员 OpenID |
| `list_members` | `get_group_member_list` 分页读取与官方 `next_cursor` |
| `find_known_members` | 扩展自建本地已知成员查询（本体 `ProfileStore.find_known_members` 仍保留） |
| `list_mutes` | `group_mutes` 读取当前群禁言 |
| `mute_members` | `set_group_restrict_chat_setting`（1–20 个成员，`duration_seconds` 0 表示解除） |
| `kick_members` | `group_kick` / `batch_remove_group_members`（1–20 个成员；需要拉黑请单独变更黑名单） |
| `list_blacklist` | `get_group_member_blacklist` 官方游标单页 |
| `change_blacklist` | `set_group_member_blacklist`（`add`/`del`，1–20 个显式成员） |
| `list_join_requests` | `get_group_join_requests` 读取待处理申请（扩展自行签发与管理审批 `flag`） |
| `approve_join_request` | `approve_group_join_request` 提交审批或拒绝请求 |
| `list_join_strategies` | `get_join_approval_strategies` 读取机器人级入群策略 |
| `search_messages` | `search_message_history` 查询当前签名群保留历史中的真实消息 ID |
| `delete_message` | `recall_group_message` 按真实 QQ `message_id` 撤回群消息 |
| `get_operation_status` | 扩展自建操作结果查询；平台写回执可通过 `extension_status` 查询 |

成员、禁言、黑名单和申请数据的权限与当前性以 QQ 响应为准。分页必须继续使用官方 cursor；unknown/partial 只能查询原操作状态。QQ 群管理员权限与 AstrBot 管理员权限是两套独立权限。机器人自身群角色不作为写操作的前置校验，管理写直接交给 QQ 判定；QQ 返回 11282/11253 时清掉该群 `bot_state` 缓存并重新读取一次，写请求本身不重放。`bot_state` 读取仍按群缓存 300 秒，11253 权限缺失缓存 60 秒。
