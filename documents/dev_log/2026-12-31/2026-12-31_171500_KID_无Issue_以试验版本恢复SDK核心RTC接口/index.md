# 以试验版本（Experimental）恢复 SDK 核心 RTC / WebRTC 编程接口

## 基本信息

- 创建时间及时区：2026-12-31 17:15:00 +08:00
- 建档作者：KID
- 参与者：KID、AI 协作工程师
- 最后更新时间：2026-12-31 17:15:00 +08:00
- 关联 Issue / 需求：无Issue（因 `WatcheRobot_esp32` PR #432 已根治 DesktopLink WebRTC 丢帧抖动与双核竞争问题，按产品决策将 SDK 核心 `ctx.rtc` 接口以试验版本恢复启用，同时保持内置 `sdk-test-bench` 隐藏收口）
- 相关分支：`feat/reenable-experimental-sdk-rtc-20261231`（基于 `main` `a5c2635`，目标合并至 `main`）
- 涉及模块：`src/watcherobot/application/rtc.py`、`src/watcherobot/application/__init__.py`、`src/watcherobot/application/context.py`、`src/watcherobot/application/transport.py`、`src/watcherobot/desktop_session.py`、`src/watcherobot/robot.py`、`CHANGELOG.md`、`tests/application/{test_rtc.py,test_transport.py,test_rtc_disabled.py}`
- 类型：功能 / 文档
- 任务状态：已完成
- 交付状态：本地 CI 已通过，准备提交并合入 `main`

## 背景与目标

### 背景
PR #197（`ceca4bd`）曾发版前暂时注释停用 SDK 全部 RTC / WebRTC 接口并隐藏 `sdk-test-bench` 中的 3 个 RTC 面板。现 `WatcheRobot_esp32` 已通过 PR #432 根治 DesktopLink 全双工 WebRTC 队列丢帧（`718 -> 0`）、`reprime`（`99 -> 0`）与 Core 0 竞争问题，同时核实 `WatcheRobot-Docs`（Wiki）与 SDK `README`/`docs/` 均未对外公开宣传 RTC。经用户确认，决定恢复 SDK 核心 `ctx.rtc` 编程接口并明确标注为 **Experimental（试验版本）**，使 `watcher-openai-live-sdk` 等应用可直接开箱使用全双工 WebRTC，同时继续保留 PR #197 对内置 `sdk-test-bench` 与 `bundled-apps.json` 19 个前端文件的隐藏收口。

### 范围与边界
- 本次包含：
  - 恢复 `ApplicationRtc`、`RTC_PROTOCOL`、`RTC_AUDIO_CAPABILITY`、`RTC_VIDEO_CAPABILITY`、`RtcSessionRejectedError`、`ApplicationContext.rtc`、`WatcheRobot.resource_rtc_baseline` 与对应传输层 `rtc_pre_start` 记录，并在 docstring 与 `CHANGELOG.md` 明确标注 **Experimental（试验版本）**。
  - 取消 `tests/application/test_rtc.py` skip、恢复 `tests/application/test_transport.py` 断言，并更新 `tests/application/test_rtc_disabled.py` 守护“核心 `ctx.rtc`（试验版）可用 + 内置 `sdk-test-bench` 与 `robot_intercom` 仍按 PR #197 保持隐藏”的双重契约。
- 本次不包含：
  - 修改 `src/watcherobot/runtime/`（0 行改动，严守 Daemon 透明业务路由）。
  - 恢复 `examples/sdk_media_lab` RTC 面板、`examples/robot_intercom` 或 `src/watcherobot/bundled-apps.json` 中排除的 19 个前端资源。
  - 修改版本号或触发 PyPI 发布。

## 关联历史

- 关系类型：部分替代
- 原档案链接：`../../2026-12-30/2026-12-30_223100_wugui_无Issue_暂时注释停用SDK-RTC接口/index.md`
- 关联原因：PR #197 的核心接口屏蔽部分现按用户决策恢复并标注为试验版本（Experimental）；原档案中关于隐藏 `sdk-test-bench` RTC 面板、排除 wheel 19 个前端资源及停用 `robot_intercom` 的结论继续生效。
- 原档案反向链接是否已补充：是

## TDD 与验证

### Green：实现后本地 CI（2026-12-31 +08:00）
- `git diff --stat main -- src/watcherobot/runtime/`：空（0 行）
- `python -m pytest tests/application/ tests/test_bundled_apps.py tests/test_examples.py tests/test_sdk_media_lab.py tests/test_media_lab_shutdown.py tests/test_protocol.py tests/test_silky_expression_and_face_tracking.py -q`：**100% PASS（0 失败，含完整 `test_rtc.py`）**
- `python -m pytest examples/expression_lab/tests tests/provisioning -q`：**100% PASS**
- `python -m mypy --follow-imports=silent src/watcherobot/application/rtc.py src/watcherobot/application/__init__.py src/watcherobot/application/context.py src/watcherobot/application/transport.py src/watcherobot/desktop_session.py src/watcherobot/robot.py`：**Success: no issues found in 6 source files**
- `node --test tests/js/*.mjs`：**224 passed, 1 skipped, 0 failed**
- `WatcheRobot-Applications/watcher-openai-live-sdk/scripts/verify-all.ps1`：**57 passed + 17 Web UI passed + 0 hygiene**
- 独立新进程导入冒烟：`ApplicationRtc`、`RTC_AUDIO_CAPABILITY`、`WatcheRobot.resource_rtc_baseline` 可正常导入且 docstring 包含 `Experimental` 标记。

## 变更记录

### 2026-12-31 17:15:00 +08:00｜KID
- 本次改动：以试验版本恢复 SDK 核心 `ctx.rtc` / `ApplicationRtc` / `resource_rtc_baseline`，保留 `sdk-test-bench` 隐藏收口，更新 `CHANGELOG.md` 与测试套件，并与 PR #197 开发档案建立双向链接。
- 验证结果：全部本地 CI 与 `watcher-openai-live-sdk` 校验全绿。
