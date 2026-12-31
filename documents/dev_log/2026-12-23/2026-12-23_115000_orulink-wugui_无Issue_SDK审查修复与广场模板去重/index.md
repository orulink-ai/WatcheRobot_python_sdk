# SDK 远端代码审查修复与广场视觉模板去重

## 基本信息

- 创建时间及时区：2026-12-23 11:50:00 +08:00
- 建档作者：orulink-wugui
- 涉及模块：`runtime/daemon/runtime.py`, `runtime/daemon/connections/websocket_server.py`, `firmware/contract.py`, `firmware/operations.py`, `distribution/marketplace.py`, `distribution/visual_templates.py`, `distribution/assets/templates/templates.json`, `README.md`, `docs/device-speech.md`, `examples/joyinside_pi/README.md`
- 相关分支：`fix/sdk-review-hardening-and-template-dedup`（基于 `origin/main` `e83c0d2`）
- 配套仓库：`WatcheRobot_client` 分支 `fix/desktop-visual-templates-dedup`（基于 `origin/dev` `ced96440`）
- 类型：修复 / 优化
- 任务状态：已完成

## 背景与目标

审查 `origin/main`（`e83c0d2`，PR #174 ~ #183）发现并修复以下问题：
1. `DaemonRuntime._authorize_hardware_hello` 与 `_device_session_ended` 在鉴权/校验前提前清空 `_device_firmware_mode`，且 `_publish_device_state` 推送 `daemon.device.state` 时未统一携带 `firmware_mode`。
2. `validate_brand_version` 在 `brand == ""` 时未拦截带品牌后缀的版本号（如 `2.3.11-joby`）。
3. `ExternalWebSocketServer._watch_device` 未捕获 `OSError` 且未对 `websocket.transport` 判空。
4. `visual_templates.py` 中 `list_visual_templates()` 缺项会抛 `KeyError`，且 `resolve_category()` 采用 first-match 导致 `ai` 泛化关键词抢占其他分类，`templates.json` 中 `"健康"` 重复。
5. `marketplace.py` 与 `firmware/operations.py` 对未上传自定义图的应用/固件重复内联默认模板 base64，改为 `visual_template_category` + 顶层去重 `visual_templates` 映射表（始终优先保留用户上传图），并与桌面端联动兼容。
6. 同步 `README.md`、`docs/device-speech.md`、`examples/joyinside_pi/README.md` 关于 `robot.speech.open()` 暂禁的说明。

## TDD 与本地 CI 验证

- 环境：`D:\Soft\Anaconda3\all\envs\watcherobot\python.exe`（Python 3.11.18，已安装 `mypy` / `tomli` / 类型桩）。
- `python -m pip check`：通过（No broken requirements found）。
- `node --test tests/js/*.mjs`：225/225 通过。
- `python -m pytest tests/test_release.py tests/provisioning examples/expression_lab/tests tests/runtime/test_device_mode_protocol.py tests/runtime/test_external_websocket_routing.py tests/runtime/test_lan_pairing_protocol.py tests/runtime/test_daemon_port_conflict.py tests/distribution/test_firmware_contract.py tests/distribution/test_firmware_brand_isolation.py tests/distribution/test_visual_templates.py tests/distribution/test_marketplace.py tests/distribution/test_application_images.py tests/firmware/test_firmware_cover.py tests/test_speech.py -q`：全部通过（exit 0）。
- `python -m mypy src/watcherobot`：0 issues in 148 source files（exit 0）。

## 后续变更

- 2026-12-30｜部分替代：[2026-12-30_191900_wugui_无Issue_广场强制图标封面移除模板与拉取提速](../../2026-12-30/2026-12-30_191900_wugui_无Issue_广场强制图标封面移除模板与拉取提速/index.md)
  - 变更说明：应用与固件发布/提交改为强制上传图标与封面，彻底移除 `visual_templates.py`、`assets/templates/` 与广场 `visual_templates` / `visual_template_category` 去重回填逻辑；本档案其余审查修复保持不变。
