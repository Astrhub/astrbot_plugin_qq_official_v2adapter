# 开发者文档

这组文档描述当前源码实现的边界、生命周期和扩展契约。它们面向：

- 为 AstrBot 编写 QQ 插件的开发者；
- 维护本适配器、修复传输/投递问题的贡献者；
- 需要使用原生 V2 SDK、事件订阅或进程内兼容调用的集成开发者。

## 官方协议与 SDK 资料

- [`qq-v2-sdk` 官方文档](https://qq-v2-sdk.astrhub.org/)：SDK 自身的客户端用法、HTTP 接口目录、方法与事件功能说明。本仓库文档只记录适配器自身负责和维护的服务契约、宿主账本与平台边界，不重复维护 SDK 功能清单。
- [QQ 官方 API V2 文档镜像](qqbot-wiki-v2/README.md)：198 页本地目录（2026-11-04 全量 192 页加 11-16 用户信息页；2026-12-02 增量更新变更记录和群消息撤回页；2026-12-17 增量新增 5 页、更新 4 页），查官方端点、字段、事件和变更记录；每页保留来源 URL 与抓取日期。

## 推荐阅读顺序

1. [架构与数据流](development/architecture.md)：理解传输、持久收件、宿主投递和发送账本的关系。
2. [连接、代次与配置](development/lifecycle-and-configuration.md)：理解实例身份、重载、WebSocket/Webhook 和 Pages 设置。
3. [插件服务接入指南](development/sdk.md)与[事件模型](development/events.md)：通过宿主服务注册表获取 QQ 接口，选择实例、保留事件来源并绑定消费方。
4. [发送、媒体与幂等](development/delivery-and-media.md)：处理回复来源、流式、上传、unknown 和操作状态。
5. [扩展、按钮与托管面板](development/extensions.md)：接入按钮回调、托管面板与扩展插件群工具边界。
6. [持久化与恢复](development/persistence-and-recovery.md)：理解账本、迁移和 unknown 的恢复边界。
7. [Vue 控制页面与 SDK 集成](development/vue-control-page.md)：维护 Plugin Pages 前端、ControlAPI 和统一操作调度的边界。
8. [从平台 SDK 迁到插件服务](development/sdk-migration.md)：区分原生字段与 OneBot 投影，迁移订阅、按钮和传输任务。
9. [OneBot v11 说明](ONEBOT.md)：查看进程内兼容调用和 unsupported 边界。
10. [测试与 CI](development/testing.md)：在与 CI 相同的隔离环境中运行回归测试。

## 文档与源码的对应关系

| 主题 | 主要源码 |
| --- | --- |
| 插件注册与实例 | `main.py`, `v2/adapter.py`, `v2/models.py` |
| 认证与连接 | `v2/connection_config.py`, `v2/connections.py`, `v2/transport/` |
| 入站收件与宿主投递 | `v2/transport/inbox.py`, `v2/messaging/delivery.py`, `v2/messaging/convert.py` |
| 发送与来源 | `v2/messaging/outbound.py`, `v2/messaging/reply.py`, `v2/messaging/store.py` |
| 插件间服务与类型声明 | `v2/services/`、`contract/<服务名>/__init__.pyi` |
| 平台原生接口与事件 | `v2/client.py`, `v2/native_policy.py`, `v2/sdk/ingress.py`, `v2/event.py` |
| 媒体与扩展 | `v2/media/`, `v2/extensions/`, `v2/panels.py` |
| 管理页面 | `pages/control/`、`dash/`、`v2/web_api.py`、`v2/connections.py`、`v2/settings.py`、`v2/messaging/history.py` |
| OneBot v11 兼容调用 | `v2/client.py`、`v2/onebot_profiles.py`、本地 `get_msg`/`get_forward_msg` |
| 测试入口 | `tests/`, `scripts/test-isolated.sh`, `.github/workflows/tests.yml`, `.github/workflows/pyright.yml` |

## 稳定性边界

第三方插件通过 AstrBot `>=4.30.4` 的 `ctx.service` 使用 `qq-native`、`qq-onebot`、`qq-events`、`qq-transfers` 和 `qq-extension`。`qq-extension` 返回命令目录和 v2menu 文本或 Markdown，可用已签名的 `qq_v2_reply_ref` 代发 `kb` 键盘，并只读查询面板写入开关与旧托管阻断。票据和客户端留在本体。`event.send(...)` 和事件绑定的 `event.bot.qq` / `event.bot.api` 仍是平台接口；服务间传递 JSON，不传递客户端、回调函数或上传对象。`v2/` 内部类、SQLite 表和 HTTP 路由实现细节不是插件间契约。

Plugin Pages 的稳定边界是页面与 `ControlAPI` 的请求语义。Vue 前端不能直接访问 QQ OpenAPI、`HTTPTransport` 或 SDK 内部对象；它应在页面桥接对象上调用已登记的控制路由。控制路由在服务端完成管理员认证、CSRF、实例指纹、草稿版本和平台代次检查，再把操作交给当前 SDK、`PanelService` 状态机和对应的操作状态记录。变更这些路由或返回字段时，应同时更新 `dash/`、`pages/control/`、文档和页面测试。
