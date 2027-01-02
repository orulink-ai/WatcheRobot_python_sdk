# 应用安装 UV 缓存隔离、停止中状态与设备退出通知支持

## 基本信息

- 创建时间及时区：2027-01-02 19:46:00 +08:00
- 建档作者：KID
- 参与者：KID、Antigravity
- 最后更新时间：2027-01-02 20:40:00 +08:00
- 关联 Issue / 需求：无Issue（真机安装应用报 `internal_error`、停止应用期间缺少 `stopping` 状态、应用停止/退出后 ESP32 停留在旧表情未回退等待页）
- 相关分支：`fix/app-install-uv-cache-and-lifecycle-sync`（合并目标：`main`）
- 关联 PR：待创建
- 涉及模块：
  - `src/watcherobot/distribution/install.py`
  - `src/watcherobot/runtime/daemon/application/session.py`
  - `src/watcherobot/runtime/daemon/application/runtime.py`
  - `src/watcherobot/runtime/daemon/runtime.py`
  - `tests/distribution/test_install.py`
  - `tests/runtime/test_application_runtime.py`
  - `tests/runtime/test_daemon_runtime_routing.py`
  - `tests/test_silky_expression_and_face_tracking.py`
- 类型：修复
- 任务状态：已完成
- 交付状态：本地 CI 通过，准备提交并合入 `main`

## 背景与目标

### 背景
1. `SystemApplicationEnvironmentRunner.run` 未隔离 `UV_CACHE_DIR`，在 Windows 宿主全局 `%LOCALAPPDATA%\uv\cache\.lock` 被占用或拒绝访问（`os error 5`）时，`uv venv` 直接退出码 2 导致应用安装失败报 `internal_error`（本次复现对象：`com.orulink.watcherobot_mcp_bridge`）。
2. `ApplicationState` 枚举缺少 `STOPPING`，在 `ApplicationRuntimeManager.stop()` 最多 3 秒优雅关闭等待期间，`/daemon/status` 持续返回 `state: "running"`，导致桌面端和 CLI 无法观察到真实的停止中状态。
3. 桌面应用停止或异常退出时，ESP32 与 Daemon 的 WebSocket 传输不断开，但设备端不知道当前 Application 已结束，导致屏幕停留在上一个应用的表情/画面而不会自动清理并回到“等待应用连接”页面。

### 目标
1. 安装应用创建环境时默认将 `UV_CACHE_DIR` 隔离至 `<store_root>/cache/uv`（保留显式传入覆盖，自动创建目录），并剥离宿主泄漏的 `UV_CACHE_DIR`。
2. 为 `ApplicationState` 增加 `STOPPING = "stopping"`，在 `stop()` 置 `self._closing = True` 时设置 `self.last_state = ApplicationState.STOPPING`，结束后恢复为 `ENDED`。
3. 严格遵守 `AGENTS.md` 中 Daemon 业务帧内容无关约束：不伪造/解析任何 `ctrl.*` 业务帧，而是在 `ApplicationRuntimeManager` 进程监督终态（`stop()` / `_finalize_exited_process()` / `_abort_for_error()`）触发系统层生命周期回调 `on_run_ended`，由 `DaemonRuntime._notify_device_application_ended` 向 `ExternalClientRole.DEVICE` 推送系统通知 `sys.application.state`（`state: "ended" | "error"`、`app_id`、`reason`）。

### 范围与边界
- 本次包含：SDK 安装器 `UV_CACHE_DIR` 隔离、Daemon 应用生命周期 `STOPPING` 状态、`sys.application.state` 系统层设备通知及对应 pytest 测试。
- 本次不包含：`RawFrameRouter` 业务帧路由变更（业务路由保持完全内容无关）；旧版 ESP32 固件会安全忽略未知 `sys.*` 帧，向后兼容。
- 配套变更：
  - 桌面客户端仓库 `WatcheRobot_client`：应用启停即时反馈、防重入、非 2xx 错误校验、状态刷新合并与 Rust 侧 `UV_CACHE_DIR` 隔离（档案见 `WatcheRobot_client/documents/dev_log/2027-01-02/2027-01-02_194600_KID_无Issue_应用启停反馈与轮询卡顿及安装缓存隔离修复/index.md`）。
  - 嵌入式固件仓库 `WatcheRobot_esp32`：`desktop-link` 接收 `sys.application.state` 终态通知，在主控任务清理应用残留资源并恢复连接等待页（档案见 `WatcheRobot_esp32/documents/dev_log/2027-01-02/2027-01-02_204000_KID_无Issue_桌面应用停止后恢复连接等待页/index.md`）。

### 验收标准
- [x] `tests/distribution/test_install.py` 覆盖 `UV_CACHE_DIR` 隔离至 `store_root/cache/uv` 且不继承宿主 `UV_CACHE_DIR`（Red → Green）。
- [x] `tests/runtime/test_application_runtime.py` 覆盖 `stop()` 优雅等待期间 `manager.last_state is ApplicationState.STOPPING`，结束后变为 `ApplicationState.ENDED`（Red → Green）。
- [x] `tests/runtime/test_daemon_runtime_routing.py` 覆盖手动停止、进程正常退出与进程异常退出时向设备推送 `sys.application.state`，且保持停止后 `Desktop <-> Daemon <-> Device` 透明转发不受影响（Red → Green）。
- [x] 本地 CI pytest 125 项全部通过。

## 实际变更

1. `src/watcherobot/distribution/install.py`
   - `_StorePaths` 增加 `uv_cache` 属性（`store_root/cache/uv`），`_create_environment` 传入 `uv_cache_dir`。
   - `SystemApplicationEnvironmentRunner.run` 剥离宿主环境泄漏的 `UV_CACHE_DIR`，缺省使用临时隔离目录并自动创建目录。
2. `src/watcherobot/runtime/daemon/application/session.py`
   - 为 `ApplicationState` 新增 `STOPPING = "stopping"`。
3. `src/watcherobot/runtime/daemon/application/runtime.py`
   - `ApplicationRuntimeManager` 新增可选回调 `on_run_ended` 及最佳努力辅助方法 `_notify_run_ended`（0.5s 超时 + 异常保护，不阻塞监督状态转换）。
   - `stop()` 置 `self._closing = True` 后立即切换 `self.last_state = ApplicationState.STOPPING`，结束时通知 `state=ENDED, reason="application_stopped"`。
   - `_finalize_exited_process()` 与 `_abort_for_error()` 在 `_operation_lock` 内以终态触发一次通知，避免重复推送。
4. `src/watcherobot/runtime/daemon/runtime.py`
   - 接入 `on_run_ended=self._notify_device_application_ended`，仅在终态（`ENDED` / `ERROR`）向 `ExternalClientRole.DEVICE` 发送 `{"type":"sys.application.state","code":0,"data":{"state":...,"app_id":...,"reason":...}}`。
5. 测试更新：
   - `tests/distribution/test_install.py`：新增 `test_install_isolates_uv_cache_inside_store_root`。
   - `tests/runtime/test_application_runtime.py`：新增 `test_runtime_reports_stopping_state_while_waiting_for_shutdown`。
   - `tests/runtime/test_daemon_runtime_routing.py`：新增 `test_stopping_application_notifies_connected_device_and_keeps_desktop_transparent`、`test_exiting_application_notifies_connected_device_on_clean_and_error_exit`，并更新 `test_active_application_owns_routing_then_desktop_control_recovers`。
   - `tests/test_silky_expression_and_face_tracking.py`：断言 `stop_application()` 后设备收到 `sys.application.state`。

## TDD 与验证

### Red：修改前
- `test_install_isolates_uv_cache_inside_store_root`：失败（未传入隔离 `UV_CACHE_DIR` 且继承宿主环境变量）。
- `test_runtime_reports_stopping_state_while_waiting_for_shutdown`：失败（`ApplicationState` 无 `STOPPING`，停止等待期间状态停留在 `RUNNING`）。
- `test_stopping_application_notifies_connected_device_and_keeps_desktop_transparent` 与 `test_exiting_application_notifies_connected_device_on_clean_and_error_exit`：按预期超时失败（设备未收到 `sys.application.state`）。
- 实机复现：直接运行内置 `uv.exe --no-config --no-python-downloads venv` 复现 `EXIT=2`（`%LOCALAPPDATA%\uv\cache\.lock: os error 5`）；指定独立 `UV_CACHE_DIR` 后同命令 `EXIT=0`。

### Green：实现后
- 本地 CI 全量回归：`.\.venv\Scripts\python.exe -m pytest -q --tb=short tests/distribution/test_install.py tests/runtime/test_application_runtime.py tests/runtime/test_application_session.py tests/runtime/test_daemon_runtime_routing.py tests/test_silky_expression_and_face_tracking.py` → **125 passed, 0 failed**。

## 变更记录

- 2027-01-02 20:01 +08:00｜KID / Antigravity｜完成 `UV_CACHE_DIR` 隔离与 `ApplicationState.STOPPING` 实现并通过 65 项 pytest 验证。
- 2027-01-02 20:40 +08:00｜KID / Antigravity｜补充 `sys.application.state` 设备退出系统通知与路由回归测试，本地 CI 125 项全部通过，准备创建分支并合入 `main`。
