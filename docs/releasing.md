# watcherobot 自动发布说明

`watcherobot` 由陆骁编排、自有 Runner 构建、飞书通知，并通过 GitHub Environment 人工批准后发布。
PyPI 与 TestPyPI 均使用 OIDC Trusted Publishing，不在仓库、Runner 或个人电脑保存长期 PyPI Token。

## 版本来源与安装核验

文档不重复维护当前版本号。源码中的 `watcherobot.__version__` 是唯一版本来源。
将 `<version>` 替换为待验版本（不带 v）。正式发布后在全新虚拟环境执行以下命令。

```sh
python -m pip install --index-url https://pypi.org/simple/ "watcherobot==<version>"
python -m pip check
python -c "import watcherobot; print(watcherobot.__version__)"
```

TestPyPI 验收时按下文第 3 步隔离依赖来源。不要用 `--extra-index-url https://pypi.org/simple/`
将两个索引混在同一次 SDK 解析中，否则可能安装到正式索引的同名文件。先准备好正式依赖，
再单独下载候选并比对摘要。举例而言，在空目录执行以下命令查看精确版本的候选文件。

```sh
python -m pip download --index-url https://test.pypi.org/simple/ --only-binary=:all: --no-dependencies "watcherobot==<version>"
```

## 发布请求与版本 PR

[prepare-release.yml](../.github/workflows/prepare-release.yml) 只准备版本 PR。普通 PR、草稿 PR、未合并的 PR
和未带发布请求标签的合并 PR 都不会直接发布。支持两种请求来源。

- 陆骁收到明确的飞书指令后，在 `main` 调用 `workflow_dispatch`。填写非空单行 `source`，
  来源会写入提交、更新日志和 PR，只填写可公开的摘要，不粘贴原始消息、个人信息或凭证。
  在 `target_version` 和 `release_type` 中二选一。显式版本不带 `v`，此时 `release_type` 留为 `none`。其他分支或 Tag 的手动请求会在申请 App 令牌前失败。
- 合入 `main` 的 PR 可带下表中恰好一个请求标签。没有请求标签时跳过，多个请求标签时拒绝。
  `release:version` 只标记版本 PR，不能和请求标签混用，合并版本 PR 不会再触发下一次版本准备。

| PR 请求标签 | `release_type` | 自动计算规则 |
|---|---|---|
| `release:prerelease` | `prerelease` | 稳定版递增补丁号后进入 `a1`，已有 Alpha 递增序号，其他预发布阶段需显式指定目标 |
| `release:stable` | `stable` | 将已有预发布版转为同一版本族的正式版，当前已是稳定版时拒绝 |
| `release:minor` | `minor` | 次版本加一，补丁归零，从 `a1` 开始 |
| `release:major` | `major` | 主版本加一，次版本和补丁归零，从 `a1` 开始 |

`src/watcherobot/__init__.py` 中唯一的顶层字符串赋值 `__version__ = "..."` 是源码版本。显式目标与自动结果均须使用规范
PEP 440 拼写且严格大于当前源码版本。需要从稳定版直接准备下一个稳定版时，使用显式目标。
版本族示例为 Alpha `0.1.1a1`、Beta `0.1.1b1`、RC `0.1.1rc1` 和稳定版 `0.1.1`。

发起前由编排方核对 PyPI、TestPyPI、Git Tag 和 GitHub Release 的最新状态，不能把源码版本视作已发布版本。
[版本工具](../tools/check_release_version.py) 以源码为计算基线，
[占用检查](../tools/check_release_availability.py) 只检查目标在这四处是否已存在，不自动寻找下一个空号。
占用或查询失败时停止，不覆盖版本。

`sdk-orchestrator` Runner 从 `main` 创建 `release/watcherobot-<version>` 分支和带 `release:version`
标签、目标为 `main` 的 PR。已有同分支开放 PR 时跳过重复创建。自动准备只更新唯一版本源与中文
`CHANGELOG.md`。负责人审查时核对实际变更、兼容性和本次实机证据，不能只保留触发来源作为发布说明。

## CI 与 Tag 门禁

[sdk-ci.yml](../.github/workflows/sdk-ci.yml) 在自托管 Linux `general-ci` Runner 执行。普通 PR 和
`main` push 均有 Python 3.11 开发检查，覆盖 pytest、BLE fake backend、mypy、wheel/sdist 构建、
`twine check`、wheel 安装和 `pip check`。普通 PR 还会运行 Python 3.10、3.12 兼容测试。
mypy 的最低语言/API 合同为 Python 3.10。

BLE fake backend 按公司自托管 Runner 策略在 Linux 执行契约测试；不使用 GitHub 托管的 Windows/macOS Runner。
这项门禁验证导入和 fake backend 行为，不替代 Windows/macOS 实机蓝牙验收。

PR 语义审查只调度到同时带有 `pr-review` 与 `luxiao-hermes` 能力标签的 Runner。审查 bridge 从 PR
基础提交下载到任务级临时目录，既不依赖 Runner 私有绝对路径，也不执行待审 PR 自己修改过的 bridge；
具备 Hermes SSH 凭据的 Runner 变更时，必须同步迁移该能力标签。发布审查评论遇到 GitHub API
瞬时网络错误时最多重试三次；连续失败仍保持门禁失败，不能静默跳过审查结果。
审查 bridge 未生成有效结果时会发布故障评论并明确失败，不能把空报告视作审查通过。

带 `release:version` 标签的版本 PR 在 `general-ci` 上运行 Python 3.10、3.11、3.12 ×
`lowest` / `latest` 六组矩阵，最多两组并行，3.12 + latest 额外构建及安装候选制品。
负责人应核对最终提交的六组结果，完成人工审查和合并。陆骁不能合并版本 PR，也不能批准正式发布。

合并后才能在该 PR 的 **merge commit** 上创建 annotated tag `v<version>`。
[release.yml](../.github/workflows/release.yml) 的标准入口为 `v*` Tag push，其他 Tag 不触发。
[Tag 门禁](../tools/check_release_gate.py) 要求标签名精确匹配源码版本、解引用提交属于 `origin/main`，
并关联恰好一个满足上述标签、分支、合并状态和提交要求的版本 PR。轻量 Tag、分支头替代合并提交、
冲突版本或外部查询异常都会阻止发布。创建 Tag 前应确认矩阵结果和人工审查，稳定版还需提供本次硬件验收证据。

## 标准发布顺序

1. Tag 门禁通过后，隔离的 `sdk-release` Runner 构建一次 wheel 和 sdist，生成 `SHA256SUMS`。
   [制品校验器](../tools/verify_release_artifacts.py) 核对包名、版本、文件集合与哈希，仅接受各一份
   wheel 和 sdist。保存为同一份 Actions Artifact，供后续作业下载。标准流程按运行 ID、尝试次数和作业名隔离下载目录，避免混入 Runner 旧文件。
2. **先创建 Draft GitHub Release，再发布 TestPyPI**。Draft 保存这两份制品及清单。标准重跑只有在门禁已确认
   同 Tag、同目标提交且仍为草稿时才可复用原制品。门禁与创建阶段看到的状态不一致时停止。
   仅存在 Draft 不能证明 TestPyPI 已验证。
3. 进入 `testpypi` Environment，用 OIDC 上传至 TestPyPI。验证作业在隔离环境从正式 PyPI 解析依赖，
   卸载本地 SDK 后仅从 TestPyPI 单独下载不含依赖的精确版本 wheel，
   同原 Artifact 比对 SHA-256 后安装，执行 `pip check`、版本导入和 CLI 检查。不要混用两个索引解析 SDK。
4. 预发布版在验证通过后公开为 GitHub prerelease，到此结束，不进入正式 PyPI。
5. 稳定版由负责人确认[实机门禁](#实机发布门禁)，在 GitHub `pypi` Environment 人工批准。
   飞书只承担指令和提醒，不能代替审批。批准后校验原 Artifact 哈希，通过 OIDC 上传 PyPI。
6. 在新环境安装正式 PyPI 的精确版本，验证 `pip check`、`watcherobot.__version__` 和
   `watcherobot --help`，通过后才将 Draft 转为公开 Release。

正式审批默认等待七天。超时由陆骁监视器取消并标记为 `CANCELLED`，不会自动恢复。通知和超时处置属于
外部编排，仓库工作流以 GitHub Environment 审批结果为准。

## 正式发布恢复

仅用于稳定版在 TestPyPI 验证通过、已有匹配 Draft 后的正式发布中断。先确认原 Tag 运行已经结束或取消，
没有仍在等待的审批，并排除平台配置或网络故障。若 TestPyPI 验证未完成、原制品缺失、Tag 不匹配或
Release 已公开，应停止恢复并排查原因。不得移动 Tag、重新构建、替换 Draft 附件或再次上传 TestPyPI。

经授权后，从受保护的 `main` 手动触发 `release.yml` 的 `workflow_dispatch`，唯一输入为
`recover_tag=v<version>`（原始完整 Tag，含 `v`）。恢复与标准运行共用同 Tag 的并发组，不会自动取消原运行。

1. 只读门禁使用 `main` 的校验逻辑和原 Tag 的版本文件，重新检查稳定版、annotated Tag、版本 PR、
   merge commit 和 `main` 祖先关系。TestPyPI 必须已存在该版本。PyPI 可尚未上传或已部分上传，
   索引异常不能视作存在或缺失。
2. 独立的 Draft 作业不检出仓库代码，核对 Tag、目标提交和草稿状态，下载原 wheel、sdist 与
   `SHA256SUMS`。恢复 Artifact 按版本和 workflow run ID 命名，支持同一次运行的 **Re-run failed jobs**。
3. 恢复仍须负责人批准 `pypi` Environment。上传前校验清单、文件集合、版本和哈希，并与 TestPyPI
   的完整文件集合和 SHA-256 逐项比较。任一不符即停止。`uv` 通过正式索引检查已有文件，支持部分上传后重试。
4. 核对正式 PyPI 的完整文件集合和 SHA-256，在全新隔离环境禁用缓存、强制重装并完成安装验证后才公开 Release。
   如需新一轮恢复，仍从 `main` 指定同一原始 Tag，保留所有门禁。

## 一次性平台配置

`prepare-release.yml` 的 GitHub App 仅安装到 `orulink-ai/WatcheRobot_python_sdk`，向仓库提供版本 PR、Tag 和 Actions 监视能力。
工作流使用以下仓库 Secret 获取短期安装令牌：

- `ORULINK_RELEASE_APP_ID`
- `ORULINK_RELEASE_APP_PRIVATE_KEY`

该安装令牌不承担包上传授权。
`release.yml` 的 TestPyPI、正式 PyPI 和恢复上传作业分别声明 `id-token: write`，
统一使用 `uv publish --trusted-publishing always`，不得回退到长期 Token。
测试上传显式指定 `https://test.pypi.org/legacy/`，正式与恢复上传显式指定 `https://upload.pypi.org/legacy/`。

PyPI Trusted Publisher：

| 字段 | 值 |
|---|---|
| Project | `watcherobot` |
| Owner | `orulink-ai` |
| Repository | `WatcheRobot_python_sdk` |
| Workflow | `release.yml` |
| Environment | `pypi` |

TestPyPI 使用相同仓库与 Workflow，Environment 为 `testpypi`。GitHub `pypi` Environment 允许 `v*` Tag
进入标准发布，并允许 `main` 发起受保护的恢复发布；两种入口均配置负责人为 Required Reviewer，不能绕过
人工审核。

## 首次正式发布结果

`watcherobot 0.1.1` 已于 2026-08-19 通过受保护恢复流程发布到
[正式 PyPI](https://pypi.org/project/watcherobot/0.1.1/)，对应产物与校验文件位于
[GitHub Release v0.1.1](https://github.com/orulink-ai/WatcheRobot_python_sdk/releases/tag/v0.1.1)，
成功流水线为
[GitHub Actions #32171032139](https://github.com/orulink-ai/WatcheRobot_python_sdk/actions/runs/32171032139)。
发布过程验证了 TestPyPI 原始产物、OIDC Trusted Publishing、GitHub Environment 人工审核、正式 PyPI
完整文件集合与 SHA256，以及干净环境强制重装、`pip check`、版本导入和 CLI 启动。

后续预发布或稳定版必须递增到新的 PEP 440 版本。实际目标以发起发布时重新读取的 PyPI、TestPyPI、Tag 与
GitHub Release 状态为准，不能复用或覆盖 `0.1.1`。

PyPI 版本一旦发布不得覆盖。问题版本只能 yank，然后递增版本重新修复和发布。

## 离线回归

在已安装测试依赖的 SDK 仓库根目录执行以下命令。测试使用虚构请求、临时制品和模拟响应，
不触发 Actions，不查询外部版本，不需要发布凭据。Draft 步骤的行为测试需要 Bash。

```text
python -m pytest tests/test_release.py tests/tools
```

## 实机发布门禁

稳定版发布前必须按[硬件测试说明](hardware-testing.md)记录 ESP32 完整 commit、固件版本、协议版本和 SDK
版本，并完成 Runtime 配对、受管 Application、行为、灯光、Job、相机、麦克风及 RTC 实时视频验收。自动化
Transport/Runtime 替身不能替代实机验收。

实机验收必须通过 `watcherobot app run` 启动当前受管 Application，桌面和设备业务帧均保持经过 Daemon 与
当前 Application 的既定路由，不得为发布验证增加协议旁路。
