# Repository Guidelines

This file defines the shared contribution and review contract. Base requirements on tracked source, documentation, and CI. Keep workstation paths, private tooling, and personal agent settings outside this document.

## Project Structure & Module Organization

- `main.py` registers the AstrBot plugin; `v2/` implements the shared WebSocket/Webhook core.
- `v2/transport/`, `v2/messaging/`, `v2/media/`, and `v2/extensions/` separate connectivity, delivery, uploads, and interactions.
- `pages/control/` contains plain HTML, CSS, and JavaScript; `assets/` includes the platform icon and its license.
- `tests/` holds regression tests and host assembly helpers; `scripts/` contains the isolated runner.
- `_conf_schema.json` defines settings, `metadata.yaml` declares compatibility, and `docs/ONEBOT.md` documents network integration.
- `docs/qqbot-wiki-v2/` is the tracked QQ Bot API V2 mirror; start with `README.md`, and use `MIRROR_AUDIT.md` and `MANIFEST.json` for provenance and per-page metadata.

## Build, Test, and Development Commands

Use Python 3.12+ and AstrBot 4.30.4+. Load the plugin from AstrBot's `data/plugins/` through WebUI. No separate build step is required.

Follow `.github/workflows/tests.yml` for the pinned AstrBot revision and dependencies. Tests require Linux, bubblewrap, and Node 24. From the repository root, point the runner at a temporary host checkout under `/dev/shm` and the shared Python environment. Adjust the example paths as needed and set `NODE_BIN` if Node 24 is not on PATH:

```bash
TMPDIR=/dev/shm \
ASTRBOT_SOURCE=/dev/shm/astrbot-host \
PYTHON_ENV=/root/work/.venv \
bash scripts/test-isolated.sh -q
```

Append `-k reply` to select reply-related tests. Plugin runtime dependencies are listed in `requirements.txt`.

Pyright incremental type check runs in `.github/workflows/pyright.yml`. Locally, with `pyright==1.1.411` and `astrbot==4.30.4` installed alongside `requirements.txt`, run `python tools/check_pyright.py` and fix any errors outside `tools/pyright-baseline.json` instead of expanding the baseline.

Release: pushing a new `version` in `metadata.yaml` to `master` triggers `.github/workflows/release.yml`, which requires a non-empty `## <version>` section in `CHANGELOG.md`, runs `tests.yml` as the pre-release gate, then tags the commit and publishes the plugin ZIP.

## Coding Style & Naming Conventions

Use four-space Python indentation, `snake_case` functions/modules, `PascalCase` classes, and uppercase constants. Preserve async I/O patterns and relative imports. JavaScript uses two-space indentation and camelCase. Follow surrounding formatting.

The root `ruff.toml` keeps Ruff's default rules and adds `TID251` to ban `logging`, `loguru`, and `structlog` imports. Only `tests/**` is exempt from `TID251`. Production code must import the logger from AstrBot (normally `from astrbot.api import logger`).

## Testing Guidelines

Use pytest/pytest-asyncio, `test_*.py` files, and `test_<behavior>` functions. Page tests invoke Node. Always use the isolated runner; tests reject execution outside its sandbox. Cover changed behavior with temporary stores and local upstream fixtures. No numeric coverage threshold is configured.

Do not add tests for documentation mirrors; behavior tests must not depend on documentation paths, source labels, or contents.

Test scope and hygiene rules:

- Assert observable behavior, wire payloads, and persisted ledger/store state. Never read production source files to assert substrings or `str.index` call-order offsets, and do not grep built `pages/control/index.html` strings or `.vue`/`.css` source snippets to claim layout or policy behavior (CI already enforces build freshness with `git diff --exit-code -- pages/control/index.html`).
- When a feature, API, field, module, or legacy behavior is deprecated and retired or removed, remove its tests in the same change. Do not keep tombstone tests (`not hasattr`, `ModuleNotFoundError` for deleted modules) or dead manual scripts that pytest neither collects nor imports. Keep tests only for explicitly supported compatibility windows, stating the compatibility contract and removal condition. Negative assertions for security and authorization boundaries (unauthorized callers, service method allowlists) are not tombstones and must stay.
- One-off checks (migration parity, cross-process hash-seed proofs, host-native probes, third-party package surface checks such as `botpy`) run in a temporary location outside `tests/` (for example `/dev/shm`), with results recorded in the task record, and are cleaned up afterward. Do not commit them to `tests/` or wire them into regular pytest. `tests/` contains only collected `test_*.py` modules, `conftest.py`, and support modules actually imported by them.
- Shared fixtures, payload/helper functions, and pytest plugins live in `tests/support/`; the root `tests/conftest.py` is the only place that loads support plugins. `test_*.py` files must not import each other or declare `pytest_plugins`.
- Test budget and eviction logic with small injected or monkeypatched capacities instead of inserting full production quotas (such as 32,768 or 4,096 rows); assert the production default constant itself separately once. Use `tmp_path` for files and `monkeypatch` for module attributes; never use multi-second real `sleep` calls in mocks or fixture teardown to wait for background work.
- Delegate Protocol/type conformance to Pyright (declared in `pyrightconfig.json`-included files) and import policy to lint/static checks. Do not assert `inspect.signature` equality on `@wraps` wrappers (it follows `__wrapped__` and proves nothing about forwarding). The only `.pyi` AST test exception is the controlled `contract/qq-extension/__init__.pyi` method-set/default-value alignment check; all other `.pyi` AST signature tests remain forbidden. Never write pytest cases testing an AST/lint checker’s own parsing behavior. Never expand `tools/pyright-baseline.json`.
- Keep test isolation at instance scope: create a fresh `owner`/`StarMetadata`/`plugin_scope` per test and close it in `try/finally`. Do not purge `sys.modules` and re-import the whole plugin package for every test, or monkeypatch `builtins.__import__` for whole tests. State-only test checks (plugin classes, tool registry boundaries) should not boot a full plugin `initialize()` when a direct attribute/registry assertion suffices.
- Update `docs/development/testing.md` (regression groups and constraints) in the same change whenever tests are deleted, renamed, or regrouped, or when lint configuration becomes checked in (`AGENTS.md` also states whether lint config is tracked).

## Review Requirements

Report actionable defects with a trigger, impact, and file/line evidence. Check host compatibility, instance isolation, string IDs, and delivery persistence. Unknown send outcomes must not be automatically replayed. Assess existing contracts and error boundaries before requesting defensive code; distinguish verified defects from assumptions.

## Commit & Pull Request Guidelines

Use concise messages; history includes `fix:` and `style:` prefixes. Describe final behavior, link relevant issues, and report validation commands/results or untested gaps. Include screenshots for page changes. Update configuration and protocol documentation when affected.

## Configuration & Data

Keep credentials and runtime databases out of version control. Preserve configuration compatibility and existing delivery ledgers. Retain asset attribution and licenses.
