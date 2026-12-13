# QQ V2 SDK 快速参考

第三方插件在 AstrBot `>=4.30.4` 中通过 `ctx.service` 获取 `qq-native`、`qq-onebot`、`qq-events`、`qq-transfers`、`qq-extension` 或 `qq-group-tools`。提供方 ID 是 `astrhub/astrbot_plugin_qq_official_v2adapter`。依赖声明、实例选择和可直接使用的消费插件示例见 [SDK 接入指南](development/sdk.md)。

普通宿主回复继续用 `event.send(...)`；已有平台代码也可以在事件内使用 `event.bot.qq` 和 `event.bot.api.call_action(...)`。跨插件调用使用 `event.get_extra("qq_v2_ref")` 保留事件来源，不传递 `event.bot`。见[迁移对照](development/sdk-migration.md)和 [OneBot 子集](ONEBOT.md)。
