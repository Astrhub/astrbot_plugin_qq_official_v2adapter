# 持久化、迁移与恢复

## 数据文件

owner 初始化以下自有资源：

| 资源 | 文件/目录 | 用途 |
| --- | --- | --- |
| Pages 设置 | `settings.sqlite3` | draft/applied、revision、版本历史和命令绑定 |
| 原始收件 | `transport.sqlite3` | receipt、pending、delivered、retained/quarantine |
| 消息账本 | `messaging.sqlite3` | identity、去重、reply source、sequence、operation、扩展状态、脱敏 `delivery_audit`（每个机器人最多 4096 条）、插件级 `message_policy` |
| 资料缓存 | `profiles.sqlite3` | 当前/历史成员资料、名单连续性和插件级 `profile_policy` |
| 消息历史 | `history.sqlite3` | 本地观测消息、转发节点、FTS5 检索索引和保留策略；默认 unlimited，与发送账本隔离 |
| 媒体临时区 | `media-spool/` | 受界限保护的本地媒体副本 |

凭据仍由 AstrBot 平台配置持有。按钮票据、QQ presigned URL 和正文不应写入日志；presigned URL 只在上传流程中短暂存在。

## 操作状态

消息和扩展账本把一次逻辑操作绑定到 robot、scene、target、source 和请求摘要。常见状态：

```text
reserved -> in_flight -> sent
                    -> rejected / not_sent / unknown / partial
```

初始化会把旧的 `in_flight` 标成 `unknown`、旧的 `reserved` 标成 `not_sent`，两者都不删除。unknown、partial 和历史淘汰的操作都不能通过删除记录或换 operation ID 自动重放。
尝试次数和重试次数随操作绑定一起提交。流式续帧不算重试，同一帧重新提交只在主发送操作计一次。状态汇总按保留的操作统计，重试总数按保留的绑定统计，正常淘汰回执不会丢失计数。

业务提交后再写诊断计数和脱敏日志。旧记录缺少计数、计数不一致或出现无绑定的尝试记录时，`retry_count_complete` 为 false，`retry_count_total` 为 null。日志写入失败时，`debug_log_complete` 在保留期内为 false；缺口标记暂时无法落盘时由当前进程记录。控制台只显示操作 ID 摘要。

## 保留时间与条目上限

`messaging.sqlite3` 的观察数据（identity、target、delivery、ref、reply source）与发送账本默认保留 7 天；条目上限默认为 identity 4096、source 16384、operation 32768。控制页「数据与维护 → 全局数据库」的运行时状态库卡片可改保留秒数与三个上限，保存后立即按新上限修剪过期条目。策略存在 `message_policy` 单行表中，重启后继续生效；构造参数只在首次建库时作为初始值。

## 升级与回退

升级前停机备份完整的插件数据目录和本体平台配置。不要只备份某一张 SQLite 表，也不要清理 `unknown`、pending 或 retained 收件。回退必须恢复与代码版本匹配的整套数据库和配置；不同版本的消息账本、transport schema 或扩展状态不能混用。
如果升级时 `messaging.sqlite3` 达到 128 MiB 上限，无法完成建表或迁移，插件会停止初始化。请保留原库，恢复升级前的完整备份和对应版本，处理容量问题后再升级。

配置升级会规范自有字段、保留实例 ID/AppID/凭据，并清理旧 transport 别名或沙箱字段；读取/规范化本身不会连接 QQ。保存失败时保留旧内存配置。
本地配置读写会忽略未声明字段；已知字段缺失、类型错误、越界或容量不足仍会明确失败，避免带着不可运行的配置启动。

## 恢复边界

- 原始收件箱恢复只补齐可确认的 checkpoint，不重复应用已完成的聊天转换或互动 ACK。
- 发送 unknown 只允许查询原账本；服务端是否已经产生副作用仍需由业务确认。
- 资料缓存带 `source`、`as_of`、`received` 和成员状态；历史资料不能直接恢复为当前管理员权限。
- 数据库损坏、容量耗尽或锁失败应让当前实例进入明确降级/失败状态，不应静默新建空库覆盖旧数据。
- 消息历史按实例 `settings_key` 隔离；范围删除必须带 scene、target、since 或 until，全量清空只走 purge。
- 消息查询用 FTS5（宿主 jieba 预分词）检索 `history.sqlite3`；FTS5 不可用时降级为 `event_json` 的 LIKE，并在状态与查询结果中标明 `search_mode`。存量库按批补索引。索引写入失败不影响消息入库和发送账本。
