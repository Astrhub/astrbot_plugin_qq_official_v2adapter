# 测试与 CI

## 环境

CI 使用 Ubuntu 24.04、Python 3.12、Node 24、bubblewrap，以及 `tests.yml` 固定的 AstrBot 4.30.4 源码版本。测试禁止连接真实 QQ；所有上游请求必须映射到本地 fixture。

本地按 `.github/workflows/tests.yml` 固定的版本把宿主源码临时放在 `/dev/shm`，复用装好依赖的 Python 环境。下面的示例要求 `/dev/shm/astrbot-host/astrbot/` 存在。按实际位置调整路径；如果默认的 Node 不是 24，请先把 `NODE_BIN` 设为 Node 24 可执行文件的路径。然后从仓库根目录运行：

```bash
TMPDIR=/dev/shm \
ASTRBOT_SOURCE=/dev/shm/astrbot-host \
PYTHON_ENV=/root/work/.venv \
bash scripts/test-isolated.sh -q
```

脚本会使用独立 user/PID/network namespace、只读挂载源码和临时数据。不要直接运行 `pytest tests`：`tests/conftest.py` 会拒绝不在隔离沙箱中的导入。

## 类型检查（Pyright）

`pyrightconfig.json` 用 `basic` 模式检查 `main.py`、`api.py`、`v2` 和 `contract`（目标 Python 3.12），不检查 `tests`。CI 在 `.github/workflows/pyright.yml` 里直接安装 `astrbot==4.30.4`、`pyright==1.1.411` 和 `requirements.txt`（无需检出宿主源码，使用 `qq-v2-sdk` 自带的 `py.typed` 类型信息）。

本地安装相同版本依赖后从仓库根目录运行：

```bash
python tools/check_pyright.py
```

CI 仅在 `main.py`、`api.py`、`v2`、`contract`、依赖或类型检查配置变更时运行；纯文档或 `tests` 改动不触发。

脚本读取 `tools/pyright-baseline.json` 做增量门禁：任何不在基线里的报错都会以退出码 1 失败。基线只收宿主 `Protocol` 漏声明、跨类鸭子类型参数和跨方法 Optional 状态等既有噪音；新增报错优先改代码或补类型声明消除，不要扩大基线。修掉基线里的旧报错后，运行 `python tools/check_pyright.py --update` 收紧基线并一并提交。

## 静态检查（Ruff）

根目录的 `ruff.toml` 保留 Ruff 默认规则，并启用 `TID251` 禁止导入 `logging`、`loguru` 和 `structlog`。只有 `tests/**` 豁免这条规则。生产代码从 AstrBot 导入 `logger`。

本地隔离测试和当前 SHA 的远端 CI 依次通过后，再运行正式的 Ruff 和 Pyright 检查。先用 `ruff --version` 确认版本为 `0.15.20`，再从仓库根目录运行 `ruff check .`。

## 回归分组

| 主题 | 重点测试 |
| --- | --- |
| 装配与生命周期 | `test_assembly.py`, `test_lifecycle.py`, `test_connection_settings.py`, `test_onboarding.py` |
| 网关与收件箱 | `test_transport_receive.py`, `test_gateway_shards.py`, `test_shard_supervision.py`, `test_inbox_capacity.py`, `inbox_assembly.py` 的全宿主收件箱冒烟 |
| 插件服务与独立消费方 | `test_service_runtime.py`、`test_service_native.py`、`test_service_events.py`、`test_service_transfers.py`；`test_assembly.py` 通过 `services_assembly.py` 装配消费插件 |
| 平台事件与 SDK | `test_sdk_ingress.py`（含入站消息写入历史记录时的 `Reply.time`） |
| 消息、来源与流式 | `test_messaging_delivery.py`, `test_messaging_faults.py`, `test_reply_fallback.py`, `test_streaming.py`, `test_session_compat.py`, `test_session_fallback.py` |
| 存储迁移与状态策略 | `test_store_migrations.py`, `test_message_state_policy.py`, `test_operation_history.py`, `test_source_expiry.py` |
| 互动、资料库与管理 | `test_button_callbacks.py`, `test_extension_dispatch.py`, `test_management.py`, `test_profile_policy.py` |
| 帮助、菜单与面板 | `test_messaging_help_panels.py`, `test_messaging_wakeup.py`, `test_panel_ledger.py`, `test_panel_resilience.py` |
| 进程内 OneBot 兼容 | `test_sdk_compat_dispatch.py`, `test_onebot_config_instances.py`, `test_sdk_onebot_profiles.py` |
| Pages 与控制 API | `test_page.py`（单个 Node 进程检查 API 状态、扫码轮询和事件订阅对话框）、`test_web_api.py` |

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
- **只断言运行时行为与持久化状态**：禁止读取生产源码比较子串或用 `str.index` 比较函数名出现位置来推断调用顺序；CI 已用 `git diff --exit-code -- pages/control/index.html` 保证前端产物新鲜度，pytest 不再去压缩 bundle 里 grep 文案，也不用 `.vue`/`.css` 子串匹配冒充布局或状态行为验证（真实页面状态逻辑可用 Node 直接执行测试，布局靠浏览器实测与 PR 截图）。
- **被弃用或下线必须移除相关测试**：功能、API、字段、模块或旧行为被弃用并移除时，在同一改动里删除对应测试，不留 `not hasattr`、`import` 抛 `ModuleNotFoundError` 之类“墓碑断言”，也不留不再被收集、无人引用的手工脚本。只有明确声明继续支持的兼容窗口契约才允许保留兼容测试，并写明兼容依据和删除条件（到期随兼容下线一并删测试）。未授权访问、服务动作白名单隔离等安全/权限否定断言属于有效边界测试，必须保留，不算墓碑。
- **一次性测试不塞进仓库源码**：迁移对照、跨进程哈希种子稳定性证明、特定本机环境原生探针、第三方包公开面核对（如 `botpy` 方法数）等一次性验证，放在仓库外临时目录（如 `/dev/shm`）运行并把结果记入任务记录，用完清理；不提交进 `tests/`，也不接入常规 pytest。`tests/` 只保留会被 pytest 收集的 `test_*.py`、`conftest.py` 以及被实际引用的支持模块。
- **测试文件不互相 import**：共享 fixture、payload/helper 和 pytest plugin 已迁入 `tests/support/`；`pytest_plugins` 只由根 `tests/conftest.py` 统一加载其中的 support plugin。`test_*.py` 不再互相 import，也不声明 `pytest_plugins`。删除任何测试文件不应影响其他测试文件。
- **默认容量数字与预算逻辑分开测**：生产默认上限用常量断言单独验一次；预算、淘汰与隔离逻辑用小容量构造参数（如 `operation_capacity=3`、`capacity=2`、`max_rows=8`）或 `monkeypatch` 提取出的模块容量常量测边界，禁止为了触发内联字面量上限往 SQLite 插入数万行（如 32,768 或 4,096 行）。文件路径一律用 pytest `tmp_path`，不手动 `tempfile.mkdtemp` 且不清理。
- **禁止用多秒真实 sleep 等待超时或后台清理**：mock 超时用 `asyncio.Event` 挂起并在测试结束释放、主动关闭连接模拟断流，或客户端短超时配合可控挂起实现；fixture 清理（如 `runner.cleanup()`）不能因 handler 里残留的 `asyncio.sleep(2)` 白等。实例与连接都在 `try/finally` 中关闭，模块属性修改交给 `monkeypatch` 自动恢复，不靠每次全表遍历过滤全局注册表代替隔离。
- **fixture 隔离按实例生命周期做**：`main.py` 的 `initialize()` 每次动态创建并注册 `OwnedAdapter`/`OwnedWebhookAdapter` 子类，`terminate()` 按实例清理，测试每次新建 `owner` 并用独立 `StarMetadata`/`plugin_scope` 初始化即可隔离；禁止每个用例从 `sys.modules` 清掉整个插件包重新 import 执行，也禁止整段测试 monkeypatch `builtins.__import__`。只检查类或注册表常量的测试不要为此跑完整插件 `owner.initialize()`。fixture 加载插件时须保证插件内部相对导入的 `v2` 子模块与测试直接 import 的顶级 `v2` 模块是同一批模块对象（`V2Client`、`ExtensionService` 等内部类只有一份），测试正常 `import` 这些内部类，不要通过 `sys.modules` 拼字符串动态找类。
- **Pyright / lint 与 pytest 分工**：显式方法与 `Protocol` 在 `pyrightconfig.json` 已覆盖的源码文件中用类型标注检查，不在 pytest 里做 `inspect.signature` 相等断言；`inspect.signature` 默认跟随 `@wraps` 设置的 `__wrapped__`，比对 `@wraps` 包装前后的签名是恒等式，证明不了转发参数正确。唯一允许的 `.pyi` AST 检查例外是 `contract/qq-extension/__init__.pyi` 的方法集合与默认值对齐检查；其他 `.pyi` 签名 AST 测试仍然禁止。动态 `setattr` 生成的方法（如 `NativeService`）要测 `_forward` 的真实参数绑定与转发行为。`logging`、`loguru`、`structlog` 导入限制交给 lint/静态检查，不在 pytest 里给自写的 AST 检查器写字符串输入自测用例。不得扩大 `tools/pyright-baseline.json`。
- **同步文档与门禁顺序**：删除、改名或重新归组测试文件时，在同一提交更新本文“回归分组”表和 `AGENTS.md` 相关表述（包括检入 lint 配置后同步 `AGENTS.md` 的 lint 配置说明）。门禁顺序保持：本地隔离测试 → 当前 SHA 远端 CI → 正式 Ruff / Pyright / 安全静态门禁 → 合并；合并须用户明确执行。

## CI 变更

修改传输、协议、存储 schema 或公共 API 时，同时更新 `.github/workflows/tests.yml`、迁移说明和对应回归组。测试通过不代表 QQ 账号具备某项官方权限；需要把“代码支持”和“账号授权”分开记录。
