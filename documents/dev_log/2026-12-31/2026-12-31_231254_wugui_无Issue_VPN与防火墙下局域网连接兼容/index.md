# VPN 与防火墙下局域网连接兼容

2026-12-31 23:12:54 +08:00 建档 wugui，参与 Codex。无 Issue。WatcheRobot_python_sdk 分支 feat/lan-vpn-connectivity，已完成本地开发和回归，待跨机验收。

- 工作区排查后用户要求两端改进。目标是让多网卡上的局域网配对更可靠、区分故障阶段并由用户选择是否授权必要的 Windows 入站规则。
- 验收：VPN 网卡与真实网卡并存、网卡变更和广播不可达时保留可用路径。桌面区分发现与回连失败，按实际监听与网络范围检查，用户授权前零写入。兼容旧版本，不改变业务路由，不关闭系统防护，不覆盖企业策略。
- 对应基线为桌面 dev 9dfa5058、SDK main 97d8137。继承既有 UDP 多网卡、凭证及端口回退合同。故障电脑暂未提供复现数据，不能把猜测当成实际拦截。
## 2026-12-31 23:28 +08:00｜wugui / Codex

### 变更与边界

- [网卡及 UDP 发现](../../../../src/watcherobot/runtime/daemon/pairing/udp.py) 按普通网卡优先、隧道候选保留的方式排序。通过账号校验的同网段应答最多作为 300 秒内同一设备、原网卡的地址提示。重试对本轮请求重新签名并保留广播。若广播被禁但定向发送成功，保留接收套接字。网卡消失时清除提示。
- [Windows 套接字](../../../../src/watcherobot/runtime/daemon/udp_socket.py) 将本地化别名经 IP Helper 转成接口索引，设置 IP_UNICAST_IF。失败沿用原源地址绑定。参考 [Winsock 选项](https://learn.microsoft.com/en-us/windows/win32/winsock/ipproto-ip-socket-options)。不修改系统路由或消息分发。
- [控制接口](../../../../docs/contracts/daemon-control-protocol.md) 增加可选 device.lan 聚合诊断与超时日志，无凭证、IP 或账户标识新增到该字段。配套桌面分支 fix/lan-vpn-connectivity-1231，旧客户端可忽略。

### TDD 和验收

- Red：多网卡热插拔后定向包走了先出现的隧道，账号重试未发定向包。增补广播被禁后套接字被关闭的失败断言。Windows 真实套接字最初返回接口索引 0。
- Green：改动后单测通过。设置索引使用网络序，最初按网络序读取导致断言错误，结合系统实际接口和 UDP connect 不发包实验确认读回为主机序。Meta 与以太网使用不同的出站接口且源地址匹配。
- Refactor：合并账号与手动定向发送逻辑，保留原签名及重连机制。运行 tests/runtime，最初只通过 PYTHONPATH 注入依赖，独立子进程无法找到 SDK 等模块，29 项失败。改为 Python 3.12 隔离环境让子进程也能导入 SDK 及依赖，最后一次 501 通过、15 项平台或符号链接权限跳过、3 条依赖警告。git diff --check 通过。
- [多网卡测试](../../../../tests/runtime/test_pairing_udp_interfaces.py)及[账号重试测试](../../../../tests/runtime/test_pairing_reunite_udp.py)。未替代旧设计或改变鉴权、设备业务路由，故不改原历史正文。
- 状态：本地已改，未提交或部署。尚未覆盖真实故障机、首次广播完全不可达、组织禁止局域网与原生 macOS/Linux。当前在线实例未重启，不能将其成功连接视为新版本端到端验收。
### 2026-12-31 23:37 +08:00｜wugui / Codex｜双区域地址隔离

- 国内和海外版本可复用当前系统用户的 Daemon。新增测试复现了设备编号相同而凭证变化时沿用旧定向地址。原握手仍校验本轮凭证，不能据此推断存在越权连接。
- Red：第二次扫描对旧地址发出意外定向请求。Green：用设备编号和现有绑定凭证摘要共同限定内存地址提示，新的绑定重新发现。修正测试模拟应答仍使用第一轮凭证的问题。摘要不参与 REST、日志及地址对象 repr。详见[协议](../../../../docs/contracts/daemon-control-protocol.md)与[回归](../../../../tests/runtime/test_pairing_reunite_udp.py)。
- Python 3.12 的 tests/runtime 全量 502 通过，15 项平台或权限条件跳过、3 条警告。两版桌面模拟账户重试通过。未改变业务路由，未重启或发布。不同地区的真实账号及网络仍需实机确认。

### 2026-12-31 23:40:14 +08:00｜wugui / Codex｜功能分支提交前核对

- 用户要求把两端修改推送到新功能分支。从开发分支 fix/lan-vpn-connectivity-1231 转至 feat/lan-vpn-connectivity，目标 main。配套 WatcheRobot_client 同名分支，目标 dev。通过控制接口提供网卡信息，保持旧客户端兼容。
- 复核范围为发现与定向重试、Windows 网卡选择、诊断合同、测试和本档案。提交前针对配对重新运行 29 项测试，全部通过。两端未发布，真实外部环境验收限制仍如前述。

### 2026-12-31 23:59:45 +0800｜orulink-wugui / Codex｜macOS 双区域验收

- SDK a3896b0e，桌面 e3fa13da。macOS arm64 上原 Daemon 为其他工作树的 0.1.21。经允许短暂断开，使用本分支 0.1.23 分别冷启动海外、国内、海外。保留系统代理及隧道，三次均观察到 device.lan 报告 2 个局域网接口、3 个 UDP 通道、0 个失败。无 Application 运行。
- 使用 Python 3.12 隔离环境。离线缓存缺少 hatchling，联网安装本地 SDK 测试依赖后运行 python -m pytest -q，按进度标记统计 2631 项通过、63 项跳过，无失败。另跑 test_pairing_udp_interfaces、test_pairing_reunite_udp、test_daemon_reunite_runtime 三组，34 项通过，1 项跳过。
- 按 test_daemon_reunite_runtime 的临时绑定存储和回环接口分别模拟 CN 和 GLOBAL。每个区域使用独立测试凭证。设备前两轮保持静默，模拟时钟每轮推进 10.1 秒并检查 reunite_unavailable 与账号会话释放。第三轮通过回环 UDP 应答和 WebSocket 握手，收到 sys.ack，设备在线。将实际状态序列回放给桌面测试中的账号逻辑。ESP32 c838a779 的 lan_pairing 两组主机测试通过，CJSON_DIR 使用 desktop-link 项目的依赖目录。
- 海外两次连接原机器人。第二次从运行时就绪至上线约 22.3 秒，中间一次发现超时，收到有效 UDP 回应至连接成功约 0.19 秒。国内账号目标不同，用户确认其已连接另一台电脑。发现超时与固件占用时静默的实现一致，单凭超时不能确定原因。未抢占连接，国内空闲真机和 VPN 开关对照仍未验收。仅验证，未修改实现，不适用新功能 TDD，未提交或发布。

### 2027-01-01 00:09:57 +0800｜orulink-wugui / Codex｜合入前审查与发送失败回归

- 审查范围为 main 97d8137 至 a3896b0 的连接变更。配套桌面 feat/lan-vpn-connectivity 的 e3fa13da 及后续审查修复，使用可选 device.lan 诊断。没有调整业务路由或设备占用策略。
- Red：在 [配对 UDP 测试](../../../../tests/runtime/test_pairing_udp_interfaces.py) 模拟 asyncio 在 sendto 返回前调用 error_received。广播和定向发送被拒两项都失败，failed_interfaces 预期 1、实际 0。原逻辑还把仍可接收的通道标记为需要重建。
- Green：发送期间的同步 OSError 交还对应发送路径处理，单播和广播独立记录结果。异步接收故障保留原重建策略。两个新增用例均通过。三组 UDP 与账号回连测试 36 通过、1 项 Windows 专属跳过。mypy 检查 147 个源文件通过。未进行其他重构。
- 提交前核对差异及 git diff --check，完整 SDK 回归正在运行。尚未验证本次修正在 Windows 真机上的效果，未发布。

### 2027-01-01 00:14:24 +0800｜orulink-wugui / Codex｜PR #200 异步诊断复核

- [PR #200](https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/200) 复核了计数与故障恢复。现有 refresh_channels 在通道恢复或接口移除后会清除错误。已用失败后恢复和移除断言验证。查验 collect_lan_interfaces 的既有前缀过滤逻辑，/31 和 /32 没有进入广播发现集合，本次不改网络范围。
- Red：对回环 UDP 通道调度延迟的 error_received，刷新前 failed_interfaces 预期 1，实际 0。Green：合并本轮绑定与发送失败和等待重建的异常通道，按接口去重，保留原恢复策略。异步回调不能可靠区分收发方向，不推断具体原因。更新[控制协议](../../../../docs/contracts/daemon-control-protocol.md)说明计数边界。
- 首轮修复 9a2282f 的 SDK 全量 2633 通过、64 跳过，双区域回环模拟通过。此次补测两组 UDP 23 通过、1 项 Windows 专属跳过，mypy 147 文件无错误。已核对 diff，未修改业务路由，尚无 Windows Proactor 实机复测。配套桌面 [PR #291](https://github.com/orulink-ai/WatcheRobot_client/pull/291) 已合入 dev 72b3aa57。

### 2027-01-01 00:19:41 +0800｜orulink-wugui / Codex｜Windows 接口选择失败降级

- PR #200 第二次复核。73fdc72 的 SDK 全量 2634 项通过、64 项跳过，运行时 514 项通过、6 项跳过。macOS 回环 UDP 实际触发 EMSGSIZE 后同一套接字收发正常。
- Red：模拟 Win32 别名转换抛出 ctypes.ArgumentError 或 TypeError，二者均逃逸，可能终止后台发现。Green：声明别名、LUID、接口索引的参数与返回类型，绑定失败时沿用原源地址。额外验证本地化网卡名、隧道别名及网络字节序，UDP 两组 28 通过、Windows 专属 1 跳过。mypy 147 个文件通过。已核对 diff 及 git diff --check。
- 明确 Windows Proactor 的发送入队与异步回调时序。延迟错误仍按未知方向的异常通道处理，下一次刷新重建。Windows 真机验收需复核 failed_interfaces、unicast_probe 和真实网卡索引。此轮仅使用模拟 Win32 API，未修改业务路由或授权。配套 WatcheRobot_client #291 已合入 dev 72b3aa57。

## 后续补充

2027-01-01 18:25 +08:00，KID / Codex。[客户端 #299 配套记录](../../2027-01-01/2027-01-01_180925_KID_issue-299_发现发送诊断/index.md) 补充发现请求首次提交成功的本地事件，沿用相同的配对、路由与授权边界。
