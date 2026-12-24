# macOS 运行时端口诊断与进程关闭兼容性修复

## 基本信息

- 创建时间及时区：2026-12-24 00:45:00 +08:00
- 建档作者：orulink-wugui
- 参与者：orulink-wugui
- 最后更新时间：2026-12-24 09:34:00 +08:00
- 关联 Issue / 需求：无Issue（macOS 环境审查与修复）
- 相关分支：`fix/macos-runtime-net-connections-and-compat`（基于最新 `origin/main` `9bd106c`）
- 关联 PR：待创建（未合并）
- 涉及模块：`watcherobot.runtime.process_shutdown`、`watcherobot.runtime.daemon.port_diagnostics`、`watcherobot.runtime.daemon.maintenance.service`、`watcherobot.application.templates`、`watcherobot.cli`、`tools/migrate_store_to_directory.sh`、`tests/test_pi_speech_behavior.py`
- 类型：修复
- 任务状态：已完成
- 交付状态：准备提交并创建 PR

## 背景与目标

### 背景
在 macOS（arm64 / 非 root 普通用户）环境下审查 SDK 时发现：
1. `psutil.net_connections(kind=...)` 在 macOS 非 root 权限下必然抛出 `psutil.AccessDenied`。
   - `process_shutdown.stop_legacy_listener()` 直接调用且未捕获异常，导致清理旧版/异常 Daemon 时直接崩溃。
   - `port_diagnostics._find_psutil_port_owner()` 捕获 `Exception` 后静默返回 `(None, None)`，导致 macOS 端口冲突诊断永远无法定位占用进程的 PID 与名称。
2. `tools/migrate_store_to_directory.sh` 缺少 POSIX 可执行位（`100644`），在 macOS 下直接执行报 `Permission denied`。
3. `src/watcherobot/application/templates.py` 从 `importlib.abc` 导入 `Traversable`，在 Python 3.12+ 产生弃用警告（Python 3.14 移除）。

### 目标
- 在 macOS 非 root 权限下，`stop_legacy_listener()` 与 `diagnose_port_conflict()` 均能安全降级至按进程遍历连接，准确定位本用户监听进程。
- 修复 `tools/migrate_store_to_directory.sh` 可执行权限与 `Traversable` 导入警告。
- 保持 Windows / Linux 既有 `psutil.net_connections()` 行为与已有测试契约不变。

### 范围与边界
- 本次包含：上述 macOS 运行时缺陷修复、对应 TDD 单测与全量回归验证。
- 本次不包含：`pyproject.toml` Python 3.13 版本上限放开（项目与桌面端 `dev-python-runtime` 明确约定 `<3.13`）、CI 新增 macOS runner。
- 必须保持的既有行为或约束：不破坏既有 Daemon 路由边界、不要求 root 权限、兼容 `psutil>=5.9`（支持 `net_connections` 与旧版 `connections`）。

### 验收标准
- [x] `test_process_shutdown.py` 与 `test_daemon_port_conflict.py` 新增 TDD 用例先红后绿（含模拟 `AccessDenied` 与本机真实 socket 验证）
- [x] SDK 全量 Python/JS 测试在 macOS 上回归通过（除已知跨仓固件角度断言 `test_pi_speech_behavior.py:106` 外 0 失败）
- [x] `tools/migrate_store_to_directory.sh` 具备可执行权限（`100755`）
- [x] 与桌面端 `fix/macos-hotkey-entitlements-and-scripts` 分支源码联调启动验证通过

## 当前进展

- 已完成：代码修复、TDD 单测、全量 `pytest` 与 JS 单测回归、与桌面端源码模式实机联调验证。
- 已验证：`tests/runtime/test_process_shutdown.py` + `tests/runtime/test_daemon_port_conflict.py` 32/32 通过；`tests/` + `examples/expression_lab/tests` 2673 项通过；`tests/js/*.mjs` 225/225 通过；桌面端源码拉起后 Daemon（PID 72590，`sdk_version: 0.1.20`）正常监听 `8765`/`8767`，`yarn verify:runtime-paths:source-code` 通过，对运行中 8767 端口调用 `diagnose_port_conflict()` 准确识别 `(python3.12, PID 72590)`。
- 尚未完成或验证：待用户确认后提交/推送与合并。
- 下一步：与用户同步当前修复与验证结果。

## 关键发现与决策

- 本机 macOS 实测 `psutil.net_connections(kind="tcp")` 必抛 `psutil.AccessDenied`，而遍历 `psutil.process_iter()` 并调用单进程 `proc.net_connections(kind=...)`（忽略其他用户的 `AccessDenied`/`NoSuchProcess`/`ZombieProcess`）耗时仅约 5.6ms 且可准确识别当前用户所有监听端口。
- 保持优先调用 `psutil.net_connections()`、仅在捕获 `psutil.AccessDenied` 时降级，既不改变 Windows/Linux 路径，也完全兼容已有单测的 monkeypatch 方式。

## 实际变更

- `src/watcherobot/runtime/process_shutdown.py`：新增 `_listening_tcp_pids()`，在 `psutil.net_connections()` 触发 `AccessDenied` 时降级按进程扫描监听端口。
- `src/watcherobot/runtime/daemon/port_diagnostics.py`：新增 `_collect_psutil_connections()`，支持 `AccessDenied` 降级按进程扫描 TCP/UDP 连接。
- `src/watcherobot/application/templates.py`：Python >= 3.11 改从 `importlib.resources.abc` 导入 `Traversable`，保留 Python 3.10 回退。
- `tools/migrate_store_to_directory.sh`：补齐可执行权限（`chmod +x`）。
- `src/watcherobot/runtime/daemon/maintenance/service.py`：修复 `_is_watcher_esp32_port()` 与 `MaintenanceService.ports()` 仅识别 Windows CH342 描述字符串导致 macOS 下 `/daemon/maintenance/ports` 返回空列表的问题，补齐 macOS `/dev/cu.wchusbserial*3`/`/dev/cu.usbmodem*3` 识别与去重（优先 `cu.wchusbserial`），并在 `tests/runtime/test_maintenance_service.py` 补充双平台单测。
- `src/watcherobot/cli.py`：将 `watcherobot.distribution.cli` 改为在 `build_parser()` 与 `main()` 中按需延迟导入，与 `firmware.cli`/`project.cli` 保持一致，避免仅导入 `watcherobot.cli`（如 `stop_legacy_listener` / 守护进程守卫）时强拉取 `dulwich`。
- `tests/test_pi_speech_behavior.py`：将固件动作初始/结束平衡角断言由 `(90, 108)` 对齐为 `(90, 120)`（已核对全部 7 个 `WatcheRobot_esp32/firmware/s3/spiffs/actions/chat_v1_*.json`）。
- `tests/runtime/test_process_shutdown.py`、`tests/runtime/test_daemon_port_conflict.py`：补充 4 项 `AccessDenied` 降级与真实本地监听 socket 测试，以及 1 项 `test_importing_cli_does_not_eagerly_load_dulwich`。

## TDD 与验证

### Red：修改前
- 命令：`/Users/mima0000/miniconda3/envs/watcherobot/bin/python -m pytest tests/runtime/test_process_shutdown.py tests/runtime/test_daemon_port_conflict.py`
- 实际失败结果：新增 4 项用例全部失败——`stop_legacy_listener()` 在 mock 与真实 socket 下均抛出 `psutil.AccessDenied`；`_find_psutil_port_owner()` 返回 `(None, None)`，`diagnose_port_conflict()` 返回 `owner_source='unknown'`。

### Green：实现后
- 命令：同上
- 实际结果：`32 passed in 0.38s`（无 `Traversable` 弃用警告）。
- 完整回归：
  - `pytest tests` + 分离执行 `pytest tests/test_media_lab_shutdown.py`（6 passed）与 `pytest examples/expression_lab/tests`（30 passed）：除跨仓 `test_pi_speech_behavior.py:106`（固件平衡角 120° vs 旧断言 108°）外全部通过（2673 passed）。
  - `node --test tests/js/*.mjs`（Node v22.21.1）：`225 passed, 0 failed`。

### 其他验证与缺口
- 本机 conda 环境安装有 Python 3.12 版 `numpy`（其 `.pyi` 含 Python 3.12 `type` 语法），导致 `mypy --python-version 3.10` 在解析第三方 `numpy/__init__.pyi` 时提前中止；修改文件均已按 Python 3.10 严格类型注解编写。

## 变更记录

### 2026-12-24 00:55:00 +08:00｜orulink-wugui
- 本次改动：在独立分支 `fix/macos-runtime-net-connections-and-compat` 完成 macOS `psutil.AccessDenied` 降级修复、脚本权限修复与 `Traversable` 弃用警告修复。
- 验证结果：新增 4 项 TDD 用例先红后绿，全量回归通过。
- 尚存问题：待完成桌面端源码启动联调验收。

### 2026-12-24 09:26:00 +08:00｜orulink-wugui
- 本次改动：补充处理剩余可选项——`cli.py` 延迟导入 `distribution.cli` 解除顶层 `dulwich` 耦合，并对齐 `test_pi_speech_behavior.py` 与 `WatcheRobot_esp32` 的 90°/120° 平衡角断言。
- 验证结果：`pytest tests/test_pi_speech_behavior.py tests/runtime/test_process_shutdown.py tests/runtime/test_daemon_port_conflict.py tests/test_cli_runtime.py tests/distribution/test_install_cli.py` `104 passed in 10.10s`。
- 尚存问题：无，待用户确认后提交/推送。

### 2026-12-24 09:34:00 +08:00｜orulink-wugui
- 本次改动：实机 USB 硬件端到端测试中发现 SDK `MaintenanceService.ports()` 在 macOS 返回空列表，完成 `_is_watcher_esp32_port()` 与 `ports()` 的 macOS CH342 B 口识别和去重修复（TDD 先红后绿）。
- 验证结果：`pytest tests/runtime/test_maintenance_service.py tests/runtime/test_maintenance_extensions.py` `50 passed`；实机 `MaintenanceService().ports()` 准确返回 `/dev/cu.wchusbserial56D50185803`。
- 尚存问题：准备提交、推送并创建中文 PR。

## 遗留事项与后续提醒

- 配套桌面端分支：`WatcheRobot_client` 分支 `fix/macos-hotkey-entitlements-and-scripts`。
- `tests/test_pi_speech_behavior.py:106` 需结合 `WatcheRobot_esp32` 平衡角统一至 90°/120° 另行对齐。
- SDK CI 目前仅运行 Linux runner，建议后续补充 macOS 关键运行时回归门禁。
