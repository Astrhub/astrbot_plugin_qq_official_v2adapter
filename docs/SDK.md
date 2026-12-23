# QQ V2 SDK 快速参考

第三方插件在 AstrBot `>=4.30.4` 中通过 `ctx.service` 获取 `qq-native`、`qq-onebot`、`qq-events`、`qq-transfers` 或 `qq-extension`。提供方 ID 是 `astrhub/astrbot_plugin_qq_official_v2adapter`。依赖声明、实例选择和可直接使用的消费插件示例见 [SDK 接入指南](development/sdk.md)。

普通宿主回复继续用 `event.send(...)`；已有平台代码也可以在事件内使用 `event.bot.qq` 和 `event.bot.api.call_action(...)`。跨插件调用使用 `event.get_extra("qq_v2_ref")` 保留事件来源，不传递 `event.bot`。见[迁移对照](development/sdk-migration.md)和 [OneBot 子集](ONEBOT.md)。

## 依赖与边界

- **本体依赖与第三方插件接入分开**：本体内部复用 `qq-v2-sdk>=1.0.1,<2`（声明在 `requirements.txt` 中，插件 ZIP 不捆绑 SDK 源码），旧的 `v2/errors.py`、`v2/protocol.py`、`v2/sdk/api/` 以及事件、HTTP 目录等转发模块已移除。第三方插件不需要安装或导入 `qq_v2_sdk`，也不应导入本体 `v2.*` 内部模块；请通过 `ctx.service` 获取 `qq-native` 等五项服务，依赖声明与完整示例见 [SDK 接入指南](development/sdk.md)。
- **同名类型不等于跨插件类型**：本体内部的 `MediaInput`、`FilePart` 等类直接来自 `qq_v2_sdk`，只在进程内使用；`ctx.service` 只接受和返回 JSON 可序列化数据，不会把这些 Python 对象传给第三方插件。
- **方法签名按入口区分**：进程内 `event.bot.qq` / `client.qq` 是 `NativeView`（`v2/client.py`），跨插件 `qq-native` 的入口以 `v2/services/native_contract.py` 的 `QQNative` 声明及 [`contract/qq-native/__init__.pyi`](../contract/qq-native/__init__.pyi) 为准，两者签名不完全相同：`client.qq.iter_*` 返回异步迭代器，而 `native.iter_*(ref, ...)` 每次只返回对应的单页 JSON 与游标。`NativeView` 公开方法不包含 `extra_body`、`extra_query`，`qq-native` 也只接受各方法声明的参数。
- **权限边界不随复用 SDK 放宽**：无论经 `client.qq` 还是 `qq-native`，调用都会执行宿主侧实例代次检查、操作账本和管理权限检查；`qq-native` 另外按 `ref` 解析当前实例、校验消费方绑定与 `owner_token`，并把出入参限制为普通 JSON。`qq-onebot` 的 `call_action` 也只接受白名单 action。
