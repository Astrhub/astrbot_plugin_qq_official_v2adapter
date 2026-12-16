# V2 镜像完整性核查

核查时间：2026-11-04（UTC+8）；上一轮完整核查为 2026-10-25。范围：`develop/api-v2/` 文档，不包括站外 SDK、Agent 接入或登录绑定接口。

## 覆盖与来源

- 官方当前部署为 `v1.47.0`；沿用 2026-10-25 的 210 个 V2 路由归并结果，仍为 **192 个正文页面**，全部抓取成功并列入 `README.md`。
- 每页均校验 HTTP 200、最终 URL 与请求 URL 一致、站点版本一致、标题及正文非空；192 份原始 HTML 的 SHA-256 全部通过复核。
- 自动生成的 API 页面仍为 47 个、事件页面仍为 22 个；素材管理是指南页，不能仍把 47 当作全部业务接口数。
- 逐页 URL、响应、更新时间、哈希及差异状态见 [MANIFEST.json](MANIFEST.json)。

## 排版复核

- 恢复块间距，修复 146 张表和 18 个列表未正确渲染的问题；现 517 张表、462 个代码块、22 张图片的结构与原始 HTML 一致，表格单元格及正文无未解释差异。
- 将 87 个带 `schema-*` 锚点的加粗对象名恢复为真实标题，并按原始位置及重复标题序号重写 182 个本地锚点；未解析或歧义链接为 0。
- 11 个官方索引页仅含标题，已追加“镜像目录”导航；其中群管理目录无子页，仅提供返回上级链接，不填造协议正文。
- 内嵌格式页用代码格式保留 `&amp;`、`&lt;`、`&gt;` 字面量；3 个含错误空格的 Emoji 锚点已修正到实际标题。
- 两页相同的 data-URI 图片已去重保存为 [本地资源](assets/README.md)，避免 GitHub 清除图片地址。
- 富媒体页分片上传流程图：官方 ASCII 图混排 CJK 与制表符，宽度随字体漂移无法稳定对齐；已按原文文字重绘为 Mermaid 流程图（GitHub 原生渲染），语义未变。

## 与 2026-09-19 本地镜像的差异

页面由 191 增至 192：新增 1 页、删除 0 页；既有页面中 188 页有文本差异、3 页一致。本轮差异主要为块间距、对象标题、锚点和镜像导航，不代表 188 页官方契约均有变化。

主要官方正文变化：

1. **素材管理**：新增 `server-inter/message/material-management.md`，覆盖 prepare、预签名 PUT、complete、游标查询、删除及 8 个素材错误码；Markdown 页新增 `qqbot-media://` 引用说明，变更记录新增 `20261021`。
2. **群/C2C 富媒体上传**：新增 `file_data` 二进制直传及 5MB 上限说明，调整 `file_name` 要求；群上传页补充语音 `mp3/wav`，富媒体概述新增消息类型与格式表。
3. **群事件**：`GROUP_MEMBER_ADD` 移除事件体和示例中的 `user_openid`；全量群消息的 `content` 补充成员 `<@member_openid>`、全体 `<@all>` 与 `mentions` 的关系。
4. **访问凭证**：`dev-prepare/access-token.md` 与 `interface-framework/api-use.md` 补充 `POST https://api.bot.qq.com/app/getAppAccessToken` 基础请求信息。
5. **用户事件**：补充 `FRIEND_ADD`、`FRIEND_DEL`、`C2C_MSG_REJECT`、`C2C_MSG_RECEIVE` 的 Intent、触发场景、权限和推送方式表。

官方变更记录只新增 `20261021` 素材管理一项；上表其余内容是当前线上正文与旧本地镜像的差异，不全部代表 2026-10-21 当日发布，也不证明真实接口权限或调用已通过。

## 2026-11-04 在线复核

- 192 个 URL 全部返回 HTTP 200，其中 191 个响应含 `Last-Modified`；187 页与 2026-10-25 快照字节数相同，线上站点资源标记由 `v1.42.0` 更新为 `v1.47.0`。
- 5 页有实质正文变化：`changelog.md`、`autogen/index.md`、`server-inter/message/trans/text-chain.md`、`v2_groups_group_openid_messages.post.md`、`v2_users_user_openid_messages.post.md`。按原镜像排版手工转写这 5 页，并只更新这 5 页首行的抓取日期。
- 官方变更记录新增 `20261028` 群聊/单聊图文卡片消息和 `20261026` 群聊 @全部成员；发送页新增 `msg_type=8`、`MessageCard` 与图文卡片示例，文本交互页改写群聊/文字子频道 @ 能力表。
- 其余 187 页正文、本地校注、锚点、Mermaid 流程图和索引导航保持不变。`MANIFEST.json` 记录本轮线上原页字节数与 SHA-256；`comparison_20261104` 保留与 10-25 快照的对比口径。

## 失效引用与本地校注

2026-10-25 复核以下原始目标仍跳转至 V2「启动接入」：`gateway/message/model.html`、`openapi/guild/model.html`、`openapi/guild/role_model.html#DefaultRoles`。保留 2026-09-19 的四处本地校注和有效链接，另保留角色对象页不存在 `#DefaultRoles` 锚点的修正；不修改协议字段。

Markdown 示例中的模板变量和 `qqbot-media://` 引用不是待抓取页面。镜像补充内容仅限排版、有效链接、现有页面导航及原图保存，并在此记录。

2026-11-04 在群聊发送、单聊发送和文本交互页各增加一段“本地实现调用链”，依据当前源码说明 `SendingCore`、原生发送、媒体上传、C2C 流式分片与引用索引的实际路径，并明确 `msg_type=8/card` 及群聊 @全部成员尚未接入。这些段落均标记为非官方正文；`MANIFEST.json` 的线上 HTML 哈希保持原值，仅相应页面的本地 Markdown 字节数和哈希更新。

## 2026-11-16 差异补页

按官方 changelog `20261116` 增补，未整库重抓。官方用户信息页 `GET /v2/users/{user_openid}/info` 已发布（10 QPS；响应 `username`/`avatar`/`allow_proactive_msg`/`union_openid`；错误码 40184001），本地新增对应 Markdown。`changelog.md` 写入当日变更。官方 autogen 索引页尚未列出该接口，本地索引按已发布页面增补并加校注。

changelog 字段已写入对应表格：C2C User 增加 `avatar`；群消息/群@ User 增加 `member_nickname` 与 `avatar`；群 info、群消息/群@、机器人进退群、群成员增减增加 `union_group_openid`（绑定第三方应用时有效，不作为路由主键）。官方 autogen 页表示例仍未同步，本地校注标明来源为 changelog，未改示例 JSON。`GROUP_MSG_RECEIVE`/`GROUP_MSG_REJECT` 官方表与 changelog 均未点名，未写入。

同日抽查官方站点资源为 `v1.50.0`（`app.83c054bf.js`），抽查页 Last-Modified 均为 `Mon, 16 Nov 2026 12:29:16 GMT`。发送页与消息总览 HTML 字节数与 11-04 快照相同。MANIFEST 保留 11-04 全量 `site_version`/`app_js`/`fetched_at`，另记 `incremental_*` 当前来源，并更新本轮核对页哈希与第 193 页。群/C2C 发送页本地实现校注为 `msg_type=8` tuwen 已接入。

## 2026-11-24 复核与增量

全量抓取 193 个 URL，全部 HTTP 200；`sitemap.xml` 的 193 条 V2 路由与本地 193 个 Markdown 一一对应，无新增、无删除。本轮站点资源为 `v1.51.0`（`app.f79e2409.js`），全站 `Last-Modified` 同为 `Fri, 20 Nov 2026 07:06:01 GMT`，是整站部署时间，无法据此判断单页变化；因此改用每页“上次更新”字段与 `MANIFEST.json` 记录比对，正文差异用 8-gram 句子覆盖比对复核。

有 13 页的官方更新时间晚于记录：11/16 17:01 的群信息接口与机器人进退群、群成员增减四页，11/16 17:13 的两个群消息事件与单聊事件页，11/16 19:50 的群成员批量移除页，11/17 16:00 的变更记录、群聊发送、单聊发送与消息总览页。其余 180 页只有 3 处本轮之前既有的转写差异（`rich-media.md` 的 Mermaid 重绘、`material-management.md` 的图片语法代码格式、`type/markdown.md` 的 Emoji 链接写法），未改。

官方正文变化：

1. `changelog.md` 新增 `20261117`：群消息 `msg_id` 可用于 `POST /v2/users/{user_openid}/messages` 私聊回复该群消息发送者（要求好友关系）；群消息被动回复次数上限由 5 次提升至 50 次（机器人开发者为该群群主或管理员时，群内与私聊回复均适用）；群消息被动回复有效期由 5 分钟延长至 60 分钟。群聊发送、单聊发送与消息总览页同步该规则，单聊自身的 `msg_id` 说明仍写 5 分钟。
2. 两个群消息事件页与单聊事件页把 `author` 改为 `GroupUser`／`C2CUser`，`mentions` 改为 `GroupMentionsUser` 并新增该类（含 `is_you`、`scope`、`member_nickname`），`MsgElement` 删除 `author`；`member_nickname` 描述改为“群场景：用户在群内的昵称”。
3. `union_group_openid` 与 `union_openid` 的描述按官方改为“跨应用关联群openid，当绑定了3方应用时有效”／“跨应用关联用户openid…”。
4. 群成员批量移除页删除 `add_to_member_blacklist` 入参、`add_to_member_blacklist_fail_openids` 响应字段与“内邀接入”提示，错误码表改为 `40103012`／`40103011`，原 `11253` 不再出现。

本轮只做文档增量：13 页正文与首行抓取日期（2026-11-24）已改写，`MANIFEST.json` 更新全部页面线上字节数、SHA-256、`Last-Modified` 与页面“上次更新”，并对 13 页重算 Markdown 字节数与哈希，另新增 `comparison_20261124` 记录本轮口径。插件侧的群来源有效期仍按 300 秒截断，未随本次文档同步调整。

## 2026-11-24 本地校注（回复窗口与群移除）

- 单聊发送页的 `msg_id` 行仍写 5 分钟，与同页 60 分钟被动窗口冲突，新增一条镜像校注说明插件口径，官方行文未改。
- `20261117` 的群与 C2C 60 分钟窗口已随 `981063d` 落到代码；本分支让重复观察的来源保留最早时间并按当前窗口重算到期，避免旧行沿用 300 秒。上文“插件侧的群来源有效期仍按 300 秒截断”是当次只做文档增量时的状态。
- 群成员批量移除页删除的 `add_to_member_blacklist` 入参与响应字段已从插件请求和校验里移除，`blacklist` 选择改为显式 `unsupported`。

## 2026-12-02 差异补页

按官方变更记录 `20261127` 增量更新 2 页（`changelog.md` 与 `autogen/api/v2_groups_group_openid_messages_message_id.delete.md`），未整库重抓。

1. `changelog.md` 新增 `20261127` 优化项：群消息撤回支持通过错误码区分消息已撤回与被其他成员撤回的场景。
2. 撤回群聊消息页错误码表在 `40064004` 与 `50065001` 之间新增 `40064009`（操作失败，消息已被其他成员撤回）与 `40064010`（操作失败，消息已被本机器人撤回，无法重复操作；排查建议为“机器人已经撤回过消息，重复撤回”）。
3. 同期核对撤回单聊消息页（`v2_users_user_openid_messages_message_id.delete.md`）、公共错误码页（`openapi/error/error.md`）与消息收发概述页（`server-inter/message/overview.md`），这三页未加入上述群撤回错误码。

同日页面静态资源版本为 `v1.52.0`。本轮只核对渲染后的正文，未下载原始 HTML 字节流，因此 `MANIFEST.json` 保留 2026-11-24 全量抓取的 `site_version`/`app_js`/`fetched_at` 与各页 `raw_bytes`/`raw_sha256`/`last_modified`/`page_last_updated`，只更新 `incremental_fetched_at`、`incremental_site_version`、2 个已改写 Markdown 文件的字节数与 SHA-256，并新增 `comparison_20261202`。

## 2026-12-17 差异补页（20261211）

- 依据官方 changelog `20261211` 和官方 sitemap 中 2026-12-14 更新的 V2 路由，增量新增 5 页、改写 4 页，未整库重抓。
- 新增：公告接口 `v2_groups_group_openid_announces.get.md` 和 4 个事件页；更新：`changelog.md`、`v2_groups_group_openid_info.get.md`、`v2_groups_group_openid_bot_state.get.md`、`autogen/index.md`。
- `info` 页限频改为 30 QPS，新增 `owner_openid`/`owner_union_openid`；官方响应表已含 `union_group_openid`，示例仍不含，本地校注改为只说明示例未同步。
- `bot_state` 页新增 `admin_permissions` 及 `BotPermissionItem`；示例按官方改为 `member_role: admin` 并修正原缺引号问题；限频仍为 30 QPM。
- `autogen/index.md` 新增公告接口与 4 个事件，并把用户信息接口移到官方“用户/用户信息”分组，删除此前“官方索引尚未列出”的本地校注。
- 4 个新事件 Intent 均为 `GROUP_AND_C2C_EVENT (1<<25)`；官方 `event-emit.html` 的 Intents 页未更新（仍为 9/11/2026），镜像该页不改。
- 站点资源版本同轮抽查为 `v1.55.0`（`app.84e4923e.js`）。
- 说明 MANIFEST 口径：保留 2026-11-24 全量 `site_version`/`app_js`/`fetched_at` 与旧页 `raw_*`/`last_modified`/`page_last_updated`；更新 `incremental_fetched_at`、`incremental_site_version`、`incremental_app_js`；新增 5 页记录渲染正文来源的 `page_last_updated`，其 `raw_bytes`/`raw_sha256`/`last_modified` 为 `null`（本轮未下载原始 HTML 字节流）；更新 4 个已有页的 Markdown 字节数与 SHA-256；新增 `comparison_20261217`。
