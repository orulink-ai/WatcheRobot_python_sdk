# Daemon 设备异常断线检测

2026-12-18 21:06 wugui · 无 Issue · 已验证

设备切换模式后桌面可能约一分钟才离线。AI Chat 独立账户连接未通知退出，WebSocket 默认保活还会等待关闭握手。保留 firmware_mode、业务路由和断线恢复策略。ESP32 与 Python SDK 配套分支 codex/device-disconnect-latency。

## 调查与设计

- 21:10 wugui · 桌面轮询约 1 秒。设备突然掉线后，旧 WebSocket 默认探测间隔、超时和关闭握手合计可达约 50 秒。设备进入 reconnecting 时已对外显示离线，保留 30 秒恢复窗口。
- 21:13 wugui · 仅硬件握手成功后启动探测任务，间隔 3 秒，发送和等待 Pong 共用 5 秒期限。超时中止该传输，复用注册表移除、清空 firmware_mode 和断线监听。关闭时取消并回收任务。保留 Desktop 保活、应用通道与原生 sys.device.session.end。
- 配套 WatcheRobot_esp32 的 codex/device-disconnect-latency 在正常切换时主动通知退出。双方可独立升级。

## 测试与审查

- 先运行 tests/runtime/test_external_websocket_routing.py 的静默硬件用例，未实现探测时失败。实现后该文件 10 项通过。暂停 Desktop 接收不触发设备清理，健康设备持续应答，硬件停止读取时能触发断线并继续使用 Desktop。真实参数回环实测 7.00 秒。
- 21:18 wugui · 当前测试依赖未安装 pytest-asyncio，原 firmware_mode 用例改用项目已有 asyncio.run 方式。Windows 以 PYTHONUTF8=1 复测中文语音子进程。与 ESP32 同目录执行时，旧 Pi 动作资源合同检查期望 108°，当前固件为 120°。本次未修改动作资源与断言。
- 21:22 wugui · 实机国内测试版，Application 未选择。通过 USB 让设备停留在下载模式，轮询设备管理接口，6.28 秒进入 reconnecting 且 online=false，日志匹配 Device WebSocket ping timeout。复位起算 49.30 秒恢复 connected。该时间包括原有重新发现策略，未修改重连周期。无业务层探测帧。
- 21:27 wugui · 本地独立检出按 SDK CI 运行 pytest，2617 通过、28 跳过。Expression Lab 30 通过、JS 225 通过。mypy 检查 147 个文件，pip check、build、twine check、独立 wheel 安装、命令行和示例解包通过。
- 最低版本 websockets 14.0 的 ClientConnection 缺少 close_code 便利属性。改用 protocol.close_code 保留所有原断言，并将探测常量与错误码分组。最终在 14.0 和 15.0.1 各运行连接、路由及模式回归 27 项，全部通过。完整测试在此项测试兼容调整前运行。审查通过，提交送审。
