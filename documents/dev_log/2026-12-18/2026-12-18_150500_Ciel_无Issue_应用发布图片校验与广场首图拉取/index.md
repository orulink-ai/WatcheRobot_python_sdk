# 应用发布图片校验与广场首图拉取

## 基本信息

- 创建时间及时区：2026-12-18 15:05:00 +08:00（Asia/Shanghai）
- 建档作者：Ciel
- 参与者：Ciel / Antigravity
- 最后更新时间：2026-12-18 16:15:00 +08:00
- 关联 Issue / 需求：无Issue（应用广场卡片预览与 SDK 应用上传图片支持）
- 相关分支：`feat/app-images-and-marketplace-cover`
- 关联 PR：https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/178
- 涉及模块：`src/watcherobot/application/images.py`、`src/watcherobot/runtime/daemon/application/manifest.py`、`src/watcherobot/bundled-apps.json`、`src/watcherobot/distribution/{check.py,submit.py,marketplace.py,marketplace_icons.py,gitee_git.py,hf_marketplace.py,hf_publish.py,cli.py}`、`examples/sdk_media_lab/{app.json,assets/cover.png}`、`docs/application-marketplace/{distribution-contract.md,git-catalog.zh-CN.md}`、`tests/distribution/`
- 类型：功能
- 任务状态：已完成
- 交付状态：已提交并推送至 PR #178（等待 CI 全量验证与合入）

## 背景与目标

### 背景
经核对，`WatcheRobot_python_sdk` 最新提交 `779f43d`（PR #175）尚未实现应用展示图片上传与广场封面拉取。原有 `app.json` 仅支持小图标 `icon`，广场列表仅拉取 `icon_data_url`，且 `GiteeGitRepository` 单文件读取上限为 1 MiB。

### 目标
1. 在 `app.json` 中新增统一的 `images` 数组字段（默认第 1 张为广场封面，允许 1～5 张，不破坏存量无 `images` 老应用的解析、下载与安装兼容性）。
2. 本地开发与 `publish` 阶段不强行阻断缺图，但只要声明了 `images` 即严格校验：数量 1～5 张、大小写不敏感去重、安全 POSIX 相对路径（拦截 Windows 保留文件名）、无符号链接、磁盘真实文件名大小写一致、不被 `.watcherignore`/排除规则忽略、文件大小 `<= 5 MiB`、分辨率 `<= 4000 万像素`、真实 JPG/PNG/WebP 解码且扩展名与真实格式一致；Daemon 运行态启动应用（`daemon=True`）跳过广场图片二进制解码。
3. 在提交官方广场（`app submit`）时将 `images` 设为必填门禁（至少 1 张合法图片），逐张校验远端固定 commit 上图片可读且合法（Gitee/HF 超 5 MiB 统一归类为 `app_manifest_invalid`），并在自动生成的官方审核 PR 中展示全部图片预览。
4. 在 `load_official_marketplace` 中为每个包含 `images` 的应用拉取第 1 张图，使用 Pillow 压缩为可控体积的轻量 WebP 缩略图并以 `cover_data_url` 返回（总预算 8 MiB，独立于 `icon_data_url` 的 2 MiB 预算，单张失败优雅降级），同时 `GiteeGitRepository` 保留元数据 1 MiB 上限、仅对 JPG/PNG/WebP 图片放宽至 5 MiB。

### 范围与边界
- 本次包含：Python SDK 共享图片校验、清单校验、分发检查、投稿门禁与 PR 预览、广场首图拉取压缩、Gitee/HF 读取边界对齐、CLI 展示、官方示例 `examples/sdk_media_lab` 封面及 `bundled-apps.json` 同步、完整单元测试与分发合同/Git 合同文档更新。
- 本次不包含：修改桌面端 UI、修改 SDK 版本号、触发 PyPI 发布或改动其他子仓库。
- 必须保持的既有行为或约束：
  - `watcherobot.runtime.daemon` 不得导入 `watcherobot.distribution`（`test_daemon_boundary.py` 必须通过）。
  - 存量无 `images` 字段的官方广场老应用仍可正常读取、下载和安装。
  - `icon` 与 `icon_data_url` 既有行为和 2 MiB 预算保持不变。

### 验收标准
- [x] `app.json` 支持 `images` 字段，通过 schema 与本地文件严格校验（数量、去重、路径安全、Windows 保留名、大小写一致、忽略检查、扩展名与真实格式一致、5 MiB / 4000 万像素上限）。
- [x] `app submit` 强制要求至少 1 张合法图片，核对远端固定 commit 全部图片可读且有效，双平台超限报错码一致，并在审核 PR 中展示所有图片预览。
- [x] `load_official_marketplace` 对有 `images` 的应用返回 `images` 列表及压缩后的首图 `cover_data_url`，且 Gitee/HuggingFace 两侧均支持最高 5 MiB 图片。
- [x] `tests/test_bundled_apps.py`、分发与清单回归测试、改动模块 `mypy` 检查及 `git diff --check` 全部通过。

## 当前进展

- 已完成：核心实现、两轮双轴代码审查修复、`bundled-apps.json` CI 修复、正式文档与开发档案同步。
- 已验证：306 项核心回归与内置示例测试（含 45 项图片专项测试和 `test_bundled_apps.py`）全部通过，30 个相关源码文件 `mypy` 0 error，`git diff --check` 0 error。
- 尚未完成或验证：等待 PR #178 推送后的最新 GitHub Actions CI 全量跑完并人工合入。
- 下一步：在 PR #178 上确认 CI 全绿，准备合入。

## 关键发现与决策

1. **单一 `images` 数组优于拆分 `cover` + `images`**：第 1 张天然作为广场封面，其余作为详情配图，消除开发者和 AI Skill 在双字段间重复或错放图片的歧义。
2. **硬拦截仅置于 `submit`，运行态跳过图片解码**：`publish` 保持允许推送源码备份；`daemon=True` 启动应用时跳过广场图片二进制解码，避免拖慢运行态。
3. **像素上限调整为 4000 万像素（`MAX_APPLICATION_IMAGE_PIXELS = 40_000_000`）**：首轮审查设为 1600 万像素，二轮审查发现可能误伤 20–24 MP 手机照片（5 MiB 内合法照片），放宽至 4000 万像素兼顾防解压炸弹与真实拍照场景。
4. **Gitee 单文件上限按类型分流**：元数据文件继续保持 `_MAX_FILE_BYTES = 1 MiB` 合同不变，仅对 `.jpg/.jpeg/.png/.webp` 图片放宽至 `_MAX_IMAGE_FILE_BYTES = 5 MiB`。
5. **HF 远端读取有界且与 Gitee 报错码对齐**：抽出共享 `read_bounded_hf_file`；`hf_publish.py` 使用 `allow_oversize_sentinel=True`（严格最多读取 `5 MiB + 1` 字节），交由 `submit.py` 统一校验并返回 `ErrorCode.APP_MANIFEST_INVALID`，与 Gitee 行为完全一致；`hf_marketplace.py` 超 5 MiB 抛出 `HubInvalidResponse`，让广场封面优雅降级。
6. **共享校验模块解耦**：将图片路径与字节校验统一收口至 `src/watcherobot/application/images.py`，消除 `manifest.py` Middle Man 以及与 `marketplace_icons.py`、`gitee_git.py`、`hf_*.py` 的重复代码。
7. **官方示例 `examples/sdk_media_lab` 配套与内置打包清单同步**：补充 `assets/cover.png` 并同步登记到 `src/watcherobot/bundled-apps.json`，保持 `test_media_lab_publication.py` 与 `test_bundled_apps.py` 一致。

## 实际变更

- `src/watcherobot/application/images.py`：新增共享图片校验模块，统一维护 `MAX_APPLICATION_IMAGES=5`、`MAX_APPLICATION_IMAGE_BYTES=5 MiB`、`MAX_APPLICATION_IMAGE_PIXELS=40_000_000`、`IMAGE_SUFFIX_TO_FORMAT`、`WINDOWS_RESERVED_NAMES`，提供 `is_safe_relative_posix_path`、`parse_application_images`、`validate_application_image_bytes`、`validate_local_application_image`（支持相对根目录、捕获 POSIX 穿越普通文件的 `OSError`、隔离 Pillow `ValueError`）。
- `src/watcherobot/runtime/daemon/application/manifest.py`：允许可选字段 `images`，解析委托 `parse_application_images`；仅非 Daemon 模式（`not daemon`）调用 `validate_local_application_image`；`ApplicationManifestMetadata`、`ApplicationManifest` 及 `to_dict()` 增加 `images`。
- `src/watcherobot/distribution/check.py`：`ApplicationCheckResult` 增加 `images` 及 `to_dict()` 透出；`check_application` 核对所有声明的 `images` 均未被 `.watcherignore` 或排除规则过滤。
- `src/watcherobot/distribution/submit.py`：`_SUBMIT_REQUIRED_METADATA` 纳入 `"images"`；直接调用 `validate_application_image_bytes` 校验远端固定 commit 全部图片；`_catalog_pull_request_description` 增加 `Images` 表格行与 `## Preview images` 全部图片固定版本预览。
- `src/watcherobot/distribution/marketplace_icons.py`：抽出 `_read_safe_repo_file` 统一拉图骨架，新增 `MAX_CATALOG_COVER_BYTES`（8 MiB）、`MAX_COVER_THUMBNAIL_BYTES`（160 KiB）、`COVER_THUMBNAIL_MAX_EDGE`（640）、`cover_data_url`（复用 `validate_application_image_bytes` + Pillow 方向校正/等比缩放/WebP 自适应质量压缩）与 `read_marketplace_cover`。
- `src/watcherobot/distribution/marketplace.py`：`MarketplaceApplication` 增加 `images` 与 `cover_data_url`；`load_official_marketplace` 使用独立预算（剩余 >= 256 字节才拉图）仅拉取 `images[0]` 生成封面缩略图，失败优雅降级。
- `src/watcherobot/distribution/gitee_git.py`：保留元数据 1 MiB 上限，仅对受支持图片后缀放宽至 5 MiB。
- `src/watcherobot/distribution/hf_marketplace.py` & `hf_publish.py`：共享 `read_bounded_hf_file` 实现 5 MiB 有界读取并保持投稿超限错误码与 Gitee 一致。
- `src/watcherobot/distribution/cli.py`：`app check` 与 `app marketplace --details` 人工输出在存在 `images` 时展示图片列表。
- `examples/sdk_media_lab/{app.json,assets/cover.png}` & `src/watcherobot/bundled-apps.json`：补充封面图、清单声明及内置示例资源清单登记。
- `docs/application-marketplace/{distribution-contract.md,git-catalog.zh-CN.md}`：同步更新 `submit` 必填图片门禁及全部安全边界、PR 预览、`marketplace` 的 `images`/`cover_data_url` 与 Gitee 图片单文件上限说明。
- `tests/distribution/test_application_images.py` 及既有测试适配（`_publishing_fakes.py`、`test_check.py`、`test_download.py`、`test_firmware_application.py`、`test_gitee_regressions.py`、`test_marketplace.py`、`test_publish.py`、`test_submit.py`）。

## 过程材料索引

| 材料链接 | 用途 | 状态或适用范围 |
|---|---|---|
| `index.md` | 本次需求设计、TDD 记录、两轮审查修复与验证依据 | 已完成 |

## TDD 与验证

### Red：修改前
- 测试或复现方式：新建 `tests/distribution/test_application_images.py` 并运行 `.\.venv\Scripts\python.exe -m pytest tests/distribution/test_application_images.py`（带 `dulwich` 依赖路径）。
- 实际失败结果：`ImportError: cannot import name 'MAX_CATALOG_COVER_BYTES' from 'watcherobot.distribution.marketplace_icons'`（EXIT 2）。

### Green：实现后
- 初版全量分发与清单测试：`tests/distribution` + `test_application_manifest*.py` → **804 passed, 1 skipped, 0 failed**。
- 最终修复后回归：
  - `.\.venv\Scripts\python.exe -m pytest tests/test_bundled_apps.py tests/distribution/test_application_images.py tests/distribution/test_check.py tests/distribution/test_download.py tests/distribution/test_marketplace.py tests/distribution/test_marketplace_cli.py tests/distribution/test_marketplace_icons.py tests/distribution/test_publish.py tests/distribution/test_submit.py tests/distribution/test_submit_cli.py tests/distribution/test_gitee_regressions.py tests/distribution/test_gitee_git.py tests/distribution/test_gitee_public.py tests/distribution/test_hf_marketplace.py tests/distribution/test_hf_publish.py tests/distribution/test_daemon_boundary.py tests/distribution/test_distribution_entrypoint.py tests/distribution/test_distribution_docs.py tests/distribution/test_media_lab_publication.py tests/runtime/test_application_manifest.py tests/runtime/test_application_manifest_metadata.py -q` → **306 passed, 0 failed**
  - `.\.venv\Scripts\python.exe -m mypy src/watcherobot/application/images.py src/watcherobot/distribution src/watcherobot/runtime/daemon/application/manifest.py` → **Success: no issues found in 30 source files**
  - `git diff --check` → 退出码 0
- 测试环境：Windows + `WatcheRobot_python_sdk\.venv`（Python 3.13.5，附带 `.runtime\desktop-dev\win32-x64\venv\Lib\site-packages` 中的 `dulwich`）。

### Refactor：重构后
- 经两轮双轴 Review 后完成收口：抽离 `watcherobot.application.images` 消除 Middle Man 与重复逻辑，抽离 `read_bounded_hf_file` 与 `_read_safe_repo_file`，`test_daemon_boundary.py` 与 `test_distribution_entrypoint.py` 全部通过。

### 其他验证与缺口
- 全仓 `mypy src/watcherobot` 仅在无关文件 `src/watcherobot/voice/configuration.py:15` 因本机 Python 3.13 venv 未安装 `tomli` 报错，本次改动涉及的全部 30 个模块均通过 `mypy`。

## 变更记录

### 2026-12-18 15:15:00 +08:00｜Ciel
- 本次改动：完成 `app.json` 的 `images` 校验、`app submit` 必填图片与 PR 预览、`load_official_marketplace` 首图 WebP 缩略图拉取（`cover_data_url`）、`GiteeGitRepository` 单文件上限调整、`examples/sdk_media_lab` 封面补齐、文档更新与完整单元测试。
- 修改原因及决策变化：按确认规格落地，确保无兜底强校验位于 `submit` 阶段，广场列表同步拉取首图缩略图。
- 验证结果：全量分发与清单测试 804 passed / 1 skipped / 0 failed；改动模块 `mypy` 0 error；`git diff --check` 通过。
- 相关材料：`tests/distribution/test_application_images.py`、`docs/application-marketplace/distribution-contract.md`
- 尚存问题：待用户确认是否提交 commit / 推送 PR。

### 2026-12-18 15:56:00 +08:00｜Ciel
- 本次改动：完成首轮双轴（Standards + Spec）PR 初步审查并就地修复 6 项边界与安全问题，切出 `feat/app-images-and-marketplace-cover` 分支提交 `0683de3` 并创建 PR #178。
- 验证结果：134 项核心分发/清单/合同测试通过，29 个改动模块 `mypy` 0 error，`git diff --check` 通过。
- 相关材料：`tests/distribution/test_application_images.py`、`docs/application-marketplace/git-catalog.zh-CN.md`
- 尚存问题：待完成结构收口与大图适配器单测。

### 2026-12-18 16:00:00 +08:00｜Ciel
- 本次改动：抽离共享模块 `src/watcherobot/application/images.py`，补齐 Gitee/HF 1～5 MiB 图片适配器单测，提交 `a68111a` 并推送至 PR #178。
- 验证结果：284 项分发/清单/边界/文档测试全部通过，30 个改动模块 `mypy` 0 error，`git diff --check` 通过。
- 相关材料：`src/watcherobot/application/images.py`、`tests/distribution/test_application_images.py`
- 尚存问题：CI 暴露 `src/watcherobot/bundled-apps.json` 漏登记 `assets/cover.png`，二轮双轴审查发现若干边界与文档同步项。

### 2026-12-18 16:15:00 +08:00｜Ciel
- 本次改动：修复 CI `test_bundled_apps.py` 失败（在 `src/watcherobot/bundled-apps.json` 登记 `assets/cover.png`）并一次性修复二轮双轴 Review 全部发现：
  1. `images.py`：像素上限由 1600 万放宽至 4000 万（兼容 20–24 MP 手机照片）；`_reject_symlink` 捕获 `OSError` 防 POSIX 穿越普通文件异常逃逸；`validate_local_application_image` 规范化 `application_root`；修复默认 `error_type=ValueError` 与 Pillow 内部 `ValueError` 碰撞。
  2. `manifest.py` / `submit.py`：移除 `manifest.py` 中的 Middle Man 包装与冗余常量导出，`submit.py` 直接调用 `watcherobot.application.images.validate_application_image_bytes`。
  3. `hf_marketplace.py` / `hf_publish.py`：抽出共享 `read_bounded_hf_file`，`hf_publish.py` 使用 `allow_oversize_sentinel=True` 让 HF 与 Gitee 远端超 5 MiB 图片统一在 `submit` 返回 `ErrorCode.APP_MANIFEST_INVALID`。
  4. `marketplace_icons.py`：抽出 `_read_safe_repo_file`，`cover_data_url` 复用 `validate_application_image_bytes` 消除重复校验。
  5. 同步更新 `docs/application-marketplace/distribution-contract.md`、本开发档案及 4 项新增专项单测。
- 验证结果：含 `test_bundled_apps.py` 在内共 306 项测试全通过，30 个相关源码文件 `mypy` 0 error，`git diff --check` 通过。
- 相关材料：`src/watcherobot/bundled-apps.json`、`src/watcherobot/application/images.py`、`tests/distribution/test_application_images.py`
- 尚存问题：无阻断问题，待 PR #178 CI 全绿后合入。

## 后续变更

2026-12-21 · Codex · [广场默认封面回填测试契约](../../2026-12-21/2026-12-21_142811_Mr-KID-github_无Issue_广场封面回填测试契约/index.md) 补充默认分类模板引入后的回归断言。远端封面预算和图标预算仍独立核对。
