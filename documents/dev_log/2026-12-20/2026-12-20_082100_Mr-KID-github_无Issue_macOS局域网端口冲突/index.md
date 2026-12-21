# macOS 局域网 WebSocket 端口冲突

2026-12-20 08:21 +08:00 本机时间，建档 Mr-KID-github，参与 Codex，codex/avoid-macos-websocket-port-conflict，基线 3e3c289，无 Issue，进行中。补充[原端口自动回退](../../2026-12-01/2026-12-01_145800_wugui_无Issue_Daemon端口8765冲突自动回退与启动诊断/index.md)。

桌面客户端修复绑定接口 401 后，Daemon 0.1.18 无 Application，桌面回环连接正常。UDP 响应被接受，但固件反复发起 WebSocket 后超时。macOS 上已有第三方进程监听同一端口的网卡地址，Daemon 又成功监听通配地址。独立 socket 对照复现，启用 SO_REUSEADDR 可重叠，关闭后按预期报地址冲突。目标是让既有候选端口机制生效，验证两应用共存和真机连接，不改动路由或第三方进程。

## 2026-12-20 08:25 +08:00 · Codex · 本地修复与真机回归

tests/runtime/test_daemon_port_conflict.py 用真实 TCP 指定地址监听，旧代码选中了已被占用的端口，断言失败。仅对 macOS 的外部 WebSocket 关闭地址复用，沿用原有冲突识别和备选端口策略，不改管理端口、UDP 或消息处理。SO_ACCEPTCONN 在本机不支持，改用真实连接并 accept 核对原服务仍可访问。test_daemon_port_conflict、test_daemon_runtime_routing、test_daemon_reunite_runtime 共 35 通过。macOS 快速重启时若旧连接仍占端口也可能触发回退，显式锁定的端口仍按现有规则报错。

仅通过管理接口正常停止当前无 Application 的 SDK 后台，使用原参数和环境重新拉起本地源码版。08:23:46 首选端口冲突，自动选择备用端口。08:23:47 桌面握手，08:23:53 UDP 响应，08:23:54 真机连接，08:24:57 复查在线且模式 ai-chat，无最近错误。Loona 继续运行，两端 TCP 均建立。配套 WatcheRobot_client 的会话续期修改，未提交或发布。

## 2026-12-21 14:30 +08:00 · Codex · 更新基线后的本地 CI

- SDK 分支 `codex/avoid-macos-websocket-port-conflict` 快进至 `5221433` 后核对变更，配套桌面客户端 `WatcheRobot_client` 分支 `codex/computer-context-mcp`。本次只修改 SDK 外部 WebSocket 监听参数与测试，未改变配对、消息路由或端口配置规则。桌面打包时需要采用包含修复的 SDK。
- [真实 TCP 和平台策略回归](../../../../tests/runtime/test_daemon_port_conflict.py)同时保留 macOS 的实际 socket 验证和可在 Linux CI 运行的参数验证。后者是本次补测，在无修改 `5221433` 临时副本上执行 `python -m pytest tests/runtime/test_daemon_port_conflict.py -k reuse_policy`，macOS 参数为默认值而未关闭复用，1 失败、2 通过。应用[当前端口修复](../../../../src/watcherobot/runtime/daemon/connections/websocket_server.py)后，整个端口测试文件 14 项通过。Windows 和 Linux 模拟分支仍使用系统默认值，未在对应系统实机运行。
- 按 `.github/workflows/sdk-ci.yml` 的开发检查在 macOS 的临时副本、独立 HOME、Python 3.11.15 和 Node 22.22.3 下复测。未操作用户正在运行的客户端或设备。检查现有环境时发现全局 Twine 的 packaging 24.2 不识别 2.5 元数据，已有环境的 huggingface-hub 1.29.0 低于项目要求。只在临时环境安装新依赖，未改项目版本限制。初次全量检查暴露上游封面断言过期，在单独的测试变更中处理。
- `python -m pip check` 无依赖冲突，`python -m mypy src/watcherobot` 检查 148 个源文件无错误，`python -m pytest examples/expression_lab/tests` 30 通过，`node --test tests/js/*.mjs` 225 通过，BleakBackend 导入成功，`python -m pytest tests/provisioning` 75 通过。使用独立的已备好构建依赖的环境运行 `python -m build --no-isolation`，`python -m twine check` 检查 sdist 与 wheel 均通过。在另一个已备好依赖的临时环境以 `--no-deps --force-reinstall` 安装 wheel，`pip check`、0.1.18 导入、两个 CLI 帮助入口和 2 个内置示例提取均通过。未上传发布包，未运行远端 Linux CI 及 Python 3.10、3.12 兼容矩阵。
- 保留首次完整尝试的结果。以仓库旧 `.venv` 和临时源码目录运行 `python -m pytest`，2621 通过、30 跳过、5 失败。除封面断言外，还有 2 个共享管理器和 2 个 CLI 应用启动用例失败。原环境的 editable 安装记录指向失效路径，`python -I -c 'import watcherobot'` 报模块不存在。改为按 CI 方式在临时环境安装当前 SDK 后，隔离导入正常。未修改用户的原虚拟环境。
- 14:33 +08:00 · Codex。包含封面契约调整的源码副本按 `.[test]` 安装，以 `python -m pytest` 复测全套，2626 通过、30 跳过、3 警告、0 失败，先前失败的 4 个应用启动测试均已通过。
- 14:34:52 +08:00 · Codex。在另一个装有本次 wheel 的独立环境以最终源码快照运行 `python -m pytest -r fEs`，2626 通过、30 跳过、5 警告、0 失败。跳过项包含 Windows 特定路径与已停用的内置语音复用用例。新旧档案相对链接和 `git diff --check` 复核通过。端口改动本地验证完成，待提交和后续打包。

2026-12-21 14:35 +0800 · Codex。交付前检查端口策略、平台测试与两轮本地全量结果。配套 WatcheRobot_client 的 codex/computer-context-mcp。桌面运行时需锁定本次合并版本。没有修改业务帧分发、管理接口或 Application 协议。
