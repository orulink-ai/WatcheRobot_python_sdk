# 暂时注释停用 SDK RTC / WebRTC 接口

## 基本信息

- 创建时间及时区：2026-12-30 22:31:00 UTC+08:00
- 建档作者：wugui
- 参与者：wugui
- 最后更新时间：2026-12-30 22:57:00 UTC+08:00
- 关联 Issue / 需求：无Issue（发版前暂时屏蔽 SDK RTC / WebRTC 接口，待后续优化再恢复）
- 相关分支：`chore/disable-rtc-temporarily`（基于 `origin/main` `32703a6`）
- 关联 PR：https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/197
- 涉及模块：`src/watcherobot/application/rtc.py`、`src/watcherobot/application/__init__.py`、`src/watcherobot/application/context.py`、`src/watcherobot/application/transport.py`、`src/watcherobot/desktop_session.py`、`src/watcherobot/robot.py`、`src/watcherobot/bundled-apps.json`、`examples/sdk_media_lab/`、`examples/robot_intercom/`、`examples/README.md`、`tests/`
- 类型：重构 / 配置
- 任务状态：已完成
- 交付状态：已验证，准备提交并推送 PR 合并

## 背景与目标

### 背景
SDK 当前通过 `watcherobot.application.rtc`（`ApplicationRtc`、`context.rtc`）及内置示例 `examples/sdk_media_lab`、`examples/robot_intercom` 暴露了基于 `watcher-rtc/1` 的 RTC 能力（包括 WebRTC 全双工音频 `rtc.audio.full_duplex.v1` 和复用同一控制面的实时视频 `rtc.video.mjpeg.v1`）。在后续优化方案落地前，即将发布的 SDK 版本不对外提供 WebRTC / RTC 能力。

### 目标
1. 发布 SDK 后，用户无法通过 `watcherobot.application`、`watcherobot.application.rtc`、`app.rtc`、`robot.resource_rtc_baseline` 或内置 `watcherobot demo sdk-test-bench` 使用任何 RTC / WebRTC 能力。
2. 不删除原始 RTC 代码与历史测试用例，采用“整段注释 + 测试 skip + 移出 wheel 打包清单”的方式保留，方便后续优化与恢复。
3. 保持 Daemon 透明业务路由原则不变，不改动 ESP32 固件与桌面客户端，且确保 SDK 全量 CI（`pytest`、`mypy`、`node --test`、wheel 构建与 `prepare_demo`）全部通过。

### 范围与边界
- 本次包含：
  - 注释 `src/watcherobot/application/rtc.py` 全部实现、`application/__init__.py` 导出、`ApplicationContext.rtc` 挂载与关闭、`WatcheRobot.resource_rtc_baseline` 与对应传输层字段。
  - 注释 `examples/sdk_media_lab` 的 `app.rtc` 注入、RTC/实时视频 HTTP 路由及网页端的 3 个 RTC 面板（综合场景 `scenePanel`、实时视频 `liveVideoPanel`、全双工通话 `rtcAudioPanel`）。
  - 从 `src/watcherobot/bundled-apps.json` 中移出 19 个仅用于 RTC 的前端资源（原文件仍保留在 Git `examples/sdk_media_lab/web/` 中）。
  - 在 `examples/robot_intercom` 与 `examples/README.md` 标注 RTC 已暂时停用。
  - 将既有 RTC Python/JS 测试标 `skip` 保留，并新增反向回归测试 `tests/application/test_rtc_disabled.py`。
- 本次不包含：
  - 修改 Daemon 业务路由逻辑（严守内容无关透明转发原则）。
  - 修改 `WatcheRobot_esp32`、`WatcheRobot_client`、`WatcheRobot_server`、`WatcheRobot_app`。
  - 永久删除 RTC 源码文件或前端模块文件。
- 必须保持的既有行为或约束：
  - 非 RTC 功能（设备配对、普通扬声器播音、普通麦克风录音、拍照、云台/灯光/SD 动画、人脸追踪、视觉模型推理、并发压测、资源监控、Expression Lab）均正常运行。
  - `pytest`、`pytest examples/expression_lab/tests`、`mypy src/watcherobot`、`node --test tests/js/*.mjs`、`prepare_demo` 与 wheel 构建全部通过。

### 验收标准
- [x] `from watcherobot.application import ApplicationRtc` 及 `RTC_*` / `RtcSessionRejectedError` 不可导入
- [x] `from watcherobot.application.rtc import ApplicationRtc` 不可导入
- [x] `ApplicationContext` 实例不包含 `rtc` 属性，`WatcheRobot` 不包含 `resource_rtc_baseline` 属性
- [x] `examples/sdk_media_lab` 无需 `rtc` 参数即可启动，HTTP 路由不暴露 `/api/rtc/*`、`/api/video/*`、`/api/diagnostics/rtc-*`，页面有效 HTML 不包含 RTC 面板
- [x] `src/watcherobot/bundled-apps.json` 不再打包 RTC 专用前端资源，wheel 产物与 `prepare_demo('sdk-test-bench', ...)` 验证通过
- [x] 全量 `pytest`、`pytest examples/expression_lab/tests`、`mypy src/watcherobot`、`node --test tests/js/*.mjs` 与 wheel 打包检验通过

## 当前进展

- 已完成：全部代码注释、测试适配、反向回归测试、文档标注及完整本地 CI 矩阵验证。
- 已验证：全量 `pytest`（exit 0）、`examples/expression_lab/tests`（30 passed）、`tests/provisioning`（75 passed + `BleakBackend` 导入）、`pip check`、`mypy src/watcherobot`（147 文件 0 错误）、`node --test tests/js/*.mjs`（224 passed / 1 skipped / 0 failed）、`node --check examples/sdk_media_lab/web/app.js`、`uv build`（wheel + sdist）、`twine check`（双产物 PASSED）及独立隔离 venv 安装 wheel 验证（`watcherobot --help`、`watcherobot demo --help`、`prepare_demo`、RTC 不可导入断言）全部通过。
- 尚未完成或验证：远端 GitHub Actions CI 检查与 PR 合并。
- 下一步：提交中文 commit、推送分支 `chore/disable-rtc-temporarily`、创建中文 PR 并在远端 CI 通过后合并。

## 关键发现与决策

1. **方案选型（方案 B + 严格注释保留）**：`ApplicationRtc` 同时承载 WebRTC 全双工音频（`audio`/`av`）与 MJPEG 实时视频控制面（`video`）。按方案 B 整体停用 RTC；为确保发版后用户无法绕过公共导出调用，将 `src/watcherobot/application/rtc.py` 内部 410 行实现也整体注释掉（保留原始源码行，模块仅导出空 `__all__ = []`），同时将 19 个 RTC 专用前端文件从 `bundled-apps.json` 中移除（Git 仓库原文件保留不删）。
2. **保留非 RTC 场景录制并发测试**：`tests/test_sdk_media_lab.py` 中有 3 个非 RTC 并发测试原本借用 `service._rtc.snapshot` 作为注入钩子，改为钩住 `service.procedural_status` 保持测试持续有效；其余纯 RTC 测试统一以 `@pytest.mark.skip` 保留，便于后续恢复回归。
3. **不触碰 Daemon 路由**：遵循 `AGENTS.md` 架构强约束，Daemon 保持内容无关透明路由。

## 实际变更

- **SDK 核心接口**：
  - `src/watcherobot/application/rtc.py`：注释全部 410 行实现，设置 `__all__: list[str] = []`。
  - `src/watcherobot/application/__init__.py`：注释 `ApplicationRtc`、`RTC_PROTOCOL`、`RTC_AUDIO_CAPABILITY`、`RTC_VIDEO_CAPABILITY`、`RtcSessionRejectedError` 的导入与 `__all__` 导出。
  - `src/watcherobot/application/context.py`：注释 `ApplicationRtc` 导入、`self.rtc = ApplicationRtc(transport)` 与 `self.rtc.close()`。
  - `src/watcherobot/robot.py`、`src/watcherobot/application/transport.py`、`src/watcherobot/desktop_session.py`：注释 `resource_rtc_baseline` 属性与 `rtc_pre_start` 跟踪逻辑。
- **内置测试台与打包清单**：
  - `examples/sdk_media_lab/app.py`：注释 `rtc=app.rtc` 注入。
  - `examples/sdk_media_lab/service.py`：注释 `watcherobot.application.rtc` 导入、将 `MediaLabService(..., rtc=None)` 设为可选、注释 `status()` 中的 `rtc`/`rtc_baseline` 字段、注释 `maintain()`/`lifespan` 中 RTC 清理逻辑，以及 `/api/rtc/*`、`/api/video/*`、`/api/diagnostics/rtc-audio/{channel}`、`/api/diagnostics/rtc-speech` 路由。
  - `examples/sdk_media_lab/web/index.html`：注释 `scenePanel`、`liveVideoPanel`、`rtcAudioPanel` 三个面板。
  - `examples/sdk_media_lab/web/app.js`：注释 RTC/MJPEG/combined-scene 模块导入、状态初始化、DOM 绑定、渲染与退出清理逻辑，并为 `showPhoto`/`capturePhoto` 做好无 RTC 面板防护。
  - `src/watcherobot/bundled-apps.json`：从 `sdk-test-bench` 打包清单移除 19 个 RTC 专用前端文件（原文件继续保留在 `examples/sdk_media_lab/web/`）。
- **示例文档标注**：
  - `examples/robot_intercom/app.py`、`examples/robot_intercom/README.md`、`examples/README.md`：标注 `robot_intercom` 因 RTC 暂已停用而当前不可运行。
- **测试**：
  - 新增 `tests/application/test_rtc_disabled.py`（14 项反向回归测试）。
  - `tests/application/test_rtc.py`、`tests/test_robot_intercom.py`：模块级 `pytest.skip(..., allow_module_level=True)` 保留原用例。
  - `tests/test_sdk_media_lab.py`：纯 RTC 用例标 `@_SKIP_RTC`，更新资源快照/英文文案断言，并将 3 个非 RTC 并发测试钩子从 `service._rtc.snapshot` 改为 `service.procedural_status`。
  - `tests/application/test_transport.py`：注释 2 处 `resource_rtc_baseline` 断言。
  - `tests/test_bundled_apps.py`：在资源目录校验中显式声明排除的 19 个 RTC 前端文件。
  - `tests/js/test_rtc_scene_integration.mjs`：对直接 eval 已注释 `combinedScene` 代码块的 1 个用例标 `test.skip`。

## 过程材料索引

| 材料链接 | 用途 | 状态或适用范围 |
|---|---|---|
| `../../../../tests/application/test_rtc_disabled.py` | 反向回归测试，校验 RTC 接口、测试台与打包清单均已停用 | 已通过（14/14） |

## TDD 与验证

### Red：修改前
- 测试或复现方式：`D:\Soft\Anaconda3\all\envs\watcherobot\python.exe -m pytest tests/application/test_rtc_disabled.py`
- 预期行为：未修改代码前，全部 14 项反向断言均应失败。
- 实际失败结果：14 failed（`application_pkg` 与 `application_rtc_mod` 均暴露 5 个 RTC 符号、`ApplicationContext` 存在 `rtc`、`WatcheRobot` 存在 `resource_rtc_baseline`、`bundled-apps.json` 包含 19 个 RTC 文件、`MediaLabService.__init__` 强依赖 `rtc`）。
- 证据链接：`../../../../tests/application/test_rtc_disabled.py`

### Green：实现后
- 执行命令或步骤：
  1. `D:\Soft\Anaconda3\all\envs\watcherobot\python.exe -m pytest tests/application/test_rtc_disabled.py` -> 14 passed
  2. `node --check examples/sdk_media_lab/web/app.js` -> exit 0
  3. `D:\Soft\Anaconda3\all\envs\watcherobot\python.exe -m mypy src/watcherobot` -> `Success: no issues found in 147 source files`
  4. `node --test tests/js/*.mjs` -> 225 tests, 224 pass, 1 skipped, 0 fail
  5. `D:\Soft\Anaconda3\all\envs\watcherobot\python.exe -m pytest examples/expression_lab/tests -q` -> 30 passed
  6. `D:\Soft\Anaconda3\all\envs\watcherobot\python.exe -m pytest -q` -> exit 0（全量 0 失败）
  7. `python -m pip check` -> `No broken requirements found.`
  8. `from watcherobot.provisioning.bleak_backend import BleakBackend` + `pytest tests/provisioning -q` -> 75 passed
  9. `prepare_demo`（`sdk-test-bench` + `expression-lab`）-> 均成功生成并通过校验
  10. `uv build` + `uv tool run twine check` + 独立 venv 安装 `watcherobot-0.1.23-py3-none-any.whl` 校验 -> sdist & wheel `twine check` 均 PASSED，`_bundled_apps` 内 RTC/RNNoise/MJPEG/combined-scene 资源为 0 个，`sdk_media_lab` 仅打包 17 个非 RTC 文件，隔离环境内 `watcherobot --help`、`watcherobot demo --help`、`prepare_demo` 及 RTC 不可导入断言全部通过
- 测试环境及必要配置：Windows + conda `watcherobot`（Python 3.11.18、pytest 9.2.0、mypy 1.20.2）+ Node.js v26.13.0 + uv
- 实际结果：全部通过，0 失败。
- 证据链接：`../../../../tests/application/test_rtc_disabled.py`

### Refactor：重构后
- PR #197 自动审查意见跟进（2026-12-30 22:57）：
  1. `examples/robot_intercom/app.py` 入口 `main()` 改为显式抛出带停用提示的 `RuntimeError`，避免运行时报 `AttributeError`，并补齐回归测试 `test_robot_intercom_entrypoint_reports_clear_disabled_error`；
  2. `examples/sdk_media_lab/README.md` 顶部补充 RTC 暂已停用提示，明确下方历史章节仅作留档；
  3. `examples/sdk_media_lab/app.json` 移除描述中的 `RTC` 字样并将版本由 `1.1.0` 升至 `1.1.1`（同步更新 `tests/test_examples.py`）；
  4. `CHANGELOG.md` 新增 `## [Unreleased] - 待发布` 破坏性变更条目；
  5. `examples/sdk_media_lab/service.py` 场景采样移除空 `"rtc": {}` 键（同步更新 `tests/test_sdk_media_lab.py`）；
  6. `tests/test_bundled_apps.py` 复用 `tests/application/test_rtc_disabled.py` 的 `EXCLUDED_RTC_BUNDLED_FILES` 消除重复清单；
  7. `src/watcherobot/application/rtc.py` 顶部补充完整恢复文件锚点清单。
- PR #197 CI 隔离修复（2026-12-30 23:07）：
  - `tests/application/test_rtc_disabled.py::test_robot_intercom_entrypoint_reports_clear_disabled_error` 在动态加载 `examples/robot_intercom/app.py` 后新增 `sys.modules`（`service`、`local_http`）现场保存与还原，修复对后续 `tests/test_media_lab_shutdown.py` 造成的跨用例模块污染；本地串联复跑 `tests/application/test_rtc_disabled.py` 与 `tests/test_media_lab_shutdown.py` 等 45 项用例全部通过。

### 其他验证与缺口
- 手工测试及结果：本次未连真机手工启动浏览器验证（本地已完成 FastAPI TestClient 路由/页面检查、JS 语法检查、wheel 打包产物检查及全量自动化测试）。
- 未执行或未通过的检查：无。
- 原因及影响：不涉及固件或真机协议修改。

## 历史关联与遗留事项

- 遗留事项：当前为短期屏蔽方案；后续重新优化并启用 RTC 时，需取消对应注释、恢复 `bundled-apps.json` 中的 19 个前端资源清单及 `pytest.mark.skip` / `test.skip` 用例，并移除或更新 `tests/application/test_rtc_disabled.py`。

## 后续变更

- 2026-12-31｜KID｜部分替代｜[以试验版本恢复 SDK 核心 RTC 接口](../../2026-12-31/2026-12-31_171500_KID_无Issue_以试验版本恢复SDK核心RTC接口/index.md)：在 `WatcheRobot_esp32` PR #432 完成 DesktopLink 全双工抗抖动优化后，按产品决策将 SDK 核心编程接口（`ApplicationRtc`、`ApplicationContext.rtc`、`WatcheRobot.resource_rtc_baseline`）以 **Experimental（试验版本）** 恢复启用，供受管全双工应用使用；本档案中关于隐藏 `examples/sdk_media_lab` 面板、移出 `bundled-apps.json` 19 个前端资源与停用 `examples/robot_intercom` 的结论继续适用。
