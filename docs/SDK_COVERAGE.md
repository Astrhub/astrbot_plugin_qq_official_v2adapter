# QQ V2 SDK 覆盖范围

本页列出适配器实现的 QQ 接口。原生服务按实例代次调用已有平台方法；发送和管理写入复用原有操作账本。账号是否有权执行某项操作，以 QQ 当次响应为准。

## 当前规模

- 目录登记 104 个官方 HTTP target，其中 102 个已实现/可用、2 个明确 excluded；
- `qq-native` 覆盖全部 64 个旧 SDK 具名方法，并提供管理别名、资料与状态查询；签名见 [`qq-native` 类型声明](../contract/qq-native/__init__.pyi)；
- 60 个业务事件，加上 READY/RESUMED 等连接通知（事件目录共 62 个名称）；
- 进程内 `NativeView`（`v2/client.py`）组合 `qq_v2_sdk` 公开 API mixin 与宿主策略桥 `v2/native_policy.py`（账本、权限与面板协调），`NativeUploadHandle` 位于 `v2/media/upload_handle.py`；跨插件 `qq-native` 服务位于 `v2/services/native.py`。

## 方法分组

| 分组 | 代表入口 |
| --- | --- |
| 读取 | `get_gateway`、`me`、`get_user_info`、`me_guilds`、`get_group_info`、`get_group_member_info`、`get_group_member_list`、`get_guild`、`get_channels`、`get_message`、`get_panels` |
| 消息 | `post_group_message`、`post_c2c_message`、`post_message`、`post_dms`、`recall_*`、`patch_guild_message`、`on_interaction_result` |
| 媒体 | `qq-native` 提供 `post_group_file`、`post_c2c_file`、`post_*_upload_prepare`、`post_*_upload_part_finish`，`file_data` 接受解码后不超过 5 MiB 的标准 base64 文本；托管分片任务使用 `qq-transfers.begin_upload` |
| 群管理 | `set_group_restrict_chat_setting`、`batch_remove_group_members`、`set_group_member_blacklist`、`approve_group_join_request`、入群策略 |
| 频道管理 | 频道/成员/角色/权限、公告、reaction、日程、语音和帖子相关方法 |
| 素材 | `post_media_image_prepare`、`post_media_image_complete`、`delete_media_image`、`get_media_images` |
| 菜单面板 | `get_menu`、`put_menu`、`get_panel`、`create_panel`、`update_panel`、`delete_panel`、`set_panel_target` |

`qq-native` 的 `iter_*` 方法每次只返回对应的单页 JSON，调用方按游标继续。事件绑定的平台视图 `client.qq.iter_*` 仍是有界异步迭代器。事件订阅和按钮由 `qq-events` 提供；流式任务与分片任务由 `qq-transfers` 提供。服务接入方式见 [SDK 指南](development/sdk.md)。

群/C2C `post_*_message` 与 Json 卡片发送支持官方 `msg_type=8` 图文卡片（`card.type=tuwen`，`title`/`description`/`url`/`pic_url` 按当前官方长度和 HTTPS 约束校验，可与 keyboard、message_reference 并用）。群聊 `<qqbot-at-everyone />` 仍需群管理员且每群每天 1 次。这些是现有发送接口的字段，不是新增 HTTP target。

## OneBot 兼容调用的覆盖边界

`qq-onebot.call_action(ref, action, params)` 只映射所支持的 OneBot action 和 `_qq_` 扩展；原生具名方法通过 `qq-native` 调用。按方法名转发到原生视图是旧平台客户端的兼容行为，不是 `qq-onebot` 的服务契约。`get_msg` / `get_forward_msg` 在历史库已挂载时条件支持，查询实例 `settings_key` 下的本地消息历史（默认 unlimited，与 delivery/operation 账本隔离）；无记录时明确失败。完整好友列表、合并转发发送、跨实例路由、数字 ID 语义和业务重放仍明确 `unsupported`。频道原生 `get_message` 不是 OneBot `get_msg`。

需要逐条核对路径、参数或事件形状时，直接查看 `qq_v2_sdk` 的 `HTTP_TARGETS`（`qq_v2_sdk.http_catalog` 与 `qq_v2_sdk` 顶层导出）、`qq_v2_sdk.event_types` 中的事件形状、[`qq-native` 类型声明](../contract/qq-native/__init__.pyi) 和对应测试；不要从方法名猜测 QQ API 行为。
