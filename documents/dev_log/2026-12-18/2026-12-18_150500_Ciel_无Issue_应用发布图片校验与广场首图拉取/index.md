# 应用发布图片校验与广场首图拉取

## 基本信息

- 创建时间及时区：2026-12-18 15:05:00 +08:00（Asia/Shanghai）
- 建档作者：Ciel
- 参与者：Ciel / Antigravity
- 最后更新时间：2026-12-18 16:00:00 +08:00
- 关联 Issue / 需求：无Issue（应用广场卡片预览与 SDK 应用上传图片支持）
- 相关分支：`feat/app-images-and-marketplace-cover`
- 关联 PR：https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/178
- 涉及模块：`src/watcherobot/application/images.py`、`src/watcherobot/runtime/daemon/application/manifest.py`、`src/watcherobot/distribution/{check.py,submit.py,marketplace.py,marketplace_icons.py,gitee_git.py,hf_marketplace.py,hf_publish.py,cli.py}`、`examples/sdk_media_lab/{app.json,assets/cover.png}`、`docs/application-marketplace/{distribution-contract.md,git-catalog.zh-CN.md}`、`tests/distribution/`
- 类型：功能
- 任务状态：已完成
- 交付状态：已提交并推送 PR #178

## 背景与目标

### 背景
经核对，`WatcheRobot_python_sdk` 最新提交 `779f43d`（PR #175）尚未实现应用展示图片上传与广场封面拉取。原有 `app.json` 仅支持小图标 `icon`，广场列表仅拉取 `icon_data_url`，且 `GiteeGitRepository` 单文件读取上限为 1 MiB。

### 目标
1. 在 `app.json` 中新增统一的 `images` 数组字段（默认第 1 张为广场封面，允许 1～5 张，不破坏存量无 `images` 老应用的解析、下载与安装兼容性）。
2. 本地开发与 `publish` 阶段不强行阻断缺图，但只要声明了 `images` 即严格校验：数量 1～5 张、大小写不敏感去重、安全 POSIX 相对路径、无符号链接、磁盘真实文件名大小写一致、不被 `.watcherignore`/排除规则忽略、文件大小 `<= 5 MiB`、真实 JPG/PNG/WebP 解码校验。
3. 在提交官方广场（`app submit`）时将 `images` 设为必填门禁（至少 1 张合法图片），逐张校验远端固定 commit 上图片可读且合法，并在自动生成的官方审核 PR 中展示全部图片预览。
4. 在 `load_official_marketplace` 中为每个包含 `images` 的应用拉取第 1 张图，使用 Pillow 压缩为可控体积的轻量 WebP 缩略图并以 `cover_data_url` 返回（总预算 8 MiB，独立于 `icon_data_url` 的 2 MiB 预算，单张失败优雅降级），同时将 `GiteeGitRepository` 单文件上限对齐为 5 MiB。

### 范围与边界
- 本次包含：Python SDK 清单校验、分发检查、投稿门禁与 PR 预览、广场首图拉取压缩、Gitee Git 单文件上限对齐、CLI 展示、官方示例 `examples/sdk_media_lab` 配套封面、完整单元测试与分发合同文档更新。
- 本次不包含：修改桌面端 UI、修改 SDK 版本号、触发 PyPI 发布或改动其他子仓库。
- 必须保持的既有行为或约束：
  - `watcherobot.runtime.daemon` 不得导入 `watcherobot.distribution`（`test_daemon_boundary.py` 必须通过）。
  - 存量无 `images` 字段的官方广场老应用仍可正常读取、下载和安装。
  - `icon` 与 `icon_data_url` 既有行为和 2 MiB 预算保持不变。

### 验收标准
- [x] `app.json` 支持 `images` 字段，通过 schema 与本地文件严格校验（数量、去重、路径安全、大小写一致、忽略检查、真实图像解码、5 MiB 上限）。
- [x] `app submit` 强制要求至少 1 张合法图片，核对远端固定 commit 全部图片可读且有效，并在审核 PR 中展示所有图片预览。
- [x] `load_official_marketplace` 对有 `images` 的应用返回 `images` 列表及压缩后的首图 `cover_data_url`，且 Gitee/HuggingFace 两侧均支持最高 5 MiB 源图。
- [x] 全量 `tests/distribution` 与清单回归测试、改动模块 `mypy` 检查及 `git diff --check` 全部通过。

## 当前进展

- 已完成：全部源码实现、测试补齐、示例应用补图、正式分发合同文档更新。
- 已验证：804 passed / 1 skipped / 0 failed（含 37 项新增专项单测），29 个核心模块 `mypy` 0 error，`git diff --check` 0 error。
- 尚未完成或验证：尚未提交 Git commit 或推送 PR（待用户授权）。
- 下一步：向用户汇报实现与验证结果，确认是否切分支提交。

## 关键发现与决策

1. **单一 `images` 数组优于拆分 `cover` + `images`**：第 1 张天然作为广场封面，其余作为详情配图，消除开发者和 AI Skill 在双字段间重复或错放图片的歧义。
2. **硬拦截仅置于 `submit`**：`publish` 保持允许推送半成品源码备份，但只要声明了 `images` 即在 `load`/`check`/`publish` 中做完整性校验，避免无意义上传损坏或被忽略的图片。
3. **广场列表仅拉取 `images[0]` 并压缩为轻量 WebP 缩略图（`cover_data_url`）**：长边不超过 640px、单张编码上限 160 KiB、总预算 8 MiB 且与 `icon_data_url` 预算隔离，兼顾清晰度与列表响应体积。
4. **Gitee 单文件上限对齐**：`GiteeGitRepository._MAX_FILE_BYTES` 放宽至 5 MiB，与 `MAX_APPLICATION_IMAGE_BYTES` 对齐，确保国内源读取 1～5 MiB 封面图时不会失败。
5. **官方示例 `examples/sdk_media_lab` 配套补齐**：该示例由 `test_media_lab_publication.py` 校验投稿就绪度，补充匹配其 `icon.svg` 视觉风格的 `assets/cover.png` 并登记于 `app.json`。

## 实际变更

- `src/watcherobot/runtime/daemon/application/manifest.py`：允许可选字段 `images`；新增 `MAX_APPLICATION_IMAGES=5`、`MAX_APPLICATION_IMAGE_BYTES=5 MiB`、`_parse_images`、`validate_application_image_bytes`、`_validate_local_image`（防符号链接逃逸、磁盘真实大小写核对、Pillow 真实 JPG/PNG/WebP 解码校验）；`ApplicationManifestMetadata`、`ApplicationManifest` 及 `to_dict()` 增加 `images`。
- `src/watcherobot/distribution/check.py`：`ApplicationCheckResult` 增加 `images` 及 `to_dict()` 透出；`check_application` 核对所有声明的 `images` 均未被 `.watcherignore` 或排除规则过滤。
- `src/watcherobot/distribution/submit.py`：`_SUBMIT_REQUIRED_METADATA` 纳入 `"images"`；`submit_application` 逐张拉取并调用 `validate_application_image_bytes` 校验远端固定 commit 上的全部图片；`_catalog_pull_request_description` 增加 `Images` 表格行与 `## Preview images` 全部图片固定版本预览。
- `src/watcherobot/distribution/marketplace_icons.py`：抽出 `_is_safe_repo_path`，新增 `MAX_CATALOG_COVER_BYTES`（8 MiB）、`MAX_COVER_THUMBNAIL_BYTES`（160 KiB）、`COVER_THUMBNAIL_MAX_EDGE`（640）、`cover_data_url`（Pillow 方向校正 + 等比缩放 + WebP 自适应质量压缩）与 `read_marketplace_cover`。
- `src/watcherobot/distribution/marketplace.py`：`MarketplaceApplication` 增加 `images` 与 `cover_data_url`；`load_official_marketplace` 使用独立预算仅拉取 `images[0]` 生成封面缩略图，失败优雅降级。
- `src/watcherobot/distribution/gitee_git.py`：`_MAX_FILE_BYTES` 从 1 MiB 提升至 5 MiB。
- `src/watcherobot/distribution/cli.py`：`app check` 与 `app marketplace --details` 人工输出在存在 `images` 时展示图片列表。
- `examples/sdk_media_lab/{app.json,assets/cover.png}`：补充封面图并在清单声明 `images`。
- `docs/application-marketplace/distribution-contract.md`：同步更新 `submit` 必填图片门禁、PR 预览及 `marketplace` 的 `images`/`cover_data_url` 合同说明。
- `tests/distribution/test_application_images.py` 及既有测试适配（`_publishing_fakes.py`、`test_check.py`、`test_download.py`、`test_firmware_application.py`、`test_gitee_regressions.py`、`test_marketplace.py`、`test_publish.py`、`test_submit.py`）。

## 过程材料索引

| 材料链接 | 用途 | 状态或适用范围 |
|---|---|---|
| `index.md` | 本次需求设计、TDD 记录与验证依据 | 已完成 |

## TDD 与验证

### Red：修改前
- 测试或复现方式：新建 `tests/distribution/test_application_images.py`（37 个用例）并运行 `.\.venv\Scripts\python.exe -m pytest tests/distribution/test_application_images.py`（带 `dulwich` 依赖路径）。
- 预期行为：因未实现 `cover_data_url` / `read_marketplace_cover` / `images` 校验而失败。
- 实际失败结果：`ImportError: cannot import name 'MAX_CATALOG_COVER_BYTES' from 'watcherobot.distribution.marketplace_icons'`（EXIT 2）。

### Green：实现后
- 执行命令：
  - `.\.venv\Scripts\python.exe -m pytest tests/distribution/test_application_images.py -v` → **37 passed**
  - `.\.venv\Scripts\python.exe -m pytest tests/distribution tests/runtime/test_application_manifest.py tests/runtime/test_application_manifest_metadata.py -q --tb=short` → **804 passed, 1 skipped, 0 failed**
  - `.\.venv\Scripts\python.exe -m mypy src/watcherobot/distribution src/watcherobot/runtime/daemon/application/manifest.py` → **Success: no issues found in 29 source files**
  - `git diff --check` → 退出码 0（无空白/换行格式错误）
- 测试环境：Windows + `WatcheRobot_python_sdk\.venv`（Python 3.13.5，附带 `.runtime\desktop-dev\win32-x64\venv\Lib\site-packages` 中的 `dulwich`）。

### Refactor：重构后
- 共享校验逻辑已收口：图片字节校验统一复用 `manifest.validate_application_image_bytes`，路径校验统一复用 `marketplace_icons._is_safe_repo_path`，未引入守护进程到分发层的反向依赖（`test_daemon_boundary.py` 通过）。

### 其他验证与缺口
- 全仓 `mypy src/watcherobot` 仅在无关文件 `src/watcherobot/voice/configuration.py:15` 因本机 Python 3.13 venv 未安装 `tomli` 报错，本次改动涉及的全部 29 个模块均通过 `mypy`。

## 变更记录

### 2026-12-18 15:15:00 +08:00｜Ciel
- 本次改动：完成 `app.json` 的 `images` 校验、`app submit` 必填图片与 PR 预览、`load_official_marketplace` 首图 WebP 缩略图拉取（`cover_data_url`）、`GiteeGitRepository` 5 MiB 单文件读取上限对齐、`examples/sdk_media_lab` 封面补齐、文档更新与完整单元测试。
- 修改原因及决策变化：按确认规格落地，确保无兜底强校验位于 `submit` 阶段，广场列表同步拉取首图缩略图。
- 验证结果：全量分发与清单测试 804 passed / 1 skipped / 0 failed；改动模块 `mypy` 0 error；`git diff --check` 通过。
- 相关材料：`tests/distribution/test_application_images.py`、`docs/application-marketplace/distribution-contract.md`
- 尚存问题：待用户确认是否提交 commit / 推送 PR。

### 2026-12-18 15:56:00 +08:00｜Ciel
- 本次改动：完成双轴（Standards + Spec）PR 初步审查并就地修复 6 项边界与安全问题：
  1. `manifest.py`：Daemon 运行态加载（`daemon=True`）跳过广场图片二进制解码，解耦运行启动与展示素材；增加 1600 万像素上限（`MAX_APPLICATION_IMAGE_PIXELS`）防解压炸弹；补齐 Windows 保留设备名检查与后缀-真实格式一致性校验。
  2. `marketplace_icons.py` / `marketplace.py`：封面转码同步校验 1600 万像素上限、补齐 `PA/RGBa` 透明模式与 DEL 字符过滤、设置最小剩余封面预算阈值（256 字节）避免无效拉图转码。
  3. `gitee_git.py` & `docs/application-marketplace/git-catalog.zh-CN.md`：保留元数据单文件 1 MiB 上限，仅对 `.jpg/.jpeg/.png/.webp` 图片放宽至 5 MiB，并同步文档合同。
  4. `hf_marketplace.py` & `hf_publish.py`：单文件读取改为 5 MiB 有界读取，避免远端超大文件无限载入内存。
  5. `tests/distribution/test_application_images.py`：补充上述 6 项审查修复的专项单测（增至 41 项）。
- 验证结果：134 项核心分发/清单/合同测试通过，29 个改动模块 `mypy` 0 error，`git diff --check` 通过；切出分支 `feat/app-images-and-marketplace-cover` 提交并创建 PR。
- 相关材料：`tests/distribution/test_application_images.py`、`docs/application-marketplace/git-catalog.zh-CN.md`
- 尚存问题：无阻断问题；后续可按需在 `WatcheRobot_client` 接入 `cover_data_url` 渲染卡片。

### 2026-12-18 16:00:00 +08:00｜Ciel
- 本次改动：完成 PR #178 Review 剩余结构与测试覆盖收尾：
  1. 抽出共享模块 `src/watcherobot/application/images.py`，收口图片常量、安全相对路径校验与二进制解码校验，消除 `manifest.py` 职责混杂（Divergent Change）及与 `marketplace_icons.py`、`gitee_git.py`、`hf_*.py` 之间的常量/路径重复（Duplicated Code），同时保持守护进程与分发层边界清晰。
  2. 在 `tests/distribution/test_application_images.py` 补齐 `GiteeRepository`、`HuggingFacePublishHubClient`、`HuggingFaceMarketplaceHubClient` 对 1～5 MiB 图片上传与读回/转码的适配器级单测。
- 验证结果：284 项分发/清单/边界/文档测试全部通过，30 个改动模块 `mypy` 0 error，`git diff --check` 通过。
- 相关材料：`src/watcherobot/application/images.py`、`tests/distribution/test_application_images.py`
- 尚存问题：待等待 PR #178 CI 全量检查完成并人工合入。
