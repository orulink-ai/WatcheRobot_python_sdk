# 修复 Windows 下 UDP `SIO_UDP_CONNRESET` 导致的配对收包永久失聪

## 基本信息

- 创建时间及时区：2026-11-29 15:54:00 +08:00
- 建档作者：KID
- 参与者：KID
- 最后更新时间：2026-11-29 17:14:00 +08:00
- 关联 Issue / 需求：无Issue
- 相关分支：`main`（基线 `758a9a0`）
- 涉及模块：`watcherobot.runtime.daemon.udp_socket`、`watcherobot.runtime.daemon.pairing.udp`、`watcherobot.runtime.daemon.preview.udp_service`
- 类型：修复
- 任务状态：已完成
- 交付状态：已验证，准备提交并推送至 `main`

## 背景与目标

### 背景
Windows 实机联调（CN 桌面端 Daemon ↔ ESP32-S3）发现设备一直无法通过局域网账号配对上线，Daemon 日志持续出现 `4410 pairing_session_required`，同时 `runtime.log` 出现大量：
`Pairing UDP channel error interface=以太网 local=192.168.1.149 error=[WinError 10054] 远程主机强迫关闭了一个现有的连接。`

根因定位：
1. Windows Winsock 默认对 UDP socket 启用 `SIO_UDP_CONNRESET`，任一局域网对端返回 ICMP Port Unreachable 后，后续 `WSARecvFrom` 会直接抛出 `ConnectionResetError(10054)`。
2. CPython 3.12 `ProactorEventLoop._ProactorDatagramTransport._loop_reading()`（`asyncio/windows_events.py`）对同步 `WSARecvFrom` 仅捕获 `BrokenPipeError`，遇到同步 `ConnectionResetError(10054)` 会中止继续投递读请求（`_read_fut = None`），使 `192.168.1.149:37021` 进入永久“只发不收”的失聪状态。
3. Python 3.12 `socket` 模块未暴露 `socket.SIO_UDP_CONNRESET` 常量，必须通过 `ws2_32.WSAIoctl(..., 0x9800000C, DWORD(0))` 在绑定前显式关闭。
4. 预览通道 `FaceTrackingUdpPreviewService`（UDP 37022）同样使用 `create_datagram_endpoint`，存在同源风险。

### 目标
- 在 Windows 上为 Daemon 所有 UDP 端点统一关闭 `SIO_UDP_CONNRESET`，防止 ICMP Port Unreachable 终止 `ProactorEventLoop` 收包循环。
- 为 `PairingUdpChannel` 增加健康态跟踪（`is_healthy`），`error_received()` 触发后 `PairingUdpService.refresh_channels()` 能自动关闭并重建异常通道。
- 保持 macOS / Linux 行为不变，不改变 Daemon 业务路由边界。

### 验收标准
- [x] `create_udp_socket()` 在 Windows 上成功执行 `WSAIoctl(SIO_UDP_CONNRESET, 0)`，触发 ICMP Port Unreachable 后 `ProactorEventLoop` 仍可继续接收后续 UDP 报文。
- [x] `PairingUdpChannel` 与 `FaceTrackingUdpPreviewService` 均接入该能力。
- [x] `PairingUdpChannel.error_received()` 将通道标记为不健康，`refresh_channels()` 自动重建。
- [x] `tests/runtime` 全量回归通过，且 Windows 真机实测 CN Daemon 与 ESP32 零 `WinError 10054`、零 `4410` 自动建链。

## 实际变更

- 新增 `src/watcherobot/runtime/daemon/udp_socket.py`：提供 `disable_windows_udp_connreset(sock)`（Windows 下通过 `ctypes` 调用 `ws2_32.WSAIoctl` 关闭 `SIO_UDP_CONNRESET = 0x9800000C`，非 Windows 为 no-op）及 `create_udp_socket(local_addr, *, allow_broadcast=False)`。
- 修改 `src/watcherobot/runtime/daemon/pairing/udp.py`：`PairingUdpChannel.open()` 通过 `create_udp_socket(..., allow_broadcast=True)` 创建并传入 `sock=`；新增 `is_healthy` 与 `_receive_failed` 状态；`PairingUdpService.refresh_channels()` 检测并重建不健康通道。
- 修改 `src/watcherobot/runtime/daemon/preview/udp_service.py`：`FaceTrackingUdpPreviewService.start()` 通过 `create_udp_socket((self._host, self._port))` 创建并传入 `sock=`。
- 新增测试：`tests/runtime/test_pairing_udp_interfaces.py`（4 项新增用例）、`tests/runtime/test_face_tracking_udp_service.py`（1 项新增用例）。

## TDD 与验证

### Red：修改前
- 实机复现及独立 `ProactorEventLoop` 复现脚本证实：未调用 `WSAIoctl(0x9800000C, 0)` 时，向未监听端口发包触发 ICMP Port Unreachable 后，`ProactorEventLoop` 同步抛出 `ConnectionResetError(10054)` 并令 `_read_fut = None`，后续合法 UDP 报文完全无法到达。

### Green：实现后
- 执行命令：`WatcheRobot_python_sdk\.venv\Scripts\python.exe -m pytest tests\runtime -q`
- 结果：全部通过（exit code 0），覆盖 `test_pairing_udp_channel_keeps_receiving_after_icmp_port_unreachable`、`test_udp_service_reopens_channel_when_existing_channel_becomes_unhealthy`、`test_create_udp_socket_suppresses_sync_winerror_10054_before_proactor_recvfrom`、`test_pairing_udp_channel_error_received_marks_channel_unhealthy` 与 `test_udp_preview_service_keeps_receiving_after_icmp_port_unreachable`。

### 实机端到端验证
- 重启 Windows CN 桌面端 Daemon 加载本地源码后：
  - `runtime.log` 零新增 `WinError 10054` 或 `Pairing UDP channel error`；
  - 设备 `WR-0A38-F19A-23AE-F45B`（`192.168.1.102`）与换绑后的 `WR-62B6-DB01-86E8-5D3F`（`192.168.1.171`）均自动通过 UDP 37021 握手并建立 WebSocket 会话（`/daemon/devices` 为 `online: true`，零 `4410`）。

## 配套子仓库变更

- `WatcheRobot_esp32`：`ai_chat_account_link.c` 收到 `sys.nack`（401）主动释放配对会话，消除 1.5s 过期代次重连风暴。
- `WatcheRobot_client`：修复桌面端刷新入口与 Daemon 残留旧账号连接的清理逻辑。

## 变更记录

### 2026-11-29 17:14:00 +08:00｜KID
- 本次改动：完成 Windows UDP `SIO_UDP_CONNRESET` 修复、`PairingUdpChannel` 健康自愈、对应单测及实机两台机器人建链/换绑验证；更新交付状态准备提交推送至 `main`。
- 验证结果：`tests/runtime` 全绿，Windows 实机零 `WinError 10054`、零 `4410`。
- 尚存问题：无。
