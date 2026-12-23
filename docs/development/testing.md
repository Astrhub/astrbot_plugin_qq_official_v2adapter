# 测试与 CI

## 环境

CI 使用 Ubuntu 24.04、Python 3.12、Node 24、bubblewrap，以及 `tests.yml` 固定的 AstrBot 4.30.4 源码版本。测试禁止连接真实 QQ；所有上游请求必须映射到本地 fixture。

需要先准备 AstrBot host checkout 和虚拟环境，然后从仓库根目录运行隔离脚本：

```bash
ASTRBOT_SOURCE="$PWD/.host-source" \
PYTHON_ENV="$PWD/.host-source/.venv" \
bash scripts/test-isolated.sh -q
```

脚本会使用独立 user/PID/network namespace、只读挂载源码和临时数据。不要直接运行 `pytest tests`：`tests/conftest.py` 会拒绝不在隔离沙箱中的导入。

## 类型检查（Pyright）

`pyrightconfig.json` 用 `basic` 模式检查 `main.py`、`api.py`、`v2` 和 `contract`（目标 Python 3.12），不检查 `tests`。CI 在 `.github/workflows/pyright.yml` 里直接安装 `astrbot==4.30.4`、`pyright==1.1.411` 和 `requirements.txt`（不拉取 `.host-source` 源码，也依赖 `qq-v2-sdk` 自带的 `py.typed` 类型信息）。

本地安装相同版本依赖后从仓库根目录运行：

```bash
python tools/check_pyright.py
```

CI 仅在 `main.py`、`api.py`、`v2`、`contract`、依赖或类型检查配置变更时运行；纯文档或 `tests` 改动不触发。

脚本读取 `tools/pyright-baseline.json` 做增量门禁：任何不在基线里的报错都会以退出码 1 失败。基线只收宿主 `Protocol` 漏声明、跨类鸭子类型参数和跨方法 Optional 状态等既有噪音；新增报错优先改代码或补类型声明消除，不要扩大基线。修掉基线里的旧报错后，运行 `python tools/check_pyright.py --update` 收紧基线并一并提交。

按仓库门禁顺序，本地正式类型与 Ruff 门禁在当前 SHA 远端 CI 通过后执行，不阻塞本地隔离测试。

## 回归分组

| 主题 | 重点测试 |
| --- | --- |
| 装配与生命周期 | `test_assembly.py`, `test_lifecycle.py`, `test_connection_settings.py` |
| 网关与收件箱 | `test_transport_receive.py`, `test_gateway_shards.py`, `test_shard_supervision.py`, `test_inbox_capacity.py` |
| 插件服务与独立消费方 | `test_service_runtime.py`、`test_service_native.py`、`test_service_events.py`、`test_service_transfers.py`；`test_assembly.py` 通过 `services_assembly.py` 装配消费插件 |
| 平台事件与 SDK | `test_sdk_events.py`, `test_sdk_ingress.py`, `test_sdk_public_compat.py` |
| 消息与来源 | `test_messaging_delivery.py`, `test_messaging_faults.py`, `test_reply_fallback.py`, `test_streaming.py` |
| 媒体 | `test_media_contract.py`, `test_media_boundary.py`, `test_media_faults.py`, `test_media_upload.py` |
| 互动与管理 | `test_button_callbacks.py`, `test_extension_dispatch.py`, `test_management.py`, `test_group_tools_boundary.py` |
| 进程内 OneBot 兼容 | `test_sdk_compat_dispatch.py`, `test_onebot_config_instances.py`, `test_sdk_onebot_profiles.py` |
| Pages | `test_page.py`, `test_panel_ledger.py`, `test_panel_resilience.py`, `test_web_api.py` |

Vue 控制页面的源码在 `dash/`，正式构建产物是单文件页面 `pages/control/index.html`。修改 `dash/` 后执行：

```bash
npm ci --prefix dash --ignore-scripts
npm run build --prefix dash
git diff --exit-code -- pages/control/index.html
```

如果界面变化需要同步更新 README 的桌面与手机预览图，在本机装有 Chrome/Chromium 时执行 `npm run build:previews --prefix dash`（或用 `CHROMIUM_PATH` 指定浏览器二进制），并一并提交 `docs/assets/` 下重新生成的 PNG。

CI 会执行 `npm ci --prefix dash --ignore-scripts` 和 `npm run build --prefix dash`，检查 `pages/control/index.html` 无未提交的产物漂移，并校验 `README.md` 引用的两张预览 PNG 存在且 PNG 签名与尺寸有效（CI 不重新生成预览图）。

## 编写测试时的约束

- 使用临时 SQLite 和本地 aiohttp upstream，不要读取操作者的 AstrBot 数据目录。
- 为每个测试建立独立 robot/platform identity；不要依赖数字 ID 或全局单例。
- 覆盖 unknown、partial、stale generation、配置冲突和持久化恢复路径。
- 发送测试必须断言 operation ledger，而不只断言 HTTP mock 被调用。
- 修改页面时运行 Node 页面测试，并在 PR 中附页面截图。
- 区分 `qq-onebot.call_action` 的动作白名单和事件绑定平台客户端的原生兼容转发。相同的群查询应得到各自的投影，发送仍共用源消息序号和账本。
- 服务装配使用独立消费插件，检查一次性挑战、不同消费方的引用隔离、重载撤销，以及分片和流式任务的清理。编写消费方 fixture 时，不输出私有令牌或完整通知。

## CI 变更

修改传输、协议、存储 schema 或公共 API 时，同时更新 `.github/workflows/tests.yml`、迁移说明和对应回归组。测试通过不代表 QQ 账号具备某项官方权限；需要把“代码支持”和“账号授权”分开记录。
