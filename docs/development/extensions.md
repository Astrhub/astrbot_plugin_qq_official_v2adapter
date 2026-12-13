# 扩展、按钮与托管面板

## 按钮回调

第三方插件通过 `qq-events.callback_button` 签发按钮，通过自己的消费服务 `on_button(notice)` 接收点击。签发需要启用 `keyboard_enabled`，并提供带有效事件来源和消费方绑定的群聊或 C2C 引用。完整的注册、发送和回复示例见 [SDK 接入指南](sdk.md#最小接入示例)。

票据绑定消费服务、会话、平台代次和设置版本，可选 `filter_handler` 还会绑定宿主处理器的过滤条件。适配器在点击时复验这些条件、受众及权限。票据只能消费一次，默认有效期 120 秒，每个机器人最多保留 4096 条未过期票据。私有 `@button_callback` 装饰器已下线，旧版票据失效；宿主便携 `button_action` 仍走原有消息管线。

互动 11/12 先独立 ACK，再运行业务回调；业务最多 8 并发。满载时仍 ACK 并记录 `not_executed`，不自动重放。QQ 管理员身份不等于 AstrBot 管理员身份。

卡片发送只接受一条完整 Json 组件；按钮、媒体和流式片段不能随意混合。发送 unknown 时先查询原操作，不要重新激活票据。
宿主消息链里的便携 `ActionRow`/`Button` 在群和 C2C 的 Markdown 消息中转换为 QQ 内联键盘，回调数据由宿主 `button_interaction` 注册表编码成不透明令牌；裸 `Button`、超限行钮、频道/DM、非 Markdown 和与 Json 卡片同发都直接拒绝。
点击回到入站时，`astrbot:` 令牌先经宿主注册表解码再以 `ButtonInteraction` 事件进入管线；未知或非法令牌按官方语义 ACK 1 并拒绝，过期令牌照常提交，由宿主 `WakingCheckStage` 复验并提示。
自有帮助菜单与确认卡也用便携按钮构造：票据按钮的 data 是 `qv2.` 票据，预填按钮保留原生 type 2 与 actor 绑定，两类按钮同排；点击进管线后由插件注册的 `button_action` 处理器重放 actor、单次消费与合约复验，便携行 permission 固定 type 2，失效票据只回一句提示。

完整用户用法见 [按钮说明](../BUTTONS.md)。

## 托管面板

Pages 会从 AstrBot 当前命令注册表生成预览，检查命令绑定指纹、场景、权限和 QQ 菜单限制。设置编辑是本地 draft；远端同步需要 `remote_menu_sync=true`、管理员确认和 QQ 操作账本成功。托管同步的创建/更新写入与手动原生写共用 `extension_ops` 账本（kind 为 `panel_sync`），pending 记录 `op_id` 并先落盘再发送；恢复时账本优先，`unknown` 保持锁定且不自动重放，只有账本缺行或旧格式 pending 才走远端唯一候选核对。

手动修改/删除托管面板前应暂停同步；unknown、远端漂移或账本不匹配时不自动接管，避免下一轮同步覆盖用户手工修改。

## 群工具

13 个 `qq_v2_*` LLM 群工具已迁移至可选扩展插件 `astrbot_plugin_qq_official_v2extensions`，本体不再注册群工具入口。

本体通过 `qq-native` 向所有消费插件保留具名群管理读写方法、已签名的 `qq_v2_reply_ref`、平台 `extension_ops` 写账本与既有记录，具体见 [QQ V2 群工具与平台边界](../GROUP_TOOLS.md)。
