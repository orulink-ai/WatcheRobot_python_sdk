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
