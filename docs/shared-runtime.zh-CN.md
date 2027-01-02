# 共享 Daemon 与 Application 版本维护

## 启动等待与取消

候选 Runtime 的就绪等待不设固定总时限，可由启动方通过 WATCHER_RUNTIME_CANCEL_FILE 取消。激活失败后恢复旧 Runtime 最多等待 60 秒。两条路径遇到进程退出、身份不一致等真实错误都会终止；状态接口暂时不可用则继续探测。回退超时或失败时清理本次恢复进程树并释放操作锁。

桌面退出通过本次激活专用的 WATCHER_RUNTIME_CANCEL_FILE 标记取消等待；SDK 只清理自己创建的候选进程树，不提交启动记录、不启动回退实例。资源发布和轻量身份查询按需加载服务依赖；显式激活在停止旧 Runtime 前执行无监听、无状态写入的服务依赖预检。业务路由和版本复用规则不变。

## 约定

SDK 应用运行入口 ensure_runtime 也委托共享管理器，删除独立的 Popen 和 10 秒轮询路径。显式 SDK 启动比较实际 sdk_version：同版本复用，不同版本停止旧进程并启动当前 SDK Python，由同一管理器负责并发锁、就绪确认、失败进程清理及启动指针。Windows 使用当前 Python 和隐藏进程标志，不额外改用 pythonw 解释器。SDK 自动启动与 daemon start 使用相同版本选择策略；被动观察及断线重连不重新激活。

冻结 Runtime 管理器激活自身可执行文件时，在当前已成功加载的进程中计算候选身份，避免重复启动 onefile 解压进程；其他可执行文件仍单独启动校验。候选与实际 Daemon 继续计算完整资源摘要，并在就绪时比较 build_id，校验失败不提交启动指针。桌面应独立呈现启动中、启动失败及断线重连，不应在后台轮询中反复接管。

同一操作系统用户使用一个实例目录和一个 Daemon。SDK 是 Daemon 唯一源码来源；桌面端与 SDK CLI 都是启动及管理客户端。Application 只使用 Daemon 注入的 Desktop、Device channel，不另起 Daemon，也不改变业务透明转发规则。

| 组件 | 职责 | 不负责 |
| --- | --- | --- |
| SDK 共享管理模块 | 实例锁、启动记录、Runtime 发布与切换、失败恢复、引用登记与目录回收 | 桌面安装器和 UI |
| SDK Daemon | 唯一常驻实例，管理 Application 进程、连接和透明路由 | 随业务类型绕过 Application |
| SDK 开发/分发工具 | 创建下载源码、安装独立依赖、登记项目、调用共享管理模块 | 为每个项目另起 Daemon或在被动重连时抢占运行版本 |
| 桌面端 | 构建锁定 SDK 候选、显示状态、调用 SDK 管理/分发能力、处理 OTA 前置检查 | 维护第二份 Daemon、递归删除用户数据、实现另一套清理规则 |
| Application | 使用自己的 SDK 环境处理业务和注入通道 | 管理常驻 Daemon 或直接依赖内部 Runtime 存储路径 |

三个版本分别管理：桌面版本描述 UI 和安装器；Daemon 状态接口的 sdk_version 描述实际运行代码；Application 的 SDK 来自它自己的虚拟环境。拉取源码或更新桌面安装包不等于正在运行的 Daemon 已切换。即使版本号相同，不同源码提交也可能不同，桌面构建须锁定 SDK commit。

## 启动、联调、切换

### 绑定应用选择的启动

Application 状态新增可空的 `selection_id`：每次成功选择应用都生成新值，即使应用 ID
相同也会更新；取消选择后为 `null`。该值只用于管理操作的并发校验，不是业务帧或连接凭据。

`POST /daemon/application/start-selected` 接收 `{"selection_id":"本次 select 返回的值"}`。
Daemon 获得应用生命周期锁后再比较该值，选择已经变化时返回 HTTP 409 和
`application_selection_changed`，不会启动被其他调用方选中的应用。旧的无请求体
`POST /daemon/application/start` 保持兼容，仍表示启动当时选中的应用。

`watcherobot demo` 使用绑定选择的接口，并校验启动结果的应用 ID、选择标识和运行状态。
旧 Daemon 未提供选择标识时，在执行停止操作之前拒绝切换；同版本源码联调需显式
`watcherobot daemon activate` 重载，该命令会停止应用并重启 Daemon。此变更仅涉及管理 REST，
不改变 Desktop/Device 业务通道及其透明路由。

### Runtime 版本切换

- SDK 与桌面任意先后启动，显式启动时同 SDK 版本直接复用，不同版本停止当前应用和旧 Daemon，切换到请求方提供的版本（允许降级）。同版本即使路径、提交不同也不重启。生命周期操作使用 operation.lock，Daemon 自身持有实例锁；多个启动请求不会得到多个健康实例。
- 首次启动成功保存 current-launcher.json。普通 app run、SDK daemon start 和桌面首次启动选择请求方候选。同版本复用不更新启动记录。
- SDK 项目仍用自己的 Python 环境开发应用。CLI 将应用目录和解释器注册给共享 Daemon，由它创建、停止 Application 进程。
- 修改 Daemon 源码但版本号未变时，执行 `watcherobot daemon activate` 强制重载，它会停止当前应用；普通 daemon start 同版本直接复用。桌面启动同样按 sdk_version 复用，不再因 build_id 不同自动强制重载；build_id 用于候选就绪确认。需要加载同版本源码修改时由开发者明确执行 daemon activate。
- 用户正常退出桌面时先释放本客户端登记；只有最后一个登记客户端退出才停止当前 Application 和共享 Daemon，包括 SDK 启动的实例。后台等待完成再退出，失败保留窗口提示重试。SDK 单独使用可执行 `watcherobot daemon stop`。强杀桌面、崩溃或断电不能保证退出回调执行。不要删除仍被记录的项目虚拟环境，先切换到其他有效启动器。

本地注册通过用户实例目录中的一次性文件精确授权目录与解释器，HTTP 请求不能凭空声明任意启动路径。默认应用配置仅传递白名单环境变量。这不是对同一操作系统用户的安全沙箱。

## 存储与 OTA

默认实例目录为 Windows 的 %LOCALAPPDATA%/WatcheRobot/runtime-instance，macOS/Linux 为 ~/.watcherobot/runtime-instance。测试可显式覆盖 INSTANCE_ROOT、STATE_ROOT 和端口；普通客户端必须使用同一实例目录。

桌面资源先由 SDK 校验、复制到 bundles/内容哈希，再从那里运行。应用安装使用 store 下 runtimes/内容哈希中的 Python；历史 runtime 目录保留。新版本写入新目录，不覆盖运行中的 exe、DLL、Python。哈希用于内容完整性检查，发行签名仍由打包流程负责。

显式切换先通过 `--check-runtime` 导入 Daemon 服务依赖并验证候选身份，再阻止新应用启动、停止当前应用和旧 Daemon，等待 Daemon 及冻结启动器释放文件，启动候选并验证 launch_id/build_id，最后原子更新启动记录。候选启动失败时保留旧记录并尝试恢复旧 Runtime；恢复失败报告错误并保留日志。当前实现不提供掉电事务恢复。

## 自动回收与 SDK 独立使用

SDK 的 ensure/activate 成功返回后，以及应用安装/卸载完成后，尝试回收共享 bundles 和已登记应用仓库 runtimes 下的内容哈希目录。清理与启动、安装共用生命周期锁、引用锁和仓库发布锁；自动回收对所有协调锁都只做非阻塞获取，任一锁繁忙时立即延期，不能拖延已完成的前台操作。无桌面端也执行同一逻辑，不另设清理 Daemon。

- 保留 current-launcher.json、previous-launcher.json 所指的版本；后者只在成功切换到不同启动命令时轮换。
- 保留登记的应用目录、虚拟环境 pyvenv.cfg、应用安装记录（包括 staging/trash）引用的版本，以及当前用户进程的可执行文件、打开文件和映射文件引用的版本。启动 Application 前，应用目录与外部虚拟环境必须在同一个引用锁内完成登记和最终校验，不能在两次独立登记之间留下回收窗口。
- 只回收目录修改时间距今超过 7 天、无上述引用的内容哈希目录。链接和 Windows junction 不作为删除目标。
- 进程权限不足、记录损坏、引用目录无法完整枚举、目录不可读或文件占用时跳过，原因记录在实例目录 cleanup-report.json；后续成功操作重试。不存在的引用目录表示尚未登记，已存在但类型错误、不可读或枚举失败则延期整轮回收。无法完整查看进程的机器可能一直延后回收。
- 老版平铺 runtime、源码项目、安装目录和用户数据不自动递归删除，因为它们缺少完整归属信息。不会自动重建应用虚拟环境来解除引用。

仅创建 SDK 项目或下载应用源码不需要启动 Daemon，也不需要创建共享 Runtime。安装应用时登记 store；启动本地开发应用时登记应用和虚拟环境，复用唯一 Daemon。项目 SDK 可以独立更新，不会隐式替换正在工作的 Daemon。手动创建但从未通过工具登记的外部虚拟环境不应直接依赖内部 bundles/runtimes 路径。

| 场景 | 行为与验收 |
| --- | --- |
| 首次安装桌面、此前没有 SDK Daemon | 首次启动发布候选，保存启动记录，只出现一个 Daemon |
| SDK 已先启动，再首次安装桌面 | 普通后台连接只复用并观察；安装后的目标 `build_id` 不同时显式执行 `daemon activate` |
| 仅 SDK 创建/下载/安装/运行应用 | 创建下载无需 Daemon；安装登记引用；运行通过共享 Daemon；不依赖桌面 |
| 新架构桌面 OTA | 下载完成后确认应用及 Daemon 已停止，再调用安装器；停止失败取消安装；安装后的目标 `build_id` 不同时显式激活 |
| 手动下载新版覆盖安装 | 共享目录内进程不占安装资源；普通启动只按 SDK 版本策略复用，目标 `build_id` 不同时由 Desktop 显式激活 |
| 从旧平铺安装包首次迁移 | 覆盖前先停止旧 Daemon 和占用安装目录的应用；保留数据。旧安装器没有新检查，不能靠新版启动后代码解除覆盖前占用 |

以上矩阵须在受支持 Python 和真实安装包上验收；目录回收单测不能替代安装器覆盖测试。

新桌面 OTA 前检查实际 Runtime 来源。仍从安装目录运行的兼容 Daemon 在覆盖前停止（同版本也需要停止）；身份不完整或不能确认退出时阻止升级并报告原因。不要通过删除用户数据解决文件占用。升级到本实现前的旧桌面不具备这一检查，首次迁移应停止旧 Daemon 后安装新版。安装器、签名及 macOS 实机升级仍属于发布验收。

## 应用依赖与协议

schema 1/2 保持原有 requires_watcherobot 校验和安装行为，不强制现有应用迁移。schema 3 将两个要求分开：

~~~json
{
  "schema_version": 3,
  "id": "example.camera",
  "name": "Camera",
  "version": "1.0.0",
  "requires_sdk": ">=0.1.9,<0.2",
  "requires_daemon": {"application_protocol": ">=1,<2"},
  "supported_host_platforms": ["windows"],
  "dependencies": []
}
~~~

在干净、已经验证的应用虚拟环境内，用支持 schema 3 的 SDK 工具执行 `python -m watcherobot.distribution.dependency_lock .`，生成 app.lock.json。将清单、锁和源码一起发布到 HF 应用 Space 或 Gitee 应用仓库的固定提交。两种分发来源均使用相同的协议校验和安装流程；安装器按锁内精确版本安装全部依赖，关闭隐式依赖解析，再执行依赖一致性检查；不会使用桌面 wheel 替换锁定的应用 SDK。

锁当前只支持无 extras、无 URL、无条件标记的精确版本，不支持包哈希；包含生成环境内的所有发行包。生成器在替换旧锁前会确认 Manifest 声明的依赖均被兼容 pin 覆盖。跨平台依赖不同的应用应分别验证、限制支持平台，不能把单个平台的锁当作跨平台保证。

旧版 CLI 不识别 schema 3，也没有共享启动器管理能力。旧 SDK 的 ApplicationContext 可通过环境注入连接 Daemon，但实际业务兼容仍需应用作者验证；新格式的校验、安装、启动管理须使用本实现之后的工具。不要仅修改清单就宣称旧 SDK 的任意业务功能兼容。后续 SDK 升级只要保持 Application 协议兼容，应用不必重新发布；需要新 SDK API 或协议破坏升级时才更新应用依赖并重新验收。

## 验收与故障定位

检查 /daemon/status 的 PID、executable、source、sdk_version、application_protocol、management_protocol 和当前 Application。桌面版本、pip 中版本、源码版本不能替代实际进程信息。

自动测试覆盖两种启动顺序、并发复用、项目授权、同版本应用不中断、强制重载停止应用、无效候选保留旧实例、退出等待、不可变目录、协议兼容与原有路由。发布时还须在 Python 3.10–3.12、Windows 安装包 OTA、macOS 签名包和真实设备上验收；当前开发机测试不能替代这些发布检查。

## 桌面接管与展示

SDK 接管不会退出桌面。桌面只观察和重连；根据 draining/launch_id 识别切换，返回应用选择页面，不自动重启默认应用或抢回版本。后台重连不启动 Runtime。用户手动重试只发起一次启动操作。

版本更新窗口只显示桌面端版本和内置 Runtime 版本。安装包读取 runtime-build.json 的 sdk_version；源码运行读取启动器选定 SDK 仓库 src/watcherobot/__init__.py 的 __version__，读取失败明确提示，不使用当前运行进程的版本替代。

## 本轮交付边界

Windows 打包入口生成安装前钩子：先从安装器临时目录运行新 SDK 的共享停止入口，成功后才覆盖安装文件；停止失败则中止安装，无需删除应用数据。共享停止先请求正常退出，再对已核验命令行、监听端口的 Runtime 进程树执行有界终止，并等待文件释放。旧实例迁移还检查当前用户及实例身份；无法确认的端口占用不会强杀。七天回收仅针对可证明无引用的受管目录，当前、回退及应用引用目录继续保留；旧安装器目录不纳入自动递归清理。Windows 安装器通过 SDK 的 --begin-installation 启动短期维护守卫：停止共享服务后，持有管理操作锁、Daemon 实例锁和 bundle 发布锁，直到安装后钩子释放。SDK 启动等待操作锁，直接 Daemon 启动无法取得实例锁，桌面发布等待 bundle 锁。安装器异常退出时守卫自动释放；不保证掉电下文件复制的原子性。Windows 真包升级和 macOS 实机测试的结果须另行记录，不能用单元测试代替。

应用创建、下载和安装不切换 Daemon；运行应用复用共享实例并执行应用协议校验。应用 SDK 依赖仍由自己的环境与锁文件管理，协议兼容时无需随桌面每次升级重新发布。

## 启动与升级流程

```mermaid
flowchart TD
    A[桌面首次启动或 SDK daemon start] --> B[SDK 共享管理器取得操作锁]
    B --> C{已有健康 Daemon?}
    C -->|无| D[启动候选并验证实例身份]
    C -->|有| E{请求类型?}
    E -->|普通 SDK 启动| F[按 SDK 版本策略复用或切换]
    E -->|Desktop 安装后激活| R{目标 build_id 相同?}
    R -->|是| F
    R -->|否| G[停止应用和旧 Daemon 并等待退出]
    G --> D
    D -->|成功| H[保存当前启动器及回退记录]
    D -->|失败| I[清理候选并尝试恢复旧启动器]
    J[SDK 显式 daemon activate] --> G
    K[桌面后台观察] --> L[重连并提示 不重新启动 Runtime]
    M[桌面正常退出] --> S{仍有其他登记客户端?}
    S -->|是| T[仅释放本客户端登记]
    S -->|否| N[请求 SDK 管理器停止当前共享 Daemon]
    U[Windows OTA 安装前] --> N
    N --> O{确认停止?}
    O -->|是| P[退出或开始安装]
    O -->|否| Q[报错并保留桌面窗口]
```

SDK 负责版本判定、操作锁、实例锁、应用停止、进程退出等待与回退。桌面负责提供内置候选、调用共享管理器、观察重连和用户界面。应用环境只保存自己的 SDK 依赖，不拥有第二个 Daemon。

### 国内与国际桌面并存

国内桌面固定向分发 CLI 传入 `--provider gitee`，国际桌面传入 `--provider huggingface`。应用商店、安装目录和桌面 OTA 分区不改变共享 Daemon 的实例目录，也不设置 Daemon 全局区域。创建、下载、安装仍使用 SDK 的 provider 合同；Desktop 不能另写一份分发实现。

在 Windows 与 macOS 上，应用安装阶段的 Runtime 内容校验与目录发布采用有界多线程并发及单遍摘要-时间戳计算（单遍路径由同一已打开文件描述符读取字节流并叠加 `fstat` 与前后元数据守卫，保留内容指纹防碰撞、符号链接边界及可执行位校验），发布后直接对不可变已发布目录执行一次清单与文件树完整性验证，消除重复全树扫描与源到发布之间的 TOCTOU 窗口。`--provider gitee` 渠道在 `uv pip install` 时默认优先使用阿里云 PyPI 镜像，镜像失败时自动回退至官方 PyPI（支持无凭据 HTTPS 且不含 query/fragment 的 `WATCHER_PIP_INDEX_URL` 覆盖；第三方镜像仅在安装失败时回退，未按内容哈希切换，属国内网络可用性权衡）；`esptool` 调整为可选 `maintenance` extra（桌面维护打包显式安装，非桌面环境可按需执行 `pip install 'watcherobot[maintenance]'`，应用虚拟环境不再默认拉取）。

只有一个桌面客户端时，正常退出仍停止共享 Daemon。两版同时运行时，Desktop 通过进程持有的文件锁登记客户端：退出一版保留服务，最后一版正常退出才调用 SDK 停止接口。进程崩溃释放锁，后续客户端可清理失效登记；退出失败保留登记以便重试。该登记属于桌面客户端协调，不引入第二个 Daemon 或改变 SDK CLI 的显式停止行为。安装维护仍使用 SDK 维护锁，安装期间其他桌面可能短暂断线重连。

Windows OTA 的下载失败不停止现有 Runtime；`prepare-update` 为每次更新返回专属 token，只有持有同一 token 的 `cancel-update` 才能解除排空，避免一个桌面取消另一个桌面的更新。Daemon 进入关机流程后 token 立即失效，取消更新不能重新开放 Application 启动入口。安装失败恢复桌面退出状态，后续由用户重试。操作系统强制终止桌面不等同于正常退出，不能保证执行停止回调。

## 启动就绪与端口监听

Daemon 初始化维护接口时不加载 PyAV/FFmpeg；只有 Creator 音频转换入口加载音频依赖，转换能力仍随冻结 Runtime 打包。签名后的 macOS arm64 单文件 Runtime 在本机隔离测试中，旧版就绪耗时 32.28 秒，按需加载后的首次就绪为 6.17 秒；完整安装包验收另由 Desktop 记录。

桌面启动取消标记通过 WATCHER_RUNTIME_CANCEL_FILE 传递给资源发布和激活管理命令。发布过程在等待操作锁、遍历文件、分块哈希、逐文件复制和提交目录前检查取消；取消会清理本次 staging，不发布半成品。独立候选预检期间也检查取消并清理本次候选进程树；预检失败或取消不停止原有服务。Desktop 必须在准备资源之前登记取消标记，并在退出时等待本次激活完成清理，即使其他 Desktop 仍持有共享服务登记。取消不是业务帧路由的一部分。

Windows 后台 Daemon、失败恢复和安装维护守卫统一使用 `CREATE_NO_WINDOW`，标准输出与错误仍写入日志。不得叠加 `DETACHED_PROCESS`，该标志会让 Windows 忽略隐藏控制台设置，虚拟环境转发到子 Python 时可能弹出黑窗。macOS/Linux 保持独立会话。此策略同时供源码和 SDK 冻结安装包使用，已有进程需要重新启动才会生效。

显式启动前仍严格验证现有服务身份。已有健康实例可直接复用，不依赖本地启动器记录；冷启动会使用保存的白名单环境预检最终选中的启动器。现有服务发现失败时，候选预检完成后必须先走身份核验的兼容停止路径；无法确认端口属于可安全停止的旧 Runtime 时拒绝启动候选。候选启动后，TCP 端口监听不代表管理接口已就绪；短暂状态查询失败只继续等待本次候选，不立即判定为未知进程并回滚。仅当返回的 `launch_id` 和候选 `build_id` 均匹配时，才提交启动器记录。候选就绪等待不设固定总时限；启动取消或失败时只清理本次候选进程树，不按端口杀进程。旧 Runtime 回退另有 60 秒上限，超时后回收本次恢复进程树。源码运行时的 `build_id` 覆盖包内源码与运行资源，并忽略字节码和缓存目录。

安装维护守卫在取得每一层锁后都会重新检查安装器进程和取消标记。安装器等待超时后会先发布取消标记，并有限等待守卫结束，避免守卫稍后取得锁后再停止已经恢复使用的 Runtime。
