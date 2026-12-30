# 设备断联转发隔离与误杀应用修复

## 基本信息

- 创建时间及时区：2026-12-30 14:29:00 +08:00
- 建档作者：wugui
- 参与者：wugui、Antigravity
- 最后更新时间：2026-12-30 14:29:00 +08:00
- 关联 Issue / 需求：无 Issue
- 相关分支：`fix/daemon-disconnect-routing-isolation`
- 关联 PR：`#193`
- 涉及模块：`watcherobot.runtime.daemon.connections`、`watcherobot.runtime.daemon.application`
- 类型：修复
- 任务状态：已完成
- 交付状态：已提交 PR #193，按评审意见补充丢帧日志与单测打磨

## 背景与目标

### 背景
现场日志（2026-12-30 12:03）显示，设备 WebSocket 心跳超时（`12:03:02.557`）后仅 `0.83s` 即重连成功，但正在运行的 Application 在 `12:03:04.787` 被 Daemon 以退出码 15（`SIGTERM`）终止并停留在 `ERROR` 状态。

### 根因
- `ExternalConnectionRegistry.send_to_role()` 直接 `await connection.websocket.send(frame)`，未捕获目标连接断开产生的 `ConnectionClosed` / `OSError`。
- 当设备断线瞬间 Application 正向设备发送帧时，设备侧抛出的 `ConnectionClosed` 冒泡至 `LocalWebSocketApplicationBridge._handle_connection()` 的 `except ConnectionClosed:`，被误判为 Application 本地通道断开，触发 2 秒宽限期后强杀应用进程树。
- 对称地，`bridge.send_to_application()` 未将 `ConnectionClosed` 转为 `ChannelNotConnectedError`，且 `ExternalWebSocketServer._handle_connection()` 未隔离转发异常。

### 目标与约束
- **不改变连接与路由架构**：保持 Desktop / Application / Daemon / Device 通道边界及内容无关路由原则不变。
- 彻底隔离下游转发异常与源连接生命周期；设备断联重连期间 Application 保持存活并自动恢复转发。
- 补充 `_on_channel_lost` / `_handle_channel_lost` 生命周期日志，消除无日志终止盲区。

## 实际变更

- `src/watcherobot/runtime/daemon/connections/registry.py`：`send_to_role()` 按目标连接捕获 `(ConnectionClosed, OSError)` 并跳过失效目标。
- `src/watcherobot/runtime/daemon/application/bridge.py`：`send_to_application()` 将 `(ConnectionClosed, OSError)` 映射为 `ChannelNotConnectedError`；`_handle_connection()` 隔离 `_on_frame` 转发异常。
- `src/watcherobot/runtime/daemon/connections/websocket_server.py`：隔离 `router.route_external()` 下游转发异常。
- `src/watcherobot/runtime/daemon/application/runtime.py`：在 `_handle_channel_lost()` 中记录通道丢失与宽限超时终止的生命周期日志。
- `tests/runtime/test_application_bridge.py`、`tests/runtime/test_daemon_runtime_routing.py`：新增 3 个 TDD 回归用例。

## TDD 与验证

### Red：修改前
- 运行新增 3 个用例（`test_local_bridge_survives_downstream_connection_closed_in_on_frame`、`test_local_bridge_send_to_application_maps_closed_socket_to_channel_not_connected`、`test_device_disconnect_during_application_send_keeps_application_alive_and_recovers`），全部复现失败（3 failed），实测应用子进程被误杀（`process_id` 变为 `None`）。

### Green：实现后
- 运行 6 个核心运行时与路由测试文件，53 passed（100%）。

### 实机与全量本地 CI 验证（2026-12-30 14:38 ~ 14:49 +08:00）
- **本地全量 CI**：
  - `python -m mypy src/watcherobot`：148 个源码文件 0 错误通过；
  - `python -m pytest tests/runtime/ tests/application/ tests/test_desktop_session.py tests/test_api.py tests/test_protocol.py`：**750 passed, 16 skipped, 0 failed**。
- **COM46 实机全链路验证**（修复版 SDK `0.1.21` + 修复版 COM46 `desktop-link` 固件 + 真实 `watcherobot app run .` CodeBuddy 具身搭档）：
  1. WS `transport.abort()` 强断设备连接：ESP32 0.41s 自动重连，托管应用存活（0 次退出码 15），`/daemon/devices` 恢复 `connected`，重连后重开/关闭 `audio_follow` 均正常；
  2. COM46 硬件复位模拟中途突然掉线：+6.59s 进入 `reconnecting`，+12.64s 自动重连恢复 `connected`，CodeBuddy 进程（PID `52696`）全程存活，重连前后两次真机 TTS 播报均 HTTP 200；
  3. 主动断开（`POST /api/device/disconnect`）→ `idle` → 机身展示新 6 位配对码（`815072`）→ `POST /api/pair` 1.01s 重配成功并恢复真机 TTS 播报，全程 0 次退出码 15 与 0 次 `Audio-follow -5` 报错。

## 配套提交关系

- 配套固件 PR：`orulink-ai/WatcheRobot_esp32#424`（分支 `fix/desktop-link-audio-follow-lifecycle`，修复 `desktop-link` 断联与界面切换时音频跟随未释放导致持续报 `-5`）。
