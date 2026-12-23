# 服务覆盖与兼容边界

本页只记录本适配器自身维护的服务与宿主边界。QQ 官方 HTTP 接口清单、`qq-v2-sdk` 的具名方法签名、媒体构造器、事件模型与参数细节由 SDK 维护，统一查阅 [`qq-v2-sdk` 官方文档](https://qq-v2-sdk.astrhub.org/)，本仓库不再逐表复述。

## 跨插件原生服务（`qq-native`）

- 服务声明以 `v2/services/native_contract.py` 和 [`contract/qq-native/__init__.pyi`](../contract/qq-native/__init__.pyi) 为准（签名、分页参数与返回字段），接入步骤见[插件服务接入指南](development/sdk.md)。
- 原生服务按实例代次调用，写操作进入本适配器的操作账本和管理权限检查；`ref` 与 `owner_token` 由本适配器解析与校验，出入参限定为普通 JSON。
- 本适配器侧的大小与分页约定：`post_group_file`、`post_c2c_file` 的 `file_data` 在 `qq-native` 中限制为解码后不超过 5 MiB（`v2/services/native.py`），分片文件走 `qq-transfers` 的上传任务；`qq-native` 的 `iter_*` 每次只返回单页 JSON 与游标，不返回 Python 异步迭代器。
- 跨插件可调用的方法集由本适配器的契约文件定义（`contract/` 下的 `qq-native`、`qq-onebot`、`qq-events`、`qq-transfers`、`qq-extension`），不能直接用 `qq_v2_sdk` 的方法清单推断跨插件服务允许调用的参数。

## OneBot 兼容调用

`qq-onebot` 服务与事件内的 `event.bot.call_action` 只映射本适配器支持的标准 OneBot v11 action 和 `_qq_` 扩展，不转发任意原生方法名；具体支持列表、`get_msg`/`get_forward_msg` 的本地历史查询规则和 `unsupported` 边界见 [OneBot v11 说明](ONEBOT.md)。
