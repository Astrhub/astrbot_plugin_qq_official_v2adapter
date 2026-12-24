# QQ 官方 V2 适配器 (astrbot_plugin_qq_official_v2adapter)

接入 QQ 官方开放平台的 AstrBot 平台适配器，支持 WebSocket 与 Webhook 接收方式，覆盖群聊、C2C、频道文字子频道和频道私信。
> [!TIP]
> 这是 QQ 官方机器人适配器。路由、OpenID 与 OneBot ID 均按字符串处理；个别官方管理字段仍按 QQ API 类型校验。

## 环境要求

| 依赖 | 版本要求 | 说明 |
| --- | --- | --- |
| AstrBot | `>= 4.30.4` | 插件间服务、会话配置覆盖、官方便携按钮和 Plugin Pages |
| qq-v2-sdk | `>=1.0.1,<2` | 官方协议与 OpenAPI 客户端依赖，由 `requirements.txt` 声明安装，插件包不捆绑其源码 |

**平台支持**：QQ 官方 WebSocket、QQ 官方 Webhook。

## 功能

- WebSocket 接收：主动连接 QQ 官方网关，支持自动分片、手动分片、心跳和断线恢复。
- Webhook 接收：验签后把原始事件写入持久收件箱，再交给 AstrBot 处理。
- 消息场景：群聊、C2C、频道文字子频道和频道私信。
- 消息格式：文本、Markdown、At、Reply、QQ 原生 Json 卡片、键盘、模板卡片，以及宿主便携按钮（`ActionRow` 转 QQ 内联键盘）。
- 媒体发送：群/C2C 支持图片、语音、视频和文件；频道支持图片 URL 或本地 multipart；DM 支持图片 URL。
- 流式与输入状态：C2C 使用 QQ 原生流；其他场景可配置有界聚合或明确拒绝，C2C typing 受 `typing_enabled` 控制。
- 管理能力：群成员、禁言、踢出、黑名单、入群申请、频道管理、撤回、菜单和面板。
- 插件间服务：`qq-native` 提供具名 QQ API 和状态查询，`qq-onebot` 提供 OneBot 子集，`qq-events` 交付事件和按钮点击，`qq-transfers` 管理分片上传和文本流。`qq-extension` 读取当前实例的命令目录、路由配置变体与已观测目标状态，返回 v2menu 的文本或 Markdown 帮助页，可用带 `owner_token` 的 `qq_v2_reply_ref` 代发 `kb` 键盘，并只读查询面板写入开关与旧托管阻断。
- 管理页面：Plugin Pages 的 `control` 页面提供机器人管理、指令菜单、消息查询和数据维护。Vue 源码位于 `dash/`。

## 页面预览

在 AstrBot 插件视图中打开「QQ 官方 V2 控制台」，从顶部选择机器人。界面跟随 AstrBot 的主题和语言。手机使用短标签，菜单编辑时可直接从底部预览和保存。

| 桌面入口 | 手机入口 | 常用操作 |
| --- | --- | --- |
| 概览 | 概览 | 查看连接和消息通道，展开分片详情或更换绑定 |
| 机器人配置 | 配置 | 设置凭据、订阅事件，调整 Markdown、流式输出和 WebSocket 分片 |
| 指令菜单 | 菜单 | 选择场景，编辑指令、样式和按钮，恢复版本，检查并发布 QQ 面板 |
| 消息记录 | 消息 | 搜索历史，点击一条消息查看详情，按筛选条件导出 |
| 数据与维护 | 维护 | 管理当前机器人的消息存储，设置全局数据库，清理历史或恢复保留事件 |
| 开发者工具 | 开发 | 在「SDK 方法」按分类检索并复制调用路径，在「Action 映射」展开参数和返回字段，在「能力概览」查看投递策略 |

> [!NOTE]
> 图片只展示页面结构和响应式排版，使用内存示例数据。

<table>
  <tr>
    <td width="72%" align="center" valign="top">
      <img src="./docs/assets/vue-control-preview-pc.png" alt="QQ 官方 V2 SDK 控制页桌面预览" width="100%" />
    </td>
    <td width="28%" align="center" valign="top">
      <img src="./docs/assets/vue-control-preview-mobile.png" alt="QQ 官方 V2 SDK 控制页手机预览" width="100%" />
    </td>
  </tr>
  <tr>
    <td align="center"><sub>桌面端：概览页状态与常用操作</sub></td>
    <td align="center"><sub>手机端：概览页纵向卡片布局</sub></td>
  </tr>
</table>

正式的插件视图入口是 `pages/control/index.html`（单文件内联构建产物），Vue 源码位于 `dash/`，多语言与视图元数据位于 `.astrbot-plugin/i18n/`。

## 安装

### 两种方式
**插件市场**：搜索 `QQ 官方 V2 适配器` 并安装。

**链接安装**： 在 AstrBot 插件管理中选择“从 Git 仓库安装”，输入：

   ```text
   https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter
   ```

依赖由 `requirements.txt` 声明：`qq-v2-sdk>=1.0.1,<2` 随插件环境安装，插件 ZIP 只包含依赖声明、不捆绑 SDK 源码。从使用旧依赖的早期版本升级时，正常重载或重启插件让 AstrBot 安装依赖；如果当前运行环境没有自动更新依赖，在 AstrBot 使用的 Python 环境中执行 `python -m pip install -U "qq-v2-sdk>=1.0.1,<2"` 后重载插件。第三方插件不需要安装或导入 `qq_v2_sdk`，继续按「第三方插件接入」通过 `ctx.service` 调用。



## 配置

### 平台接收方式

| 类型 | 适用场景 | 要求 |
| --- | --- | --- |
| `qq_official_v2` | WebSocket 接收 | AstrBot 可以访问 QQ 官方网关；无需公网入站端口 |
| `qq_official_v2_webhook` | Webhook 接收 | QQ 可以访问 AstrBot 的统一 HTTPS 地址 |

同一个机器人不能同时启用冲突的 WebSocket、Webhook 或分片实例。不同实例也不能重复占用同一个机器人和冲突的分片。

### 平台配置

可以手动填写 AppID 与 AppSecret，也可以在 AstrBot 的机器人页扫码接入。两种接收方式都支持扫码。插件当前只连接正式环境，旧配置中的 `environment` 和 `is_sandbox` 会被忽略。

#### 在机器人页扫码接入

1. 点击「创建机器人」，选择 QQ 官方 V2（WebSocket 或 Webhook），填写实例 ID。
2. 打开「启用」和「扫码接入」，AppID 和 AppSecret 都留空，保存实例。
3. 在机器人页选中刚创建的实例，等待几秒，点击右上角的「查看二维码」（手机端在机器人名称下方）。用手机 QQ 扫码并确认授权。
4. 验证通过后，插件自动保存凭据并启动连接。刷新机器人页后，「扫码接入」会隐藏。请刷新后再编辑，避免用旧表单覆盖新凭据。Webhook 仍需配置下方的回调地址。

「扫码接入」对应 `qq_v2_scan_login`，默认关闭。绑定后保留开关原值，已有凭据的实例继续使用原凭据。只有 AppID 和 AppSecret 都为空时才显示开关。二维码最多有效 3 分钟，过期后停用再启用即可重新申请。停用或删除实例会取消正在进行的扫码。此流程无需打开插件控制台。

未完成绑定时，关闭「扫码接入」并保存会取消当前二维码。若机器人仍启用且两项凭据均为空，实例会保持待启动，不会连接 QQ。重新开启「扫码接入」或填齐 AppID 和 AppSecret 后再次保存即可。

<details>
<summary>查看机器人页操作截图（使用模拟数据，二维码仅供演示）</summary>

![开启扫码接入后，机器人页显示「查看二维码」](docs/assets/qr-login-form.png)

![点击「查看二维码」后弹出的扫码窗口](docs/assets/qr-login-dialog.png)

</details>

#### 接收设置

Webhook 实例还需要唯一的 `webhook_uuid`，QQ 回调地址为：

```text
/api/platform/webhook/{webhook_uuid}
```

WebSocket 支持自动分片和手动分片。自动模式按 QQ 网关返回的推荐值启动完整分片组，插件自身最多启动 32 片；手动模式使用 `[index, count]` 指定分片。

启用 `webui_enabled` 后，也可以在控制台的「概览」中生成二维码。已有凭据时先展开「更换绑定」。用手机 QQ 扫码并确认提交后，到「机器人配置」启用实例并重载。扫码租约短期有效，过期后需要重新生成。

<details>
<summary>查看控制台的「待绑定」状态（模拟数据）</summary>

未绑定的机器人可以打开「概览」和「机器人配置」。绑定后即可访问该机器人的指令菜单和消息记录。

![桌面端待绑定实例](docs/assets/unbound-pc.png)

<img src="docs/assets/unbound-mobile.png" alt="移动端待绑定实例" width="320">

</details>

### 插件设置

| 配置项 | 类型 | 默认值 | 说明 |
| --- | --- | ---: | --- |
| `webui_enabled` | bool | `true` | 提供 V2 Pages 管理接口 |
| `remote_menu_sync` | bool | `false` | 允许托管面板同步到 QQ |

资料库记录上限、字节上限、过时秒数和失败冷却改在 「数据与维护 → 全局数据库」的资料库分区保存，保存后立即生效，不写入实例配置代次。

### 高级设置

在「指令菜单 → 本地菜单」中编辑时，预览会随草稿更新。点击「保存草稿」保留编辑，再点击「应用到本地」使设置生效。要回滚，可在「版本」中恢复旧草稿并重新应用。

「QQ 面板发布」使用已在本地生效的版本。核对机器人、场景和目标范围后点击「检查并预览」。更换场景或目标须重新检查。发布前需要开启全局面板同步并确认发布范围。

常用默认值如下。

| 配置项 | 默认值 |
| --- | ---: |
| `media_max_bytes` | `32000000` |
| `stream_fallback` | `aggregate` |
| `stream_max_chars` | `4096` |
| `stream_timeout` | `120` 秒 |
| `typing_enabled` | `false` |
| `keyboard_enabled` | `false` |
| `keyboard_execute` | `false` |
| `ticket_ttl` | `120` 秒 |
| `panel_writes` | `false` |

`apply` 只应用到本地运行设置。远端菜单和面板还需要开启 `remote_menu_sync`，并在 Pages 中确认具体作用域。

### 消息格式

平台配置中的 `use_markdown` 默认是 `true`。它只影响没有显式指定格式的普通文本回复和文本流；图片、文件、卡片和显式指定的消息格式不会被它改写。

## 使用

### 五分钟接入

1. 创建 QQ 官方机器人，准备 AppID 与 AppSecret。
2. 在 AstrBot 中选择 WebSocket 或 Webhook 平台类型，填写平台配置并启用实例。
3. 保存后重载平台，在 Pages 状态页确认 `online` 和 `message_ready`。
4. 在已配置的群中 @机器人发送消息，或向机器人发送 C2C 消息。

本体不再注册聊天菜单命令；`v2menu`、`v2menu md` 与 `v2menu kb` 均由可选扩展插件调用 `qq-extension` 的 `menu_page` 和 `send_menu_keyboard` 完成。本体继续持有键盘票据、互动 ACK、自有按钮点击处理（菜单翻页与确认/执行投影）以及 QQ 客户端。

```text
v2menu
v2menu md
v2menu kb
```

群聊菜单需要 @ 唤醒，或引用本机器人在同一会话中已确认发送且引用缓存未过期的消息来唤醒。帮助、Markdown 或键盘在当前场景不可用时会按实现规则回退或返回明确错误。

### 第三方插件接入

提供方 ID 是 `astrhub/astrbot_plugin_qq_official_v2adapter`。一次调用可用 `await ctx.service.require(提供方ID, 服务名)`；长期使用服务的组件可通过 `ctx.service.attach(...)` 接收加载和卸载通知。QQ 聊天事件从 `event.get_extra("qq_v2_ref")` 取来源，后台任务从 `qq-native.list_instances()` 选择对应平台和代次。

[SDK 接入指南](docs/development/sdk.md) 给出了依赖声明和完整插件示例。使用旧私有 `button_callback` 的插件需要迁移并重新发布按钮；普通 `event.send(...)` 回复和宿主便携按钮继续可用。可选的 [QQ 官方 V2 扩展插件](https://github.com/piexian/astrbot_plugin_qq_official_v2extensions) 基于上述服务提供 `v2menu` 聊天菜单与 13 个群工具，本适配器自身不注册群管理 LLM 工具。

### 发送范围

| 场景 | 支持 | 约束 |
| --- | --- | --- |
| 群聊 | 文本、Markdown、At、Reply、媒体、Json 卡片、键盘 | 被动回复来源通常有效 5 分钟；主动发送受观察和 QQ 权限限制 |
| C2C | 文本、Markdown、媒体、原生流、typing | 被动回复来源使用保守的 60 分钟窗口；typing 需要真实来源 |
| 频道文字子频道 | 文本、Markdown、At、Reply、图片 | 出站发送需要在线 WebSocket |
| 频道私信 | 文本、Markdown、图片 | 出站发送需要在线 WebSocket，DM 只支持图片 URL |

入站附件只在消费时按需读取，不会收到一条消息就下载所有附件。无法安全转换的媒体会保留为文件或 Unknown，并保留原始元数据。

## 事件绑定的平台兼容接口

`event.bot` 就是当前事件绑定的 `V2Client`；`event.bot.api` 与 `event.bot` 是同一实例。同一客户端提供 `client.qq` 原生调用，以及 `client.api` / `client.call_action` / `client.<action>` 的 OneBot v11 风格投影。这是 AstrBot 进程内 Bot API，不是 NapCat/Lagrange HTTP 服务。边界见 [OneBot v11 说明](docs/ONEBOT.md)，对应关系见 [SDK 迁移指南](docs/development/sdk-migration.md)。

控制页面不通过兼容 action 执行 QQ 操作。页面请求先经过 Dashboard 管理员认证、CSRF、实例指纹和版本检查，再由 `ControlAPI` 调用连接管理、设置存储、`PanelService` 托管状态机和当前 SDK 服务。

## Vue 控制页面开发

稳定的插件视图入口是 `pages/control/index.html`，由 `dash/` 下的 Vue 源码单文件构建生成，亮暗主题与中英文界面自动跟随 AstrBot 本体 WebUI。前端开发、ControlAPI 接口和统一操作调度见[Vue 控制页面与 SDK 集成](docs/development/vue-control-page.md)。

## 限制与排障

- QQ 权限、配额和频控以当次服务端响应为准。
- QQ 使用场景专用 OpenID 和官方 ID；不要把 QQ 号、群号或频道 ID 互相替换。
- 超时、断线、`unknown`、`result_unknown` 或部分成功不会自动重放。先用原 `operation_id` 查询状态。
- 按钮回调键盘默认关闭，开启后仍需满足当前实例、会话、操作者和 QQ 权限条件。
- Webhook 收到 HTTP 200 只表示请求验签并进入接收流程，不代表消息已经完成 AstrBot 投递。

常见错误和处理方法见 [开发者排障](docs/development/troubleshooting.md)。

## 项目结构

```text
astrbot_plugin_qq_official_v2adapter/
├── main.py                         # 插件注册与宿主入口
├── _conf_schema.json               # 插件设置 Schema
├── metadata.yaml                   # 插件元数据
├── contract/                       # 插件服务的类型声明
├── dash/                           # Vue 控制页面源码与 Vite 构建配置
├── pages/control/                  # 稳定的 Plugin Pages 控制台入口
├── v2/
│   ├── adapter.py                  # 平台实例、重载与生命周期
│   ├── client.py                   # V2Client 与 NativeView
│   ├── event.py                    # AstrBot 聊天事件
│   ├── native_policy.py            # 原生写入策略与宿主账本桥
│   ├── services/                   # 插件服务、消费方绑定与任务生命周期
│   ├── sdk/                        # CoreConsumer 核心消费逻辑（ingress.py）
│   ├── messaging/                  # 消息转换、发送与账本
│   ├── media/                      # 媒体读取与上传
│   ├── profiles/                   # 资料缓存与名单状态
│   └── extensions/                 # 按钮、菜单和管理扩展
├── tests/                          # 回归测试
├── docs/                           # 开发者文档
├── requirements.txt
└── README.md
```

## 开发者文档

- [QQ 官方 API V2 文档镜像（198 页，含 20261211 变更增量）](docs/qqbot-wiki-v2/README.md)
- [qq-v2-sdk 官方文档](https://qq-v2-sdk.astrhub.org/)（SDK 自身的接口、方法与事件功能说明）
- [开发者文档索引](docs/README.md)
- [插件服务接入指南](docs/development/sdk.md)
- [服务覆盖与兼容边界](docs/SDK_COVERAGE.md)
- [Vue 控制页面与 SDK 集成](docs/development/vue-control-page.md)
- [从平台 SDK 迁到插件服务](docs/development/sdk-migration.md)
- [事件模型](docs/development/events.md)
- [发送、媒体与幂等](docs/development/delivery-and-media.md)
- [连接、代次与配置](docs/development/lifecycle-and-configuration.md)
- [OneBot v11 说明](docs/ONEBOT.md)
- [测试与 CI](docs/development/testing.md)

## 支持

- [AstrBot 文档](https://docs.astrbot.app/)
- [QQ 机器人官方 API V2](https://bot.q.qq.com/wiki/develop/api-v2/)
- [Issue 区](https://github.com/Astrhub/astrbot_plugin_qq_official_v2adapter/issues)

## 社区
> [!NOTE]
> 欢迎加入QQ群 **1073129740** 一起来讨论

## 许可

本项目使用 [AGPL-3.0](LICENSE)。平台图标的来源与许可见 [assets/LICENSE.AstrBot-Dashboard](assets/LICENSE.AstrBot-Dashboard)。
