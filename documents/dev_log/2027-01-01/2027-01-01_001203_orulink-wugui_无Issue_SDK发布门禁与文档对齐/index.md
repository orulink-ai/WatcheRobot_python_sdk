# SDK 发布门禁与文档对齐

## 基本信息
- 创建时间 2027-01-01 00:12:03 +08:00（本机时区）
- 建档作者 orulink-wugui（git config user.name），执行者 Codex
- 用户需求为 SDK 本地发版流程对齐，无 Issue，分支 `feat/release-alignment-20270101`，基线 `97d8137`
- 类型为发布工具修复、测试和文档。本地专项验证已完成，未提交、未推送、未发布。

## 背景与目标
对照现行工作流、发布校验工具与唯一维护者说明，修正已确认的差异，保留人工审查、审批和制品校验。只处理 SDK 仓，不改 Workspace Skill、版本号、业务逻辑或其他仓库，不做飞书登记、不访问凭证、不调用线上服务、不触发发布。

### 验收标准
- [x] 核对请求、版本 PR、Tag、一致性与异常处理。
- [x] 说明两个索引的 Trusted Publishing、环境审批、正常发布顺序和恢复边界。
- [x] 先记录离线失败，再实现并回归，核对最终差异。

## 关键发现与决策
- `release.yml` 先创建 Draft 再上传 TestPyPI。开发及版本矩阵已使用 general-ci，旧说明未同步。
- 发行脚本由工作流调用，沿用现有内部工具及 CLI，不增加开发者入口。沿用恢复时只读校验与独立 Draft 访问的权限边界。

## 关联历史
已查阅[最低依赖门禁](../../2026-10-15/2026-10-15_015006_agent-server_无Issue_发布最低依赖pin一致性/index.md)、[0.1.13 审查](../../2026-11-02/2026-11-02_170555_agent-server_无Issue_SDK正式版发布审查/index.md)、[0.1.14 审查](../../2026-11-06/2026-11-06_141449_agent-server_无Issue_SDK版本发布审查/index.md)。仅参考矩阵及人工验收边界，未变更上述历史决策。另核对 91d1fa2 统一文档、1a2f387 隔离恢复权限。未找到同任务进行中档案。

## 实际变更与材料
- [发布说明](../../../../docs/releasing.md) 对齐两类请求、自动增量、源码版本与外部占用、人工审核、CI、先建 Draft、索引隔离、环境审批和恢复边界。仅写明现行外部流程，没有实现外部通知、登记或审批。
- [请求准备](../../../../.github/workflows/prepare-release.yml) 拒绝混用版本标签与请求标签，拒绝空白来源及会拆分输出的多行输入。自动准备仍只修改版本源与更新日志。
- [版本校验](../../../../tools/check_release_version.py) 拒绝重复版本源，自动计算也检查严格递增。[Tag 门禁](../../../../tools/check_release_gate.py) 拒绝混用标签、GitHub 查询异常和恢复索引错误，正式恢复要求 TestPyPI 已有该版本。
- [发布工作流](../../../../.github/workflows/release.yml) 在只读 build 作业对首次和复用制品统一运行[完整校验器](../../../../tools/verify_release_artifacts.py)。复用时只检出校验代码所在仓库并准备校验依赖，不重新构建。创建 Draft 前二次确认门禁结论，未授权复用、元数据变化或查询失败即停止。Draft 写权限作业仍不检出项目代码。
- 保留现有输入、JSON 输出及权限。GitHub Release 不存在以 gh 的明确诊断 `release not found` 为准，未知诊断停止。恢复时独立作业继续负责 Draft 核对及制品下载。
- 回归证据见[工作流与文档合同](../../../../tests/test_release.py)、[Tag 与恢复用例](../../../../tests/tools/test_check_release_gate.py)、[版本用例](../../../../tests/tools/test_check_release_version.py)。

## TDD 与验证
- 环境为 macOS，本地 uv 离线缓存。基线用默认 Python 3.13.9 运行 59 项发布专项通过，仅作对照，正式回归使用受支持的 Python 3.12.16。临时版本文件、制品、模拟 HTTP 状态及 gh 响应均为测试数据。
- 专项命令为 `uv run --offline --no-project --with pytest --with tomli --with packaging --python 3.12 python -m pytest tests/test_release.py tests/tools -o addopts='' -q`。前期使用等价的 `tests/tools/test_*release*.py` 范围，红测按下述过滤条件复现。
- Red 1：工具专项随发布合同一起运行，10 failed / 60 passed。混用标签、允许已存在时的 403/429/503、恢复缺 TestPyPI、GitHub 403/502/超时、重复版本声明与 epoch 倒退均未抛错。工作流解析 `-k 'prepare_request or dispatch_requires'` 为 4 failed / 3 passed，混用标签、空白来源以及来源或目标中的换行会产生输出。Green 1：实现后同范围 77 passed。
- Red 2：通过隔离 Bash 环境和函数替身执行 Draft 步骤，`-k draft_creation` 为 5 failed / 2 passed。查询异常、意外出现的 Release、已公开、提交变化、原草稿消失都错误放行。Green 2：对照 gate 的复用决定及元数据后 84 passed。
- Red 3：`-k build_checks` 为 1 failed，原标准重跑只检查清单列出的文件，上传前未调用完整文件集合校验。Green 3：共用现有校验器后 85 passed，已有额外文件、缺少类型、错误版本及哈希回归保留。
- Refactor：复用隔离门禁 fixture，检查每个上传作业的环境、权限和 Trusted Publishing 参数，追加两种正常调度的正向用例（补充覆盖，非独立红测）。最终 87 passed。
- PyYAML BaseLoader 离线解析两个工作流共 16 个作业，以虚构值替换表达式并用 `bash --noprofile --norc -n` 检查 44 个 run 步骤，全部通过。核对三个 OIDC 上传作业的环境、标准依赖顺序、恢复 main 限制。未执行任何工作流。
- 最终复跑 87 passed，git diff --check 通过。说明文档的 8 个本地文件链接和本档案的 12 个本地文件链接均有效。已修改 Python 文件通过 3.10 语法解析，此项不等同于 3.10 运行测试。

## 遗留事项与后续提醒
- 本机离线未找到 3.10、3.11 解释器，未下载。未做全仓业务回归、远端六组矩阵、实际 GitHub CLI 响应、OIDC、Environment 配置、制品上传、恢复或实机验证。全仓含发布之外的设备、网络和本地状态测试，本次限定离线发布专项。未操作凭据、真实仓库服务、签名或外部状态。
- 任何后续真实发布仍需另行授权，并遵循版本 PR、实机验收和人工审批要求。

## 变更记录
- 2027-01-01 00:12:03 +08:00｜orulink-wugui / Codex｜读取规范、模板、历史，核对工作流及工具并建档。

- 2027-01-01 00:18:27 +0800｜orulink-wugui / Codex｜完成以上局部实现、文档和离线验证，核对工作树与差异，未提交。


### 2027-01-01 00:37:21 +0800｜Codex 独立复审
- 复核本分支全部 8 个已跟踪改动及本未跟踪档案。限定现有工作流、内部版本校验、对应测试与说明。未新增或修改开发者系统脚本入口，不涉及平台分发器。
- 发现手动请求未限制分支且无效增量能进入申请令牌阶段，正式上传依赖默认地址，标准下载目录可能混入自托管 Runner 残留文件，版本正则会漏掉二次赋值或接受表达式前缀。已在申请 App 令牌前检查 main 与增量，明确正式和恢复上传 URL，按运行、尝试和作业隔离临时路径，并用 AST 核对顶层字面量及赋值唯一性，不执行源码。说明来源的公开范围，测试子进程仅在 Windows 额外保留 SystemRoot。
- Red / Green 使用隔离 HOME、最小环境和离线缓存运行 `uv run --no-config --offline --no-project --with pytest --with tomli --with packaging --python 3.12 python -m pytest tests/test_release.py tests/tools -o addopts='' -q`。基线 87 passed，新增及调整合同后 14 failed / 86 passed，修复后 100 passed。工作流路径和地址为静态合同，调度解析和版本读取执行真实逻辑。
- Refactor 后 macOS Python 3.12.16、packaging 26.4 再跑 100 passed。离线 uv 缺 24.* 和 26.0 的可安装包，另将本机 setuptools 自带的 packaging 24.2 单独复制至临时目录，优先导入并断言版本，pytest.main 同参数 100 passed。未验证固定 26.0 或完整最低依赖组合。
- PyYAML BaseLoader 解析 16 个作业，核对下载目录对应执行路径，替换表达式后 44 段 Bash 通过语法检查。变更 Python 文件通过 3.10 语法解析，git diff --check 通过。未运行 Windows、pwsh、远端 CI 或任何真实发布流程。未联网、访问真实凭证、暂存、提交或推送。来源摘要仍需人工脱敏，未实现自动识别私密内容。

## 后续变更

## 2027-01-01 00:39 +0800 · orulink-wugui / Codex · 提交前复核

隔离不同作业的下载目录，核对目标提交、草稿状态及制品清单，区分首次发布与恢复，更新技术说明及门禁回归。发布工具与流程单测 100 项通过，离线解析工作流并检查 Shell 语法。 基线 origin/main（c3a179a）。已核对变更范围与凭证扫描，未发现新增认证材料。与外部编排工具的输入校验和发布状态查询配套。未创建标签、发行包或操作 PyPI。 本次提交进入功能分支评审。

## 2027-01-01 00:49 +08:00 · Codex · 补充发布文档合同

在 #201 之后的隔离全量回归中，tests/test_documentation.py 的两个用例复现指南缺失版本来源和安装指引。沿用原断言，补全正式安装、候选独立下载与双索引风险说明，保留受管应用验收。Python 3.12 的文档、发布和工具回归共 113 项通过。配套上层发布指南，无版本变更或发布动作。
