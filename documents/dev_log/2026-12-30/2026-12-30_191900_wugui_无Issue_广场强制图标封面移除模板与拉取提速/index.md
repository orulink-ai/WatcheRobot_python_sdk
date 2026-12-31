# 强制应用与固件上传图标封面、移除视觉模板并优化广场拉取性能

## 基本信息

- 创建时间及时区：2026-12-30 19:19:00 +08:00
- 建档作者：wugui
- 参与者：wugui
- 最后更新时间：2026-12-30 20:00:00 +08:00
- 关联 Issue / 需求：无Issue
- 相关分支：`feat/marketplace-mandatory-assets-and-fast-fetch`
- 关联 PR：https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/195
- 涉及模块：`watcherobot.distribution`、`watcherobot.firmware`、`watcherobot.project`
- 类型：功能 / 优化
- 任务状态：已完成
- 交付状态：已提 PR（准备合并）

## 背景与目标

### 背景
1. 此前 SDK 通过 `distribution/visual_templates.py` 与 `assets/templates/` 为缺失图标或封面的应用与固件回填默认模板，而发布与提交环节未强制校验 icon 与封面（应用 `publish` 未强制、`submit` 未强制 `icon`；固件 `publish` / `submit` 均未强制 `icon` 与 `cover`；`firmware.project.json` 与 `firmware prepare` 亦缺少 `cover` 传入支持）。
2. 广场拉取存在明显性能瓶颈：实测 5 应用 / 5 固件下，Gitee 冷缓存拉应用耗 16.0s，HuggingFace 拉应用耗 27.5s、拉固件耗 40.2s。根因包括无 `catalog_commit` 短路与不可变条目缓存、全串行拉取、HF 每文件重复 `repo_exists`+`repo_info` 校验、HF 固件图片未随 catalog `snapshot_download` 拉取且图片缓存键绑死易变的 `catalog_commit`、Gitee 全局锁串行且同一 commit 重复 3 次全树校验。

### 目标
1. 彻底删除 `visual_templates.py` 与 `assets/templates/` 默认视觉模板，以及应用/固件广场下发的 `visual_templates` / `visual_template_category` 回填与 `visual_templates` action。
2. 强制要求应用（`publish` / `submit`）必须包含非空且有效的 `icon` 与 `images`（封面）；强制要求固件（`publish` / `submit` / `inspect_publication`）必须包含非空且有效的 `icon_data_url` 与 `cover_data_url`（及目录 `icon_path` / `cover_path`），并补齐 `firmware.project.json` 与 `firmware prepare` 的 `cover` 支持。
3. 显著优化应用与固件广场拉取速度：`catalog_commit` 短路 + 不可变条目本地缓存 + 有限并发 + 修复固件图片缓存 key + HF 去除冗余校验并合并固件图片 snapshot + Gitee 按仓分锁与单次树读取。

### 范围与边界
- 本次包含：SDK 视觉模板清理、发布/提交强制图片校验、应用与固件广场缓存与并发加速、相关单测与基准验证。
- 本次不包含：修改线上已发布目录数据或破坏老版本本地已安装应用的加载运行；桌面端 UI 改动在配套 `WatcheRobot_client` 分支 `feat/marketplace-visuals-no-joby-and-fast-fetch` 完成。
- 必须保持的既有行为或约束：匿名只读校验与安全路径/大小边界不可放宽；历史目录条目若缺图读取时不崩溃，仅留空不补模板。

### 验收标准
- [x] `visual_templates.py` 与 `assets/templates/` 已彻底删除，广场返回不再包含 `visual_templates` / `visual_template_category`。
- [x] 应用 `publish` / `submit` 缺少有效 `icon` 或 `images` 时明确报错拒绝；固件 `publish` / `submit` 缺少有效 `icon` 或 `cover` 时明确报错拒绝；`firmware.project.json` 与 `firmware prepare` 支持 `cover`。
- [x] 应用与固件广场拉取支持 `catalog_commit` 短路、条目级不可变缓存、并发读取与 HF 固件同批 snapshot 图片读取；实测二次刷新 < 1s，冷拉取显著下降。
- [x] 相关 pytest 与 mypy 全量通过。

## 当前进展

- 已完成：视觉模板彻底删除、应用/固件强制上传图标封面校验、`firmware.project.json` 与 `firmware prepare` 的 `cover` 支持、应用与固件广场拉取性能优化（缓存短路 + 条目缓存 + 有限并发 + 固件图片缓存键修复 + Gitee 按仓分锁/批量读取 + HF 校验去重与同批 snapshot 读取）、全部单测更新与新增、真实线上延迟基准复测。
- 已验证：`pytest tests/distribution tests/firmware` 全量通过、`mypy src/watcherobot` 147 文件 0 错误、`git diff --check` 通过、Gitee/HF 实测冷热耗时达标。
- 尚未完成或验证：等待用户指示后再 commit / push。
- 下一步：与配套桌面端分支 `feat/marketplace-visuals-no-joby-and-fast-fetch` 一并交付审查。

## 关键发现与决策

- 保持 `ApplicationManifest.load()` 对本地已有老应用的兼容性，在 `publish_application`、`submit_application`、`inspect_publication`、`FirmwarePlatform.publish/submit` 阶段强制要求非空且合法的 icon 与 cover。
- 固件图片缓存键改为绑定不可变资源位置（`provider + target_repo_id + (firmware_id/version or repo_commit) + rel_path`）而非易变的 `catalog_commit`，避免单条更新导致全量固件图片缓存失效。

## 实际变更

- **删除视觉模板资产与逻辑**：
  - 删除 `src/watcherobot/distribution/visual_templates.py`、`src/watcherobot/distribution/assets/templates/`（36 张 `.webp` + `templates.json`）及 `tests/distribution/test_visual_templates.py`。
  - `src/watcherobot/distribution/marketplace.py` 与 `src/watcherobot/firmware/operations.py`：移除 `visual_templates` / `visual_template_category` 字段回填与 `visual_templates` action；历史缺图条目保持空值且不崩溃。
- **强制图标与封面上传校验**：
  - `src/watcherobot/distribution/marketplace_icons.py`：新增 `validate_application_icon_bytes`（支持 PNG/JPEG/WebP/GIF/SVG，最高 5 MiB），并在 `read_marketplace_icon` 对超过 256 KiB 的光栅图标执行缩图编码兜底。
  - `src/watcherobot/distribution/check.py`、`publish.py`、`submit.py`：校验应用 `icon` 与 `images` 均非空、存在于发布文件集且通过图片格式校验；移除 `"Default WatcherRobot icon"` PR 默认文案。
  - `src/watcherobot/firmware/publication.py`、`platforms.py`、`cli.py`、`src/watcherobot/project/model.py`：`inspect_publication` 强制校验 `icon_data_url` 与 `cover_data_url`；`FirmwarePlatform.submit` 强制校验 `icon_path` 与 `cover_path`；`firmware.project.json` 新增 `cover` 字段映射，`firmware prepare` 新增 `--icon` / `--cover` 参数。
- **应用与固件广场拉取性能优化**：
  - `src/watcherobot/distribution/gitee_git.py`：新增 `supports_marketplace_cache = True`、`latest_catalog_commit()`、`read_public_catalog_directory_with_assets()`、`read_repository_files()`，并将全局单锁细化为按仓锁 `_repo_lock()` + 独立 `.prune.lock`。
  - `src/watcherobot/distribution/hf_marketplace.py`：新增 `supports_marketplace_cache = True`、`latest_catalog_commit()`、`read_catalog_snapshot_assets()`、`read_public_catalog_directory_with_assets()`，并在 `read_repository_file()` 中通过线程安全的 `_verified_space_commits` 消除同 commit 重复 `repo_exists` / `repo_info` 校验。
  - `src/watcherobot/distribution/marketplace.py`：新增 `default_marketplace_cache_root()`、`catalog_commit` 快照短路（`snapshot.json`）、不可变条目磁盘缓存（`entries/<sha>.json`）、有界 `ThreadPoolExecutor` 并发读取与批量文件读取。
  - `src/watcherobot/firmware/operations.py`：修复目录托管图片（`firmwares/<id>/assets/<ver>/*`）缓存键，去除易变 `catalog_commit` 绑定；新增 `marketplace_snapshot.json` 短路（遵守 `.invalid` 与 `_UNSAFE_CATALOGS` 校验并在测试 monkeypatch 时自动回退）、复用 catalog 同批预加载图片资产并采用 `ThreadPoolExecutor` 并发解析。
- **测试更新与新增**：
  - 新增 `tests/distribution/test_marketplace_fast_fetch_and_assets.py`，并更新 `tests/distribution/{_publishing_fakes,test_application_images,test_marketplace,test_publish,test_submit,test_firmware_installation,test_firmware_application,test_firmware_operations,test_firmware_platform}.py` 与 `tests/firmware/test_firmware_cover.py`。

## TDD 与验证

### Red：修改前
- 基线实测（2026-12-30，5 应用 / 5 固件）：
  - Gitee 应用冷缓存：15999 ms；热缓存：996 ms
  - HF 应用：27534 ms
  - HF 固件：40199 ms

### Green：实现后
- 自动化测试（环境：`D:\Soft\Anaconda3\all\envs\watcherobot\python.exe`，Python 3.11.18）：
  - `PYTHONPATH=src python -m pytest tests/distribution tests/firmware -q`：全量通过（`PYTEST_EXIT=0`）。
  - `PYTHONPATH=src python -m mypy src/watcherobot`：`Success: no issues found in 147 source files`（`MYPY_EXIT=0`）。
  - `git diff --check`：通过（`0`）。
- 实测性能复测（同网络环境，5 应用 / 5 固件）：
  - Gitee 应用冷缓存：`15999 ms` → **`6674 ms`**；热刷新：`996 ms` → **`378 ms`**
  - Gitee 固件冷缓存：**`736 ms`**；热刷新：**`320 ms`**
  - HF 应用冷缓存：`27534 ms` → **`2644 ms`**；热刷新：**`289 ms`**
  - HF 固件冷缓存：`40199 ms` → **`630 ms`**；热刷新：**`272 ms`**

## 变更记录

### 2026-12-30 19:19:00 +08:00｜wugui
- 本次改动：创建功能分支 `feat/marketplace-mandatory-assets-and-fast-fetch` 并建档。
- 修改原因及决策变化：与用户对齐 5 项桌面端与 SDK 改造方案。
- 验证结果：基线性能已实测记录。
- 相关材料：无
- 尚存问题：待实现。

### 2026-12-30 19:45:00 +08:00｜wugui
- 本次改动：完成视觉模板彻底删除、应用/固件强制 icon 与封面校验、`firmware.project.json`/`firmware prepare` 封面支持，以及应用与固件广场拉取并发/缓存/短路优化。
- 修改原因及决策变化：确保开发者必须上传真实 icon 与封面，并消除 Gitee/HF 广场拉取的串行与重复校验瓶颈；同时兼容本地既有应用运行与历史缺图目录安全读取。
- 验证结果：`pytest tests/distribution tests/firmware` 全量通过、`mypy src/watcherobot` 147 文件 0 错误、线上延迟冷/热实测大幅降低、`git diff --check` 通过。
- 相关材料：配套桌面端档案 `WatcheRobot_client/documents/dev_log/2026-12-30/2026-12-30_191900_wugui_无Issue_固件封面映射弹窗修复去JOBY去模板与提速/index.md`
- 尚存问题：未 commit / push，待用户确认后提交；线上既有历史目录条目仍由各自作者按新规范补传后重新提交。

### 2026-12-30 19:50:00 +08:00｜wugui
- 本次改动：代码审查补修——`marketplace.py` 批量读图前通过 `is_safe_relative_posix_path` 过滤路径并在批量异常时回退逐文件读取；`firmware/operations.py` 并发写图片缓存改为临时文件 + `os.replace` 原子写入，并在 `marketplace_snapshot.json` 短路前校验 `catalog.json` 存在。
- 修改原因及决策变化：消除非法/超限图标路径拖累封面读取、并发写图缓存非原子以及仅存快照缺 `catalog.json` 导致后续下载异常的边界隐患。
- 验证结果：复跑 `pytest tests/distribution tests/firmware`、`mypy src/watcherobot` 与 `git diff --check` 全部通过。
- 相关材料：无
- 尚存问题：准备提交并推送 PR。

### 2026-12-30 20:00:00 +08:00｜wugui
- 本次改动：按 PR #195 Luxiao 自动审查意见补充加固——① `gitee_git.py` 的 `_prune()` 在删除条目前以非阻塞 `_repo_lock(timeout=0)` 防并发删活跃目录，并恢复超时 `.fetch-*` 残留目录及过期空锁清理；② `marketplace_icons.py` 对 GIF 图标改用 PIL 真实解码校验，拒绝伪造魔数；③ `marketplace.py` 增加缓存文件 8 MiB 读取上限与 `entries/` 128 条 LRU 淘汰并提取常量 `_MIN_COVER_BUDGET_BYTES`；④ `firmware/operations.py` 固件快照短路增加 `watcherobot_version` 校验与 8 MiB 读取上限；⑤ 补齐对应单测回归。
- 修改原因及决策变化：消除自动审查指出的并发 prune 竞态、崩溃残留泄漏、GIF 校验绕过与缓存无限增长隐患。
- 验证结果：复跑 `pytest tests/distribution tests/firmware`、`mypy src/watcherobot` 与 `git diff --check` 全部通过。
- 相关材料：PR #195（https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/195）
- 尚存问题：推送后等待 CI 全绿执行合并。

## 关联历史

- 关系类型：部分替代
- 原档案链接：[2026-12-23_115000_orulink-wugui_无Issue_SDK审查修复与广场模板去重](../../2026-12-23/2026-12-23_115000_orulink-wugui_无Issue_SDK审查修复与广场模板去重/index.md)
- 关联原因：原方案采用 SDK `visual_templates` 分类默认模板去重回填；本次需求改为强制上传封面与 icon，SDK 与桌面端彻底不再提供默认视觉模板。
- 具体影响范围：移除 `visual_templates` 去重回填与模板资产，其他审查修复保持不变。
- 原档案反向链接是否已补充：是

## 后续变更
