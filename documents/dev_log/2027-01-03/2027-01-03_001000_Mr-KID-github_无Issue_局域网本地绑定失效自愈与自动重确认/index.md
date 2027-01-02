# 局域网本地绑定凭据失效自愈与自动重确认（TDD）

- 创建时间：2027-01-03 00:10:00
- 最后更新：2027-01-03 00:35:00
- 作者：Mr-KID-github
- 关联 Issue：无Issue
- 状态：已完成自审与本地 CI，准备提交合并

## 背景与根因

ESP32 `runtime_link_binding.c` 仅保存单个桌面端的长期 `binding_secret`。当真实用户跨多台电脑切换连接同一台机器人、恢复出厂设置、换板或清空 NVS 后，旧电脑本地 `device-bindings.json` 中保留的 `binding_secret` 会失效。

在旧实现中：
1. 局域网发现可正常找到该设备（`availability="ready"`, `confirm_supported=true`）。
2. 用户手动点击连接已记住设备时，调用 `POST /daemon/devices/local-connect` 发起 `link.reunite.request`。
3. ESP32 按 `watcher-lan-pairing/1.1` 安全防探测约定静默丢弃密钥不匹配的 reunite 请求。
4. Daemon 10 秒后超时并仅上报 `last_error="reunite_unavailable"`，不区分“设备真离线/跨网段”与“设备在线但凭据已失效”，导致所有用户陷入无法自愈的连接死胡同。

## 变更文件

- `src/watcherobot/runtime/daemon/pairing/session.py`：`start_reunite_scan` 支持可选 `timeout_seconds`；新增 `set_idle_error`。
- `src/watcherobot/runtime/daemon/pairing/discovery.py`：`DiscoveredDevice` 记录 `last_scan_id`，新增 `get_for_scan` / `list_devices_for_scan`，修复单播探测与失效检测被 30 秒历史缓存误导的竞态。
- `src/watcherobot/runtime/daemon/pairing/udp.py`：新增 `PairingExpiredEvent` 与可选 `expired_listener` 回调，解耦超时后恢复编排。
- `src/watcherobot/runtime/daemon/runtime.py`：
  - 区分显式手动 `connect_local_device`（`timeout=3.5s` + generation 保护）与后台自动重连（绝不弹窗）。
  - 手动连接超时后先单播（`0.4s`）再广播（`0.6s`）新鲜探测目标设备，按结果精确分流：`reunite_unavailable`（离线）、`device_busy`（正忙）、自动升级 `confirm_device(..., reconfirm_reason="local_binding_stale")`（在线可确认）或 `local_binding_stale`（在线但未开启自动确认/固件不支持）。
  - 探测窗口内对 `GET /daemon/devices` 保持平滑 `discovering/reuniting`，避免前端轮询闪现假性网络错误；确认完成前保留原绑定，确认通过后覆盖写入新 `binding_secret` 与新 IP。
- `src/watcherobot/runtime/daemon/control/rest.py`：`LocalDeviceConnectRequest` 支持可选 `host_name` 与 `reconfirm_on_stale`（默认 `True`）。
- `tests/runtime/test_lan_discovery_and_confirm.py`：新增 4 组覆盖全路径与边界的单测。

## 配套子仓库关系

- `WatcheRobot_client`：`WatcheRobot_client/documents/dev_log/2027-01-03/2027-01-03_002000_Mr-KID-github_无Issue_局域网绑定凭据失效自愈与自动重确认接入/index.md`

## TDD 与验证记录

### 1. Red
- 执行 `.venv/bin/python -m pytest tests/runtime/test_lan_discovery_and_confirm.py -q`
- 结果：14 passed, **4 failed**（新增 4 组测试按预期失败：`reconfirm_reason` 缺失、`local-connect` 返回 422 等）。

### 2. Green（含 TDD 真实缺陷拦截）
- 首次 Green 运行中，`test_manual_local_connect_stale_outcomes_unreachable_busy_and_no_auto_reconfirm` 暴露真实竞态：`discover_devices(device_ip=...)` 与探测读取了 30s TTL 内的旧缓存而非当前 `scan_id` 新鲜响应。
- 在 `discovery.py` 补齐 `last_scan_id` 与 `get_for_scan`/`list_devices_for_scan` 并新增关机后不误信旧缓存用例（Case 5）。
- 执行 `.venv/bin/python -m pytest tests/runtime/test_lan_discovery_and_confirm.py tests/runtime/test_pairing_reunite_session.py tests/runtime/test_pairing_reunite_udp.py tests/runtime/test_lan_pairing_protocol.py tests/runtime/test_pairing_session.py tests/runtime/test_pairing_udp.py -q`
- 结果：**79 passed, 0 failed**。

### 3. 全量回归与实机端到端验收
- 全量 `tests/runtime/`：配对/发现/重连/REST/路由/维护用例全过；仅 2 个既有上游用例（`test_application_unselect.py`、`test_full_architecture_flow.py` 因 `sys.application.state` 帧顺序）为本改动前既有失败，未触碰其作用域。
- 实机端到端验证（真实 ESP32 `WR-800B-0748-BCC8-7BD1` @ `192.168.31.205`，NVS 已清空，本机 `device-bindings.json` 为旧密钥）：
  - 启动后台自动重连超时后仅记 `reunite_unavailable`，**未触发**探测与机身弹窗。
  - 手动 `POST /daemon/devices/local-connect` 后：
    - `T+0.00s`：`state="discovering", reuniting=True, last_error=None`（全程无假性错误闪烁）
    - `T+4.07s`：自动探测 `192.168.31.205` 成功并升级为 `confirming=True, reconfirm_reason="local_binding_stale"`
    - `T+4.48s`：实机响应 `pair.confirm.pending`（`confirm_pending=True`），机身弹出滚轮确认界面
    - `POST /daemon/devices/confirm/cancel`：干净关闭弹窗并保留既有本地记录。

### 4. 代码自审与完整本地 CI
- 自审拦截并修复并发扫描竞态：将 `LanDiscoveryCatalog` 单值 `last_scan_id` 重构为按 `scan_id` 隔离的有界 `_scan_devices` 命中表（随 `_active_scan_ids` 同步清理），并补充 `test_discovery_catalog_overlapping_scans_do_not_clobber_scan_hits` 回归单测。
- `.venv/bin/python -m mypy src/watcherobot`：`Success: no issues found in 149 source files`。
- `node --test tests/js/*.mjs`：`224 passed, 0 failed, 1 skipped`。
- `.venv/bin/python -m pytest tests/runtime/test_lan_discovery_and_confirm.py tests/runtime/test_pairing_reunite_session.py tests/runtime/test_pairing_reunite_udp.py tests/runtime/test_lan_pairing_protocol.py tests/runtime/test_pairing_session.py tests/runtime/test_pairing_udp.py tests/provisioning examples/expression_lab/tests -q`：**185 passed, 0 failed**。

## 遗留事项

- `tests/runtime/test_application_unselect.py` 与 `tests/runtime/test_full_architecture_flow.py` 为上游 PR #206（`ffcbb8c` 引入 `sys.application.state` 帧顺序）既有基线失败，与本次改动无关，不在本 PR 范围内修改。
