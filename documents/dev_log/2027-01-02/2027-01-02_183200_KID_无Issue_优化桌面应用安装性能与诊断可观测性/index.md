# 优化桌面应用安装性能（Windows / macOS）

## 基本信息

- 创建时间及时区：2027-01-02 18:32:00 +08:00
- 建档作者：KID
- 参与者：KID、Antigravity
- 最后更新时间：2027-01-02 21:05:00 +08:00
- 关联 Issue / 需求：无Issue（用户现场排查 Windows 安装 `com.orulink.expression_lab` 耗时约 86–95s 并要求同步优化 macOS）
- 相关分支：`perf/app-install-speed-20270102`（基于 `main` `93eef30`，并已合入最新 `origin/main` `61e97fd` PR #207，隔离工作树 `.worktrees/app-install-perf-sdk`）
- 关联 PR：https://github.com/orulink-ai/WatcheRobot_python_sdk/pull/206
- 涉及模块：`src/watcherobot/runtime/bundle_verification.py`、`src/watcherobot/runtime/repository.py`、`src/watcherobot/runtime/frozen_entry.py`、`src/watcherobot/distribution/install.py`、`pyproject.toml`、`tests/test_release.py`、`docs/shared-runtime.zh-CN.md`、`CHANGELOG.md`
- 类型：性能优化 / 重构
- 任务状态：已通过本地 CI（已逐项落地 Codex 与陆骁审查意见并合入最新 `main`，已推送触发远端 Linux CI 与复审）
- 交付状态：已推送至 PR #206，等待远端复审与 Linux POSIX 用例确认后合并至 `main`

## 背景与目标

### 背景
在 Windows 实测安装 `Watcher Expression Lab`（`app.json` 仅声明 `fastapi`、`uvicorn`）耗时约 86 秒（算上点击与 `trash` 清理约 95 秒）。通过落盘时间戳、本机基准测量与源码核对定位三大瓶颈：
1. **Runtime 准备阶段重复全树 SHA-256 校验 8 遍（占 ~57s）**：`_prepare_runtime` 先后调用两次无缓存 `_load_runtime`；`prepare_bundle` 内 `verified_digest` 在缓存未命中与 `.staging-<uuid>` 上各做 `tree_stamp -> bundle_digest -> tree_stamp` 3 遍单线程读取，并留下孤儿 `.staging` receipt。Windows 实测单线程遍历 2,767 文件 / 121 MB 需 `10.58s`（首次冷读叠加 Defender 达 `64.25s`），8 线程并发降至 `1.09s`。
2. **`esptool` 核心依赖拖累应用 `.venv`（占 ~21.3s）**：`pyproject.toml` 将 `esptool>=4.8,<6` 列为必选依赖，导致每个应用安装都在 `uv pip install` 中从 sdist 构建 `esptool` 并连带安装 `cryptography`、`pygments`、`rich`、`esp-pylib`、`intelhex`、`reedsolo` 等 11 个应用不需要的包。实际仅 `frozen_entry.py --maintenance-esptool` 按需导入，且桌面构建脚本已显式安装 `esptool`。
3. **CN 区域直连 `pypi.org`（占 ~25s）**：`install.py` 禁用系统配置后未给 `provider == "gitee"`（CN 区域）提供国内 PyPI 镜像，Windows 与 macOS 国内用户均直连海外 `pypi.org`。

### 目标
- 保持既有完整性安全防线（含 `6700b89` 内容指纹防碰撞、符号链接边界、macOS 可执行位 `0o111` 与不可读子树拒止）与全部既有测试不变。
- 将 Runtime 校验改为有界多线程并发，并消除 `verified_digest` 缓存未命中 3 遍重复读、`.staging` 孤儿 receipt 和 `_prepare_runtime` 的二次全树重扫（Windows / macOS 同步生效）。
- 将 `esptool>=4.8,<6` 移至 `[project.optional-dependencies] maintenance`（同时纳入 `test`），零破坏瘦身应用 `.venv`。
- 为 `provider == "gitee"` 的 `uv pip install` 增加国内 PyPI 镜像（主源阿里云镜像，失败自动回退官方 PyPI；支持 `WATCHER_PIP_INDEX_URL` 覆盖且严格校验 `https://` 无凭据），Windows / macOS 共用同一逻辑。

### 范围与边界
- 本次包含：SDK Runtime 校验与发布优化、应用依赖安装国内镜像回退、`esptool` 移至 `maintenance` extra、配套单元测试与 Windows 实测验证。
- 本次不包含：修改 Daemon 业务路由；移除外部 PyPI 用户依赖的 `dulwich`/`huggingface-hub`/`bleak`/`av`；自动提交/推送/发布。
- 必须保持的既有行为或约束：Daemon 业务路由不变；`bundle_digest` 与 `_runtime_tree_sha256` 算法摘要逐字节兼容；不向进度事件或错误消息泄露镜像 URL 或本地路径。

### 验收标准
- [x] 新增 7 项 Red 测试先复现多遍读取、孤儿 `.staging` receipt、重复 `_load_runtime`、`esptool` 核心依赖及缺少 CN 镜像回退。
- [x] 实现后新增测试、runtime/distribution/routing/maintenance 回归测试与全量 `mypy src/watcherobot` 全部通过。
- [x] Windows 本机实测真实 2,767 文件 / 121 MB `app-runtime` 校验与发布耗时显著下降，且冷缓存阿里云镜像 `uv` 解析验证通过。
- [x] 跨平台逻辑覆盖 Windows（NTFS `ChangeTime`、长路径）与 macOS/POSIX（符号链接、`0o111` 权限位、`st_ctime_ns`）。

## 当前进展

- 已完成：Red 测试、4 个核心文件实现、SDK 回归测试与全量 `mypy`、真实 2,767 文件 Windows 基准对比、新版无 `esptool` wheel 构建与冷缓存阿里云镜像实测。
- 已验证：SDK 回归 149 项通过（4 项仅 POSIX 条件跳过）、`mypy` 149 个源文件 0 错误、桌面 `assertSdkDesktopCapabilities` 预检通过、`git diff --check` 归零。
- 尚未完成或验证：macOS 真机全链路安装实测；是否提交/推送/合入待用户确认。

## 关键发现与决策

- **为何保留内容指纹并改为并发单遍**：历史提交 `6700b89` 引入内容指纹防同大小改写并恢复时间戳碰撞（由 `test_colliding_change_metadata_cannot_reuse_verification` 锁定）。因此不退回纯元数据缓存，而是将 `tree_stamp`/`bundle_digest`/`_runtime_tree_sha256` 改为有界多线程并发（最多 8 线程、峰值预读缓冲 `<= 8 MiB`），在缓存未命中及 `.staging` 校验时单遍同算 `digest` + `stamp`（叠加 `fstat` 防 TOCTOU 替换与前后元数据快照守卫），并去掉 `prepare_bundle` 之后重复的 `_load_runtime(published)`。
- **为何本次只拆 `esptool`**：桌面打包脚本（`build-bundled-server.mjs`、`setup-server-python.mjs`）均已显式安装 `esptool>=4.8,<6`，且 `frozen_entry.py` 已按需懒导入，移入 `maintenance` extra（同时纳入 `test`）对 CI、桌面打包与 PyPI 用户零破坏；其余如 `av`/`dulwich`/`huggingface-hub`/`bleak` 若贸然移出默认依赖可能破坏 PyPI `pip install watcherobot` 或已上架音视频/RTC 应用。

## 实际变更

- `src/watcherobot/runtime/bundle_verification.py`：引入有界多线程并发 `tree_stamp`、`compute_bundle_digest`、单遍 `digest_and_stamp` 与 `verify_staged_bundle`；`verified_digest` 先查 receipt 再决定是否读内容，缓存未命中走单遍并发哈希；保留自定义/monkeypatched `compute` 的原契约。
- `src/watcherobot/runtime/repository.py`：`bundle_digest` 复用并发实现；`prepare_bundle` 使用 `verify_staged_bundle` 校验 `.staging`，消除 2 遍多余读取和孤儿 `.verification/<uuid>.json` 文件。
- `src/watcherobot/distribution/install.py`：`_runtime_tree_sha256` 改用 `os.scandir` + 有界多线程并发预读；`_prepare_runtime` 在 `prepare_bundle` 后通过 `_bind_published_runtime` 复核清单与路径而不再重扫 2,767 文件；为 `provider == "gitee"` 增加 `CN_PYPI_MIRROR_INDEX_URL`（`https://mirrors.aliyun.com/pypi/simple/`）并在 `SystemApplicationEnvironmentRunner` 中自动回退官方 PyPI，同时支持校验后的 `WATCHER_PIP_INDEX_URL` 覆盖。
- `pyproject.toml`：将 `esptool>=4.8,<6` 从 `[project].dependencies` 移至 `[project.optional-dependencies].maintenance` 并包含在 `test` 中。
- `tests/test_release.py`：扩展 `test_release_minimum_dependency_pins_satisfy_runtime_requirements` 同时读取 `optional-dependencies.maintenance`，保留 `sdk-ci.yml` 中 `esptool==4.8.*` 的最低兼容门禁校验。
- `docs/shared-runtime.zh-CN.md`：在“国内与国际桌面并存”章节补充 Windows/macOS 并发单遍 Runtime 校验、`--provider gitee` 阿里云 PyPI 镜像回退策略及 `esptool` `maintenance` extra 说明。

## TDD 与验证

### Red：修改前
- 执行命令：`pytest -q -p no:cacheprovider tests/runtime/test_runtime_repository.py tests/distribution/test_install.py -k "reads_source_and_staging_once or parallel_bundle_digest or does_not_rehash_published or gitee_provider_uses_cn_mirror or fallback_arguments or custom_pip_index or esptool_is_optional"`
- 实际失败结果：7 项新增测试全部失败（7 failed），精确复现 `prepare_bundle` 源目录被读 3 遍（`assert 3 == 1`）、`_prepare_runtime` 调 `_runtime_tree_sha256` 2 遍（`assert 2 == 1`）、无 `digest_and_stamp` / `fallback_arguments` / `--default-index`、以及 `esptool` 仍在核心依赖。

### Green：实现后
- 9 组 runtime & distribution 测试（`test_runtime_repository.py`、`test_runtime_identity.py`、`test_runtime_cancellation.py`、`test_application_runtime.py`、`test_frozen_entry.py`、`test_install.py`、`test_install_cli.py`、`test_dependency_progress.py`、`test_dependency_lock.py`）：**102 passed, 4 skipped (POSIX-only), 0 failed**。
- 路由、懒导入与维护回归（`test_daemon_import_dependencies.py`、`test_daemon_runtime_routing.py`、`test_maintenance_service.py`）：**47 passed, 0 failed**。
- 全量 SDK `pytest`（剔除 7 项依赖 Linux Bash 的 `test_draft_creation_requires_the_same_release_state_as_the_gate`）：首轮 **2,679 passed, 87 skipped, 1 failed**（`tests/test_cli_runtime.py::test_cli_echoes_test_bench_url_from_application_startup_log` 在高负载下子进程超时，单独复测 `5.39s` 通过，合计 **2,680 passed, 87 skipped, 0 failed**，包含 `test_release.py` 最低版本契约与 `test_documentation.py`）。
- 示例与前端脚本单测：`pytest examples/expression_lab/tests` **30 passed, 0 failed**；`node --test tests/js/*.mjs` **224 passed, 1 skipped, 0 failed**。
- 类型检查：`python -m mypy --no-incremental src/watcherobot` -> **`Success: no issues found in 149 source files`**。
- 桌面能力合同预检：`assertSdkDesktopCapabilities` 对本工作树通过。
- `git diff --check`：0 错误。

### Windows 真实基准对比（2,767 文件 / 120.96 MB `app-runtime`，后台高负载下）
- `_runtime_tree_sha256`：`64.247s` → **`4.908s`**（13.1× 提速，摘要 `3cad77b1...3079b` 逐字节一致）
- `bundle_digest`：`15.345s` → **`2.452s`**（6.3× 提速）
- `tree_stamp`：`8.714s` → **`1.591s`**（5.5× 提速）
- 单遍 `digest_and_stamp`：**`2.622s`**（与独立 `bundle_digest`、`tree_stamp` 逐字节一致）
- 完整 `_prepare_runtime`（含复制 2,767 文件 + 校验）：首次 ~`57s` → **`14.425s`**；二次命中缓存 ~`25–45s` → **`4.829s`**；`.verification` 仅留 2 份凭据（0 孤儿文件）
- 新版 wheel（`watcherobot-0.1.24-py3-none-any.whl`）冷缓存 `uv pip install --dry-run --default-index https://mirrors.aliyun.com/pypi/simple/`：耗时 **`2.44s`**（总 `2.721s`），解析包数从 **60 个降至 49 个**（`esptool` 源码包及 `cryptography`、`pygments`、`rich`、`esp-pylib` 等 11 个连带包全部移除）。

### Refactor：重构后
- 清理 `repository.py` 未用导入（`hashlib`、`bundle_paths`）并修复测试文件末尾空行；回归测试与 `git diff --check` 全部通过。

### 其他验证与缺口
- Windows 本机无法直接执行 POSIX 权限位（`0o111`）和 macOS 真机安装测试（4 项 POSIX 单测在 Windows 按预期跳过）；已在代码中完整保留非 Windows 分支逻辑，待 macOS CI 或 macOS 本机补验。

## 变更记录

### 2027-01-02 21:05:00 +08:00｜KID / Antigravity
- 本次改动：合入最新 `origin/main`（PR #207 `UV_CACHE_DIR` 隔离），并逐项落实 Codex 与陆骁对 PR #206 的全部审查意见：
  1. 修复 Codex P1：`test_single_pass_digest_respects_platform_flag_and_stale_receipt_refresh` 隔离 `_windows_extended_path` 避免 Linux/macOS CI 为 POSIX 路径拼接 `\\?\` 前缀。
  2. 修复 Codex P2（TOCTOU）+ 陆骁架构 #1 / 损伤 #1 / 产品 #1：删除重复的 `_bind_published_runtime`，抽出共用 `_parse_runtime_manifest` 在复制前校验清单与资源存在性，发布后直接对不可变 `published` 目录执行一次 `_load_runtime(published)`，彻底消除源目录到发布目录间的 TOCTOU 窗口、恢复单段连续进度并保持错误码与 `OSError` 重试语义一致。
  3. 修复 Codex P2（URL 解析异常）：`_validated_https_index_url` 捕获 `urlsplit` 的 `ValueError`（如非法 IPv6 方括号 `https://[::1/simple/`）并安全回退 `None`。
  4. 修复陆骁架构 #2 与损伤 #2：移除 `setattr` 隐式单遍协议，改为 `digest_and_stamp` / `verify_staged_bundle` / `verified_digest` 的显式 `single_pass` 参数，并在文档字符串及 `shared-runtime.zh-CN.md` 明示同 fd 字节流 + 元数据前后守卫与国内镜像供应链权衡。
  5. 修复陆骁产品 #3、规范 #2/#3/#4：更新 `frozen_entry.py` 缺失 `esptool` 提示指向 `watcherobot[maintenance]`、登记 `CHANGELOG.md`、收紧 `test_esptool_*` 精确约束一致断言，并补充带 `EventSink`（`run_dependency_install` 生产路径）的失败/超时/`OSError` 回退测试。
- 验证结果：本轮本地 CI 全绿：17 组核心 pytest（含 PR #207 新增缓存隔离与生命周期用例、本次新增 TOCTOU / 非法 IPv6 / `EventSink` 回退 / 精确 `esptool` 约束断言）**306 passed, 4 skipped (POSIX-only), 0 failed**；`examples/expression_lab/tests` **30 passed**；`mypy --no-incremental src/watcherobot` 149 源文件 **0 错误**；`node --test tests/js/*.mjs` **224 passed, 1 skipped**；`python -m build` 成功构建 `watcherobot-0.1.24.tar.gz` 与 `watcherobot-0.1.24-py3-none-any.whl`；`git diff --check` **0 错误**。

### 2027-01-02 19:21:00 +08:00｜KID / Antigravity
- 本次改动：合并前逐行代码审查修复 6 项边界隐患（`bundle_digest` 透传 `_running_on_windows` 与 Windows 扩展路径至单遍校验；`include_stamp=False` 跳过冗余逐文件 SHA-256 与 Win32 句柄读取；非软链重解析点容错不中断 `compute_bundle_digest`；`verified_digest` 陈旧回执改走 `digest_and_stamp`；`tree_stamp` 取消时立即 `cancel_futures=True`；`WATCHER_PIP_INDEX_URL` 拒绝 query/fragment），补充对应回归测试。
- 验证结果：本地 CI（15 组定向 pytest 236 通过 / 4 POSIX 跳过、`examples/expression_lab/tests` 30 通过、`mypy` 149 文件 0 错误、`node --test tests/js/*.mjs` 224 通过 / 1 跳过、`python -m build` 生成 sdist 与 wheel）全绿；远端 Linux CI（run 53289197603）Python 3.10 与 3.12 均 100% 通过本次改动与全部 4 项 POSIX 用例（仅存在与本次无关的既有 Runner 环境失败）。
- 尚存问题：macOS 宿主真机安装实测留待后续发版前验收。

### 2027-01-02 18:54:00 +08:00｜KID / Antigravity
- 本次改动：完成并发单遍校验、`esptool` 拆入 `maintenance` extra、CN 阿里云 PyPI 镜像及自动回退实现与全套测试/基准验证。
- 验证结果：pytest 149 项通过（4 项 POSIX 跳过）、mypy 149 文件 0 错误、真实 2,767 文件基准和冷缓存镜像实测全部达标。
- 尚存问题：待用户确认后提交/推送并在 macOS CI 复验 POSIX 权限位用例。

## 关联历史

- 关系类型：延续与优化
- 配套客户端档案：`WatcheRobot_client/documents/dev_log/2027-01-02/2027-01-02_183200_KID_无Issue_补齐桌面应用安装诊断日志与导出/index.md`（同分支 `perf/app-install-speed-20270102`）
- 关联原因：同步提升 Windows/macOS 应用安装速度并补齐桌面端诊断可观测性。

## 遗留事项与后续提醒

- 建议在 macOS CI 跑通 `test_runtime_repository.py` 全部 POSIX 用例（含 `0o111` 权限位与符号链接）及真机应用安装实测。
- 若后续进一步瘦身普通应用 `.venv`，需先盘点所有在架应用对 `av`/`Pillow`/`bleak` 的隐式依赖并评估 PyPI 兼容策略。
