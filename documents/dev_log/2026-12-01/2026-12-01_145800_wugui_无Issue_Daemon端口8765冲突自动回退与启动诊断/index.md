# Daemon 端口 8765 冲突自动回退与启动诊断

## 基本信息

- 创建时间及时区：2026-12-01 14:58:00 UTC+8
- 建档作者：wugui
- 参与者：wugui
- 最后更新时间：2026-12-01 15:32:00 UTC+8
- 关联 Issue / 需求：无Issue（Watcher Desktop 应用广场提示「应用运行状态暂不可用」P0 问题单）
- 相关分支：`fix/daemon-port-conflict-fallback`（基于 `main` `420075b`）
- 关联 PR：提交后补充
- 涉及模块：`watcherobot.runtime.daemon`（`port_diagnostics`、`connections.websocket_server`、`runtime`、`__main__`、`control.rest`、`pairing.udp`、`preview.udp`）、`watcherobot.runtime.manager`
- 类型：修复
- 任务状态：已完成（准备提交与合入）
- 交付状态：本地全量 CI 已通过，待创建 PR 并合并

## 背景与目标

### 背景
Windows 用户安装罗技 Logi Options+（`LogiPluginService.exe`）后，该程序通过 Windows HTTP.sys 注册 `http://localhost:8765/` 并将 `8765` 加入 TCP 排除段。`watcher-runtime` 启动时绑定 `0.0.0.0:8765` 触发 `PermissionError (WinError 10013)` 直接退出，且 `manager.py` 将异常吞成 `"Runtime launcher exited before readiness; see runtime.log"`，导致应用广场持续不可用且无法定位占用进程。

### 目标
1. 默认外部业务端口 `8765` 遇到 `WSAEACCES (10013)` / `WSAEADDRINUSE (10048)` / `EADDRINUSE` 时自动回退到备用端口池（`18765..18775` 及 OS 临时端口兜底），同时保留显式通过 `WATCHER_RUNTIME_EXTERNAL_PORT` 或 `--strict-external-port` 锁定端口时的严格绑定语义。
2. 对全部 4 个 Daemon 端口（`8765`、`8767`、`37021`、`37022`）提供统一的端口冲突诊断，识别 `10013` / `10048`，并通过 `psutil`、Windows `netsh http show servicestate` 与 `netsh interface ipv4 show excludedportrange` 解析占用进程名与 PID（如 `LogiPluginService.exe`）。
3. 将结构化启动失败信息（按 `launch_id` 关联）写入 `<state_root>/last-startup-error.json` 并由 `manager.py` 透传给桌面端，不再丢失根因。

### 范围与边界
- 本次包含：SDK Daemon 端口冲突回退、四端口冲突诊断、结构化启动错误透传及对应单元测试。
- 本次不包含：修改 ESP32 固件（已核实固件 `lan_pairing` 原生支持 1..65535 任意 `websocket_port`）、修改 Daemon 业务帧内容无关路由。
- 必须保持的既有行为或约束：
  - 未冲突机器默认继续优先绑定 `8765`；
  - `runtime_metadata()["external_url"]`、配对 `pair.request` / `link.reunite.request` 与 `runtime-state.json` 保持反映真实 `bound_port`；
  - 既有 `ensure_command` 启动与回滚语义不被破坏。

### 验收标准
- [x] `8765` 被占用（10013 或 10048）时，默认启动自动回退至可用备用端口并记录原端口冲突及占用方日志。
- [x] 显式锁定 `external_port` 或所有候选端口均冲突，或 `8767`/`37021`/`37022` 冲突时，抛出携带结构化冲突信息的错误并写入 `last-startup-error.json`。
- [x] `parse_netsh_http_servicestate` 支持中/英文 Windows 输出，能准确识别 `LogiPluginService.exe` 等 HTTP.sys 注册进程。
- [x] `manager.ensure_command` 在子进程提前退出时读取匹配 `launch_id` 的结构化错误并输出带机器可读标记的错误消息。
- [x] 相关 pytest 单测与回归测试全部通过。

## 当前进展

- 已完成：核心模块 `port_diagnostics.py`、四端口冲突诊断、默认 `8765` 自动回退、`last-startup-error.json` 透传与全量 runtime + CLI 回归测试。
- 已验证：新增 9 项 TDD 用例 + 全量 `tests/runtime` 与 `tests/test_cli_runtime.py` 全部通过。
- 尚未完成或验证：等待用户确认是否提交、推送与发版/重打桌面 bundled runtime。
- 下一步：按用户指示决定提交与 PR 创建。

## 关键发现与决策

1. **无需改动 ESP32 固件**：核实 `WatcheRobot_esp32` 的 `lan_pairing_contract.c` 与 `lan_pairing_session.c` 已支持 `1..65535` 任意 `websocket_port`，且 SDK `runtime.py` 所有配对/重连路径均已使用 `self.external_server.bound_port`。
2. **默认 `8765` 优先 + 冲突回退策略**：未冲突时保持 `8765` 兼容既有工具与文档；冲突时按 `18765..18775 -> 0` 回退；显式设置 `WATCHER_RUNTIME_EXTERNAL_PORT`、指定非默认端口或开启 `--strict-external-port` 时严格绑定不漂移。
3. **修复 `DaemonControlServer` (8767) 端口冲突引发 `SystemExit` 击穿 asyncio 事件循环的问题**：TDD 验证中发现 `uvicorn.Server.serve()` 在绑定失败时会抛出 `SystemExit(1)`（`BaseException`），直接中断 asyncio runner；改为在 `_run_server()` 中捕获并转换为 `RuntimePortConflictError`（`RuntimeError` 子类），确保前置端口正常释放并记录结构化错误。

## 实际变更

- 新增 [port_diagnostics.py](../../../../src/watcherobot/runtime/daemon/port_diagnostics.py)：`classify_port_bind_error`、`parse_netsh_http_servicestate`（中英文兼容）、`parse_netsh_excluded_port_ranges`、`diagnose_port_conflict`、`RuntimePortConflictError`、`write_startup_error`/`read_startup_error`/`clear_startup_error`、`format_runtime_error_marker`。
- 更新 [websocket_server.py](../../../../src/watcherobot/runtime/daemon/connections/websocket_server.py)：支持 `fallback_ports` 自动回退、冲突日志记录与全部失败时抛出 `RuntimePortConflictError`。
- 更新 [rest.py](../../../../src/watcherobot/runtime/daemon/control/rest.py)：通过 `_run_server` 捕获 `uvicorn` 启动期 `SystemExit` / 端口绑定冲突并转换为 `RuntimePortConflictError`。
- 更新 [udp.py](../../../../src/watcherobot/runtime/daemon/pairing/udp.py) 与 [udp_service.py](../../../../src/watcherobot/runtime/daemon/preview/udp_service.py)：`37021` / `37022` 端口冲突统一包装为 `RuntimePortConflictError`。
- 更新 [runtime.py](../../../../src/watcherobot/runtime/daemon/runtime.py) 与 [__main__.py](../../../../src/watcherobot/runtime/daemon/__main__.py)：新增 `external_port_fallback` / `--strict-external-port`，默认 `8765` 启用候选端口回退；启动失败写入 `last-startup-error.json`，成功则清理。
- 更新 [manager.py](../../../../src/watcherobot/runtime/manager.py)：子进程未就绪即退出时读取匹配 `launch_id` 的 `last-startup-error.json`，透传 `WATCHER_RUNTIME_ERROR:port_conflict:{...}` 结构化错误。
- 新增 [test_daemon_port_conflict.py](../../../../tests/runtime/test_daemon_port_conflict.py)。

## TDD 与验证

### Red：修改前
- 测试方式：`pytest tests/runtime/test_daemon_port_conflict.py -q`（Python 3.12.10 + pytest 9.2.0）
- 实际失败结果：`ModuleNotFoundError: No module named 'watcherobot.runtime.daemon.port_diagnostics'`；首次实现后 `test_daemon_control_server_converts_uvicorn_system_exit_to_port_conflict` 捕获到 `SystemExit(1)` 击穿 asyncio 事件循环的问题。

### Green：实现后
- 定向验证：`pytest tests/runtime/test_daemon_port_conflict.py tests/runtime/test_daemon_entrypoint.py tests/runtime/test_runtime_manager.py tests/runtime/test_external_websocket_routing.py tests/runtime/test_daemon_runtime_routing.py -q` -> 72 passed, 1 skipped, 0 failed。
- 本地全量 CI：
  - `python -m mypy src/watcherobot` -> `Success: no issues found in 146 source files`
  - `python -m pytest -q`（全量套件）-> 全部通过（exit code 0）
  - `python -m pytest examples/expression_lab/tests -q` -> 30 passed, 0 failed
  - `node --test tests/js/*.mjs` -> 225 passed, 0 failed
  - BLE fake backend 合约导入校验通过

### Refactor：重构与自审后
- 代码审查优化 `parse_netsh_http_servicestate`：按 `URL group ID` 分组解析，避免同一请求队列下多 URL 组串用控制进程信息，并补充多组单测；
- 优化 `ExternalWebSocketServer.start()`：仅在主端口冲突或候选耗尽时执行 `diagnose_port_conflict`，避免回退过程中重复调用 `netsh`；
- 优化 `pairing/udp.py` 类型收窄（`isinstance(exc, OSError)`），移除 `# type: ignore[assignment]`；`write_startup_error` 临时文件名带上 PID。

## 变更记录

### 2026-12-01 15:14:00 UTC+8｜wugui
- 本次改动：完成 SDK 侧端口 8765 自动回退、四端口冲突诊断、HTTP.sys 解析及结构化启动错误透传实现与 TDD 测试。
- 修改原因及决策变化：新增 `_run_server` 包装 `uvicorn.Server.serve()`，防止 `SystemExit(1)` 绕过异常清理。
- 验证结果：全量 `tests/runtime` 与 `tests/test_cli_runtime.py` 通过（0 failed）。
- 相关材料：配套 `WatcheRobot_client` 分支 `fix/daemon-port-conflict-fallback`。
- 尚存问题：待用户确认后提交并同步构建桌面端 bundled runtime。

### 2026-12-01 15:32:00 UTC+8｜wugui
- 本次改动：完成合入前代码审查优化（多 URL 组解析、减少回退期 `netsh` 调用、去 `type: ignore`、PID 隔离临时文件）与本地全量 CI 验证。
- 修改原因及决策变化：按用户要求审查修改、本地跑全量 CI 并提交中文 PR。
- 验证结果：`mypy` 146/146 0 错误、全量 `pytest` 0 失败、`examples/expression_lab/tests` 30/30、`tests/js/*.mjs` 225/225 全部通过。
- 相关材料：配套 `WatcheRobot_client` 分支 `fix/daemon-port-conflict-fallback`。
- 尚存问题：待推送、创建中文 PR、等待远端 CI 通过后合并。

后续[macOS 局域网端口冲突](../../2026-12-20/2026-12-20_082100_Mr-KID-github_无Issue_macOS局域网端口冲突/index.md)补充处理指定网卡和通配监听并存导致未触发回退的情况。
