# 允许应用与待审核配套固件同时提交审核

## 基本信息

- 创建时间及时区：2026-12-23 15:36:00 +08:00
- 建档作者：orulink-wugui
- 涉及模块：`src/watcherobot/distribution/submit.py`, `src/watcherobot/distribution/cli.py`, `tests/distribution/test_submit.py`, `tests/distribution/test_firmware_application.py`
- 相关分支：`feat/allow-submit-with-pending-firmware`（基于 `origin/main` `28347bd`）
- 配套仓库：`WatcheRobot_client` 分支 `feat/desktop-pending-companion-firmware-hint`（基于 `origin/dev` `7d5b8f51`）
- 类型：功能 / 优化
- 任务状态：已完成

## 背景与目标

原先 `submit_application` 在应用声明 `requires_firmware.mode == "required"` 且同平台固件目录尚未收录对应固件时直接抛错拦截，导致开发者无法一次性提交配套固件与应用。现调整为提交阶段非阻断预检，并在审核 PR 描述、进度事件、`SubmitResult.warnings` 与 CLI 文本输出中给出清晰提示与合并顺序提醒。

## 验证结果

- `pytest tests/distribution/test_submit.py tests/distribution/test_firmware_application.py tests/distribution/test_application_images.py -q`：73 passed
- `mypy src/watcherobot`：Success: no issues found in 148 source files
