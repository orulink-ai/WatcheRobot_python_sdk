# 新增丝滑对话表情、LOOI 眼型切换、端侧人脸追踪与硬件音量控制 SDK 接口

## 基本信息

- 创建时间及时区：2026-12-31 16:45:00 +08:00
- 建档作者：KID
- 参与者：KID、AI 协作工程师
- 最后更新时间：2026-12-31 16:45:00 +08:00
- 关联 Issue / 需求：无Issue（补齐 Python SDK 面向 DesktopLink 固件的丝滑对话表情、LOOI V2 双眼型切换、端侧人脸追踪与硬件 DAC 音量控制能力，服务免刷机应用 `watcher-openai-live-sdk`）
- 相关分支：`codex/sdk-silky-expression-and-face-tracking-20261230`（已同步最新 `origin/main` `ceca4bd`，目标合并至 `main`）
- 涉及模块：`src/watcherobot/__init__.py`、`src/watcherobot/protocol.py`、`src/watcherobot/robot.py`、`src/watcherobot/vision.py`、`tests/test_protocol.py`、`tests/test_silky_expression_and_face_tracking.py`
- 类型：功能
- 任务状态：已完成
- 交付状态：本地全量 CI 验证通过，准备提交并推送 PR 合入 `main`

## 背景与目标

### 背景
官方 DesktopLink 固件已补齐与 AI Chat 对齐的程序化 30 fps 丝滑对话表情（含 Design-09 与 LOOI V2 极简纯色块双眼型）、端侧 Himax 人脸追踪开关以及 ES8311 硬件 DAC 音量命令 `ctrl.audio.volume`，需要通过 `WatcheRobot` 公开 SDK 领域暴露给受管 Python Application（如 `com.orulink.openai_live_sdk`），同时严守 Daemon 业务路由透明原则（`src/watcherobot/runtime/` 零改动）。

### 目标
1. 在 `protocol.py` 中新增协议构造器：`build_expression_dialogue_state`、`build_expression_eye_style`、`build_expression_alive_mode`、`build_face_tracking_control`、`build_audio_volume`（参数范围严格校验，如 `volume` 0..100、`eye_style` 仅允许 `design09` / `minimal`）。
2. 在 `robot.py`、`vision.py`、`__init__.py` 中暴露高层领域接口：`ExpressionController`（含 `set_eye_style`、`set_dialogue_state`、`set_alive_mode`）、`FaceTrackingController` 与 `AudioDomain.set_volume(0..100)`。
3. 补齐完整协议与领域单元测试及 `src/watcherobot/runtime/` 零业务命令渗透静态守卫（确保 `ctrl.audio.volume`、`ctrl.expression.eye_style`、`ctrl.microphone.*` 均不进入 Daemon 分支）。

### 范围与边界
- 本次包含：公开协议构造器、高层控制域、`FaceTrackingController` 导出、完整单测及本地 CI 验证。
- 本次不包含：修改 `src/watcherobot/runtime/`（0 行改动）、修改版本号/发版 PyPI、或回退 `origin/main` PR #197（暂注释停用 `ctx.rtc`）。

### 验收标准
- [x] `git diff --stat origin/main -- src/watcherobot/runtime/` 为空（0 行改动）
- [x] 全量 `pytest`、`examples/expression_lab/tests`、`tests/provisioning`、`tests/application/test_rtc_disabled.py` 全部通过
- [x] `node --test tests/js/*.mjs` 通过（224 passed, 1 skipped, 0 failed）
- [x] 改动文件 `mypy` 检查 0 问题

## 关键发现与决策

- 同步 `origin/main`（`ceca4bd`，含 PR #197 `chore(sdk): 暂时注释停用 RTC / WebRTC 接口`）时无任何冲突；本次尊重 PR #197 决策不做单方面回退，保留 `test_rtc_disabled.py` 全绿。
- 所有新增控制帧均作为普通业务控制帧经标准 `Device` 通道收发，Daemon 完全内容无关。

## TDD 与验证

### Green：实现并合入最新 `origin/main` 后本地 CI（2026-12-31 +08:00）
- `python -m pytest -q`：**100% PASS（0 失败）**
- `python -m pytest examples/expression_lab/tests -q`：**30 passed**
- `python -m pytest tests/provisioning -q` + `BleakBackend` 导入：**75 passed**
- `python -m pytest tests/test_protocol.py tests/test_silky_expression_and_face_tracking.py tests/application/test_rtc_disabled.py -q`：**83 passed**
- `node --test tests/js/*.mjs`：**224 passed, 1 skipped, 0 failed**
- `python -m mypy --follow-imports=silent src/watcherobot/protocol.py src/watcherobot/robot.py src/watcherobot/vision.py src/watcherobot/__init__.py`：**Success: no issues found in 4 source files**（注：本机全局 anaconda 环境中不相关的 `torch` stub 存在编码损坏导致全仓直接跑 `mypy` 报外部 site-packages 错，隔离检查改动文件 0 问题）
- `git diff --stat origin/main -- src/watcherobot/runtime/`：**空（0 行）**

## 变更记录

### 2026-12-31 16:45:00 +08:00｜KID
- 本次改动：提交 `70d271c` 新增丝滑表情/LOOI 眼型/人脸追踪/硬件音量 SDK 协议与领域接口，合入 `origin/main` (`ceca4bd`) 得到 `6a30f5b`，并补齐本开发档案。
- 验证结果：上述全量 pytest、expression_lab、provisioning、Node JS 与改动文件 mypy 全部通过。
- 配套仓库：`WatcheRobot_esp32`（`dev`）、`WatcheRobot-Applications`（`main`）。
- 尚存问题：因 `origin/main` PR #197 暂停用了 `ctx.rtc`，若后续需在 `main` 上开箱启用 `watcher-openai-live-sdk` 全双工 WebRTC，需由团队决策另开 PR 恢复 `ctx.rtc`。
