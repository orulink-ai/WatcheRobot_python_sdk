# Daemon 管理接口身份合同

本文档定义 Desktop 与 SDK Daemon 之间的本机管理接口兼容合同。该接口只负责 Daemon、Application 和设备连接的生命周期管理，不承载或解析 Desktop、Application、Device 之间的业务帧。

## 设备凭证自动重连

Daemon 只保存最近一次成功手动配对的设备凭证。启动时立即通过现有 UDP 发起一次 10 秒凭证发现；未发现时，每隔 30 秒开始下一次扫描窗口。设备稍后进入连接模式仍能被发现，不要求重启 Daemon。设备主动发送 mode_exit 仅结束当前会话、保留绑定，并允许下一次 UDP tick 再次寻找设备。

自动扫描仅占用空闲设备槽，不打断已连接设备、手动配对或已接受的凭证握手。手动配对可以替换尚未收到设备应答的自动发现。取消配对保留已有绑定并延后 30 秒重试；明确断开在已连接、扫描中和空闲状态均清除电脑侧绑定，停止后续自动发现。仅停止 Daemon 或设备退出连接模式不会忘记设备。

上述行为只管理连接控制与 UDP 身份发现，不修改 Application 业务帧路由；设备固件需实现相应凭证持久化及 watcher-lan-pairing/1.1 应答。

## 账号绑定设备发现

桌面通过原生 HTTP 客户端访问 `http://127.0.0.1:<control-port>`，并发送 `X-Watcher-Native: account-device-link`。这两个端点拒绝非回环来源、非回环 Host 以及带有 `Origin` 或 `Sec-Fetch-Site` 的请求。

- `POST /daemon/devices/account-connect` 接收 `device_id` 和 `link_key`。编号为 `WR-XXXX-XXXX-XXXX-XXXX`（大写十六进制），密钥为 32 字节的小写十六进制编码。HTTP 202 表示已开始或复用该设备的账号会话。手动配对、已接受握手和已有连接占用设备槽时返回 HTTP 409 `device_slot_occupied`。账号发现可以替换尚未应答的旧绑定后台发现。
- 账号连接允许原生回环调用方在上述 POST 中可选传入 `peer_ip`，仅接受单个 RFC 1918 IPv4 字面量。该字段只提供发现目的地，不返回到状态或保存至绑定文件。断开请求不接受此字段。旧客户端无需修改。桌面端只有在检测到下述 `probe_status` 后才发送扩展字段。
- 刷新网卡后必须唯一匹配同网段的非隧道通道，不能是本机、网络号或广播地址。该轮地址提示最多有效 10 秒，保留原有广播，每轮额外向该地址 UDP 37021 最多发送三次相同接口签名的请求。只有验证通过的回应地址可以进入进程内的短期缓存（300 秒），按设备、凭证和网卡隔离。接口移除、绑定变化、主动取消、退出账号、发现超时或进程退出会使缓存失效。回连超时与发现超时分开处理。
- `GET /daemon/devices` 返回的 `device.account_device_id` 标记账号会话目标。只有 `device.online` 为 `true` 时，该账号设备才已完成握手。会话释放后，该字段为 `null`。
- `GET /daemon/devices` 的可选字段 `device.lan` 只描述发现通道。旧版缺少此字段时，客户端仍按 `last_error` 区分发现、回连、重连超时。字段包括已打开的 `udp_interfaces` 数、其中未被识别为隧道的 `lan_interfaces` 数、出错的 `failed_interfaces` 数，以及最近一次发现的定向请求是否已提交给传输层 `unicast_probe`。提交发送请求不表示设备已收到，也不表示防火墙已放行。
- `failed_interfaces` 按接口去重，计入最近一次网卡刷新以来的绑定失败、发送失败及等待重建的异常通道。下一次刷新时，恢复正常或已移除的接口从失败计数中清除。部分发送失败的接口仍可接收，绑定失败的接口没有已打开的通道，因此失败数与已打开数可能重叠，也可能大于已打开数。
- 同一轮发现首次成功提交广播或定向探测时，本地 Daemon 记录一次固定事件 `Pairing UDP probe submitted`。它不含地址、报文或请求编号。仅 `Pairing UDP response accepted` 表示应答通过校验。旧版没有首次发送事件时，发送结果未知。
- 账号发现通过 `device.lan.probe_status` 记录可用证据。无候选为 `no_candidate`，待尝试为 `not_attempted`，无法唯一匹配网卡为 `outside_lan`。定向发送失败为 `send_failed`，已提交为 `sent`，提交后发现超时为 `no_valid_reply`。当前请求有应答未通过校验为 `reply_rejected`，后续通过可更新为 `reply_accepted`。收到的回应也可能来自广播，结合 `unicast_probe` 判断是否实际提交过定向发送。没有有效回应不能直接归因于路由器或账号。
- 发送时立即返回的错误（包括 selector 事件循环在发送调用内报告的错误）按目标分别处理，单播或广播有一路可用时保留接收通道。Windows Proactor 可能在发送入队后才报告错误，无法从延迟回调准确区分收发方向。此时通道计入失败，下一轮刷新时重建，不追溯改写已提交的定向探测标记。
- SDK 优先从普通网卡发起发现，保留隧道网卡作为候选。Windows 在配对套接字上设置出站接口，失败时沿用源地址绑定。账号应答通过校验后，仅在内存保留最近一台设备的同网卡、同网段地址提示，最多使用 5 分钟。网卡消失、服务停止或新扫描的设备编号或绑定凭证变化时会清除提示。即使同一台电脑运行过不同发行区的桌面端，也只有设备编号与凭证均匹配才能复用该地址。重试使用当前轮次的签名请求补发定向 UDP，继续广播并执行原握手校验。首次发现仍需要有效的局域网发现路径。
- `POST /daemon/devices/account-disconnect` 接收 `device_id`，可附带原连接的 `link_key`。提供密钥时，只断开仍匹配该凭据的账户扫描或连接；延迟到达的旧凭据清理不得断开同设备的新凭据连接。旧客户端仅传编号仍兼容；新客户端必须携带原凭据。其他设备编号或手工连接返回 `disconnected=false`。
- 手工与账户的连接管理操作串行执行，等待旧会话清理完成再占用设备槽；不按业务帧内容分支。账户撤销发送连接控制原因 `account_binding_revoked`，区别于用户普通断开的 `disconnect_requested`，保留独立SDK的手工绑定。
- 独立SDK仍使用配对码和记忆凭据，不依赖账户、Supabase或互联网。Daemon不轮询云账户或设置强制云租约；云端绑定变化由客户端核对后发起账户连接清理。外网中断不等于局域网断开。

账号发现沿用 `watcher-lan-pairing/1.1` 的 `link.reunite.request`。账号请求必须同时提供 `device_id`、`daemon_ip` 和 `request_mac`，仅使用 `desktop_link`。每个网卡的 `daemon_ip` 为实际发送源的规范 IPv4 字符串，机器人在验证请求时核对来源。手动凭证重连请求沿用原字段。

`request_mac`、账号 UDP 应答的 `session_token` 和 WebSocket hello 的 `session_token` 分别使用 `account-request`、`account-accept`、`account-session` 作为前缀。HMAC-SHA256 使用十六进制解码后的密钥，对下列 ASCII 文本计算，并输出小写十六进制。端口使用十进制数字，文本末尾无换行。

```text
<prefix>|<request_id>|<nonce>|<daemon_instance_id>|<target_mode>|<websocket_port>|<device_id>|<daemon_ip>
```

UDP 应答仍须包含既有的 `response_mac`，按原算法使用密钥的 ASCII 十六进制文本计算。Daemon 以收到 UDP 应答的网卡 IPv4 验证 `account-accept`，随后只在 WebSocket 上验证 `account-session`。账号发现取消时在本地使握手失效，WebSocket 凭证不进入 UDP 取消报文。账号密钥只在发现期间保存在内存。

## 当前身份结构

`GET /daemon/status` 在既有 `application` 字段之外，增加只读的 `runtime` 身份：

```json
{
  "runtime": {
    "sdk_version": "<watcherobot.__version__>",
    "build_id": "<Runtime 内容身份>",
    "launch_id": "<本次启动身份>",
    "draining": false,
    "instance_group": "default",
    "instance_id": "sha256:<协调目录身份摘要>",
    "external_url": "ws://127.0.0.1:8765",
    "pid": 1234,
    "started_at": 1788422400.0
  },
  "application": {}
}
```

- `sdk_version` 来自 `watcherobot.__version__`，仅用于诊断随包 SDK 身份。
- `build_id` 标识实际运行的 Runtime 内容。Desktop 安装或更新后的目标 `build_id` 不同时，即使 `sdk_version` 相同，也必须显式执行 `daemon activate`。
- `launch_id` 用于确认状态响应属于本次启动；`draining` 表示 Daemon 已进入更新排空阶段。
- `instance_group` 用于区分默认协调组和显式隔离组；默认启动器不得复用 `isolated` 实例。
- `instance_id` 是协调目录规范化路径的 SHA-256 摘要，不暴露本机绝对路径；启动器必须精确验证，禁止不同隔离目录交叉复用。
- `external_url` 是 Daemon 实际监听的业务通道地址，发现方不得根据本地配置自行猜测端口。
- `pid` 与 `started_at` 让无法读取状态文件的同机启动器仍可构造真实的运行状态。
- 这些字段均为非敏感元数据，不包含本机路径、环境变量、命令输出或 traceback。
- Desktop 或 SDK 复用已运行的 Daemon 前，必须验证上述身份字段全部存在、类型和格式正确，再比较实例组和实例标识。

`instance_id` 的唯一算法是：对协调根目录先执行用户目录展开和绝对路径解析，再使用当前平台的 `normcase` 规范化大小写与分隔符，对结果的 UTF-8 字节计算 SHA-256，最后加上 `sha256:` 前缀。Desktop 不重复实现该路径算法，而是验证 Daemon 发布的结构和默认实例组，避免跨语言规范化分叉。

管理接口不再维护 `v2`、`v3` 一类数字控制协议。当前结构本身就是唯一合同：上述身份与发现元数据均为必填字段；新增可选诊断字段时，旧调用方应安全忽略。缺少任何必填字段、字段类型错误或格式无效时均不得复用。它不改变 Application 分发命令，不改变业务帧路由，也不新增 Application 日志读取接口。

## Desktop 更新调用顺序

Desktop 更新 Runtime 时按以下顺序调用：

1. 读取当前 `/daemon/status`，比较目标与当前 `build_id`。不同构建必须在安装完成后显式执行 `daemon activate`，不能只比较 `sdk_version`。
2. 覆盖运行资源前调用 `POST /daemon/prepare-update`。若 Application 仍占用 Runtime，接口返回 HTTP 409；Desktop 应保留现状并提示用户停止 Application，不得继续覆盖文件。
3. `prepare-update` 成功后返回本次更新专属的 `update_token`，且 Daemon 的 `runtime.draining` 为 `true`。此时 Application `start` 和 `restart` 返回 HTTP 409，错误码为 `runtime_draining`；Desktop 应展示更新状态并停止自动重试。并发的其他更新准备请求返回 `update_in_progress`。
4. 安装取消或失败时调用 `POST /daemon/cancel-update`，请求体传入对应的 `update_token`，恢复 Application 启动入口。token 不匹配时返回 `update_token_mismatch`，不得解除其他客户端建立的排空状态。Daemon 已进入关机流程时 token 立即失效，`cancel-update` 返回 `runtime_draining`，且不能重新开放 Application 启动入口。安装成功后使用显式激活完成构建切换。

这些端点只协调生命周期，不解析或旁路业务消息。

源码运行时的 `build_id` 摘要覆盖 `watcherobot` 包内源码与运行资源，忽略 `__pycache__`、`.pyc` 和 `.pyo` 等生成文件；文本资源统一换行后计算，以避免不同平台检出方式产生虚假的构建差异。

仅用于测试或嵌入调用、且未提供 `runtime_metadata` 的 `DaemonControlAPI` 不发布 `runtime` 身份，因此不会冒充可发现的生产 Daemon。正式 `DaemonRuntime` 始终注入完整元数据，并且全项目只维护这一份当前身份合同。

## 兼容策略

| Desktop | Daemon | 行为 |
| --- | --- | --- |
| Desktop/SDK | 当前 Daemon | 完整身份校验通过，可以复用 Daemon |
| Desktop/SDK | 身份缺失、无效或不匹配的 Daemon | 明确提示合同不兼容，不猜测端点、不继续抢锁、不启动第二个进程，也不删除在线实例的状态文件；更新后应统一重启启动方与 Daemon |

SDK 启动器通过固定管理端点恢复发现时要求身份完整、`instance_group=default`、`instance_id` 匹配，并直接采用
Daemon 返回的 `external_url`。缺少这些元数据时不得猜测端口，也不得把隔离实例当作默认实例复用。

旧版 Daemon 即使仍返回历史 `control_protocol` 字段，也不能仅凭该数字认定兼容。若在线响应缺少当前完整身份，`status`、`start` 和 `stop` 都必须明确报告兼容性错误：状态不能误报为未运行，启动不能创建第二个 Daemon，停止不能误删旧状态文件。完整且属于其他隔离实例的状态文件可以在扫描时跳过，但固定默认管理端点上的其他实例必须作为端口冲突报告。

默认组兼容迁移锁始终在共享协调锁之后获取；所有启动器必须先获取共享协调锁，再获取旧状态目录锁，避免不同私有状态目录之间形成环形等待。
Daemon 只有在管理接口和业务端口均启动成功后才发布状态文件；退出时先关闭管理接口和业务端口，再仅删除内容仍与本进程所发布状态完全一致的文件。CLI 停止流程会同时观察原始 PID、状态快照和管理端口，不复用启动冲突判定；若在可配置等待时间内尚未完全退出，仅返回 `stopping` 表示关闭已接受且仍在继续，不删状态、不结束进程，也不误报失败。端口冲突或部分启动失败不得预先删除、覆盖或在清理阶段移除其他在线实例的状态。

启动后的旧 Runtime 回收依赖完整的进程引用可见性。若平台不提供内存映射查询（例如 macOS 的 psutil 不提供 `Process.memory_maps`），应延后回收并记录诊断，保留候选目录，不得使已成功的启动返回失败。

## 启动失败与日志安全边界

`POST /daemon/application/start` 启动失败时只返回稳定的结构化错误：

```json
{
  "error": "application_start_failed",
  "message": "<稳定公开消息>"
}
```

Daemon 控制接口不得返回 Application 的原始 stdout/stderr、历史日志、启动命令、环境信息或 traceback。Application 日志仍可在 Daemon 内部持久化并通过既有运行时通道做受控转发，但不能作为启动失败 REST 响应或独立查询接口暴露给 Desktop。

`GET /daemon/logs` 是既有的 Daemon 自身结构化日志接口，不等同于 Application 进程输出。

## Application 原子重启与优雅退出

`POST /daemon/application/restart` 由 Daemon 作为一次生命周期操作执行当前 Application 的停止和重新启动。调用方不得自行拼接两次独立的 `stop` / `start` 请求，以免在页面断开、并发操作或媒体资源尚未释放时留下半完成状态。

Daemon 每次启动 Application 时会注入仅对当前运行实例有效的停止信号。Application 可通过 `ApplicationContext.shutdown_requested` 轮询该信号，并在返回前关闭麦克风、播放器和外部会话。Daemon 会在保持 Desktop channel 与 Device channel 可用的情况下等待优雅退出；等待超过受限窗口后仍会回收 Application 进程树，避免停止操作无限阻塞。

该停止信号只用于进程生命周期协调，不是业务消息，不改变 Desktop、Application 与 Device 之间的业务帧路由。

# Runtime CLI 字节编码

Daemon CLI（包括冻结可执行文件）的 stdout、stderr 固定使用 UTF-8，不依赖系统代码页或 Python 编码环境变量。`--prepare-bundle` 成功时 stdout 只返回发布目录的绝对路径及换行；诊断写入 stderr。调用方必须严格按 UTF-8 解码，不能用替换字符后的路径继续访问文件。

此约定保障 Windows 中文及其他 Unicode 用户目录，也适用于 macOS。回归测试覆盖 GBK、CP1252、UTF-8 下的源码和冻结入口；发布前还需验证真实冻结产物的管道输出。

Windows 冻结入口还为包内原生扩展启用扩展路径加载：通过公开 importlib API 使用 `\\?\` / `\\?\UNC\` 路径定位及加载 `.pyd`，避免普通 Win32 路径达到 MAX_PATH 后出现模块找不到或 DLL 加载失败。该处理仅适用于冻结依赖目录，不改变源码模式、其他包搜索路径、macOS 或系统长路径策略。验收必须包含真实扩展文件超过 260 字符的场景，不能仅测试目录发布成功。

Windows Daemon 验证、启动、回退及安装守卫在调用 subprocess 时，显式传入扩展绝对路径作为 executable，避免 CreateProcess 在未提供 lpApplicationName 时对命令行首项施加 MAX_PATH 限制。裸命令仍保留 PATH 搜索行为。完整验收同时覆盖原生扩展路径与可执行文件路径超过 260 字符的场景。

### 不可变资源重复校验

首次发布仍计算完整内容身份并校验副本。在实例的 `bundles/.verification` 中原子保存验证凭据，后续发布和冻结进程身份读取先重新枚举文件树，比较名称、文件身份、大小、修改时间、变更时间、权限和链接目标；全部一致才复用上次内容摘要。Windows 使用 `FileBasicInfo.ChangeTime`，不把 Python 的创建时间误作变更时间，因此同大小改写并恢复 mtime 仍会重新校验。

凭据损坏、元数据不可用或文件变化时回退完整内容校验；校验期间检测到变化则拒绝发布。凭据是减少磁盘读取的缓存，不是签名或同用户恶意修改的安全边界。不跳过首次验证、不延长启动等待、不增加用户名或路径长度限制。就绪仍依据实际进程存活、服务状态和本次 launch_id/build_id 校验，进程退出立即报告失败。

元数据枚举与内容摘要共用显式目录遍历，不依赖会静默跳过不可读子目录的 glob。任何子目录无法枚举时，元数据凭据失效；完整内容校验同样传播文件系统错误并拒绝发布，不能将不完整文件树记为已验证。遍历不进入符号链接或 Windows reparse point，保留原有链接校验与摘要排序。回归测试通过注入子目录 PermissionError 验证此行为；安装测试按宿主平台生成资源合同，真实进程测试使用隔离实例与动态端口，避免干扰本机默认 Daemon。

## 空闲 Application 取消选择

`POST /daemon/application/unselect` 接收 `{"application_id":"待取消的应用 ID"}`。这是管理操作，不接收业务帧，也不引入按业务消息类型分支的路由。只清除当前空闲应用的选择、启动规格和上次退出状态；Daemon、Desktop 与 Device 的连接保持不变，之后使用已有的无 Application 透明路由。

- 成功返回 HTTP 200 和完整状态；`application.selected=false`、`current_app=null`、`state=not_selected`、`process_id=null`、`last_exit_code=null`。本来就未选择时可重复调用。
- 存在进程、活动 Application 会话、启动请求或正在进行的启动/停止操作时返回 HTTP 409 `application_occupied`，不修改选择。
- 当前选择不是请求指定的 ID 时返回 HTTP 409 `application_selection_changed`，防止旧界面误清除其他客户端选择的应用。
- Runtime 排空更新时返回 HTTP 409 `runtime_draining`。
- 旧 Runtime 没有此接口时，桌面应明确要求更新，不能伪造空目录或 `select(null)`，也不能自动切换到不存在的内置默认应用。

卸载当前选中的空闲应用时，Desktop 先验证取消选择成功，再调用 SDK 分发卸载，最后仅在卸载成功后删除对应本地选择记录。卸载失败时保留记录供恢复；不影响其他当前应用。正式 Desktop 包必须固定到已经提交且包含本接口的 SDK commit，并通过源码能力预检。本地工作区修改不等于已更新正式发行锁。

## 设备进入时的重连提示

设备可向已保存的桌面 IPv4 地址 UDP 37021 单播以下连接控制报文：

```json
{"type":"link.reunite.available","protocol":"watcher-lan-pairing","version":"1.1","daemon_instance_id":"<32位小写十六进制ID>","target_mode":"desktop_link"}
```

该报文严格限制为以上五个字段，不携带密钥、配对码或会话 token，不授予连接权限。Daemon 仅在空闲、有最近绑定、Daemon ID/模式及来源 IP 与绑定一致时，立即发出现有 reunite request，随后仍验证 HMAC 与 WebSocket hello。活动扫描、连接和手动配对不会被提示重置；主动取消后的30秒内忽略提示，forget 清除绑定后始终忽略。

继续保留每网卡 IPv4 socket 和周期主动发现。设备提示使用最后桌面 IP 单播；桌面或设备 IP 改变时即时提示可能无效，原有广播扫描兜底，仍可能等待下一次30秒扫描周期。当前绑定记录没有设备 ID 字段，来源 IP 仅筛选提示，身份认证由 HMAC 完成。
