# 固件契约与校验支持品牌标识和版本后缀

## 基本信息

- 创建时间及时区：2026-12-11 09:38:00 +08:00（Asia/Shanghai）
- 建档作者：Ciel
- 参与者：Ciel / Antigravity
- 最后更新时间：2026-12-11 10:04:00 +08:00
- 关联 Issue / 需求：无Issue（配套 `orulink-ai/WatcheRobot_esp32#362`、`orulink-ai/WatcheRobot_esp32#367` 与桌面端 `WatcheRobot_client` 提交 `55cbc476`）
- 相关分支：`feat/firmware-brand-manifest-support`
- 关联 PR：待创建
- 涉及模块：`src/watcherobot/firmware/{contract.py,package.py,catalog.py,operations.py,platforms.py,status.py,transfer.py,preparation.py}`、`docs/application-marketplace/firmware-implementation.zh-CN.md`、`tests/distribution/{test_firmware_contract.py,test_firmware_brand_isolation.py}`
- 类型：功能 / 修复
- 任务状态：已完成
- 交付状态：本地修改（首版已提交 `92f1873`，审查修复待提交）

## 背景与目标

### 背景
JOBY 定制固件包在 `firmware.json` 中引入了可选字段 `"brand": "joby"` 以及带品牌后缀的版本号（如 `"2.3.11-joby"`）。既有 SDK 的 `watcherobot.firmware.package.inspect_package` 与 `watcherobot.firmware.contract.version` 仅允许固定字段白名单和纯三段数字版本，导致加载 JOBY 固件包时报错 `Invalid firmware manifest fields` 或 `Firmware version must use three release numbers`。

### 目标
- 在 `contract.py` 中新增 `firmware_brand`、`version_key`、`version_brand`，允许合法小写品牌标识与 `v?X.Y.Z-<brand>` 版本后缀；`version()` 保持返回 `(major, minor, patch)` 三元组兼容区间判断，同时仍严格拒绝 `1.1.0rc1` 等非法版本格式。
- 在 `package.py` 的 `FirmwarePackage` 与 `inspect_package` 中原生支持可选 `"brand"` 字段，严格校验 `brand` 格式及与版本号后缀的一致性（如拒绝 `brand="joby"` 配 `2.3.11-other` 或 `brand="default"` 配 `2.3.11-joby`）。
- 在 `transfer.py`、`status.py`、`catalog.py`、`operations.py`、`platforms.py` 的精确版本比对中切换为 `version_key`，防止同版本号跨品牌混淆，并在发布版本串中保留品牌后缀。

### 范围与边界
- 本次包含：`src/watcherobot/firmware/` 下 7 个模块的原生品牌/版本后缀支持与 `tests/distribution/test_firmware_contract.py` 单测。
- 本次不包含：修改 SDK 版本号、触发 PyPI 发布或改动 `WatcheRobot_client` 锁版本文件。
- 必须保持的既有行为或约束：
  - 所有既有安全边界不变（ZIP 体积与展开上限、路径穿越、4KB 扇区对齐、逐分段 SHA-256、`flash_args.txt` 一致性、分区表校验）。
  - `1.1.0rc1`、未知额外字段、非法 `brand`（大写/路径符/非字符串）与跨品牌不匹配均保持严格拒绝。

### 验收标准
- [x] `inspect_package` 与 `inspect_installation` 原生通过真实线上 CN JOBY 固件包 `watcherobot-joyinside-joby-v2.3.11-esp32s3.zip` 校验。
- [x] `test_firmware_contract.py` 新增正向与负向安全用例全部通过。
- [x] 全量 `tests/distribution/test_firmware_*.py` 与 `tests/application/test_firmware_metadata_bridge.py` 通过（268 passed, 1 skipped, 0 failed）。

## 实际变更

- `src/watcherobot/firmware/contract.py`：新增 `_BRAND`、`firmware_brand`、`version_key`、`version_brand`，扩展 `_VERSION` 支持可选 `-<brand>` 后缀，`FirmwareRequirement.parse` 去重使用 `version_key`。
- `src/watcherobot/firmware/package.py`：`FirmwarePackage` 新增默认空值字段 `brand: str = ""`；`inspect_package` 允许可选 `"brand"` 字段并校验与版本后缀一致性。
- `src/watcherobot/firmware/{catalog.py,operations.py,platforms.py,status.py,transfer.py}`：精确版本比对统一改为 `version_key`，`platforms.py` 发布版本串保留品牌后缀。
- `tests/distribution/test_firmware_contract.py`：新增 `test_branded_firmware_version_and_manifest_are_accepted` 与 6 组非法/不匹配品牌负向参数化测试。

## TDD 与验证

### Red：修改前
- 执行命令：`.\.venv\Scripts\python.exe -m pytest tests/distribution/test_firmware_contract.py -q`
- 失败结果：`ImportError: cannot import name 'firmware_brand' from 'watcherobot.firmware.contract'`。

### Green：实现后
- 执行命令：
  - `.\.venv\Scripts\python.exe -m pytest tests/distribution/test_firmware_contract.py tests/distribution/test_firmware_brand_isolation.py -v`（带 `dulwich` 依赖路径）
  - 全量 13 个固件测试文件 + `tests/application/test_firmware_metadata_bridge.py`
- 线上真包实测：`inspect_package` + `inspect_installation(require_layout=True)` 原生通过线上 `watcherobot-joyinside-joby-v2.3.11-esp32s3.zip`（`id=watcherobot-joby-joyinside`、`version=2.3.11-joby`、`brand=joby`、9 分段、15 分区、`mode=full`）。
- 审查修复后新增专项单测：`test_firmware_contract.py` + `test_firmware_brand_isolation.py` **37/37 passed**；全量 13 个固件测试文件 + 元数据桥接测试 **276 passed, 1 skipped, 0 failed**。

### Refactor：重构与审查修复
- 消除正则与逻辑重复：在 `contract.py` 抽出 `_BRAND_PART`、`normalize_version` 与 `validate_brand_version`，收口 `package.py` 与 `platforms.py` 的版本格式化及品牌一致性校验；在 `test_firmware_contract.py` 提取 `_rewrite_manifest` 测试辅助函数。
- 修复审查发现的 3 个 Spec 缺陷与 2 项缺口：`platforms.py` `_same_publication_metadata` 补齐 `"brand"` 保持旧版幂等发布兼容；`contract.py` `contains()` 对 `==` 与带品牌范围约束严格隔离品牌；`validate_brand_version` 要求非 `default` 品牌必须配对应 `-<brand>` 后缀；`preparation.py` 透传并允许 `brand` 元数据；同步更新正式文档 `docs/application-marketplace/firmware-implementation.zh-CN.md`。

## 变更记录

### 2026-12-11 09:42:00 +08:00｜Ciel
- 本次改动：在 `feat/firmware-brand-manifest-support` 分支完成 SDK 原生固件品牌字段与 `-<brand>` 版本后缀支持，并补齐单测与线上真包验证（已提交为 `92f1873`）。
- 修改原因及决策变化：与桌面端 `55cbc476` 配套，使 SDK 原生支持 JOBY 及后续品牌固件包，为后续 SDK 发版与桌面端升级锁版本做好准备。
- 验证结果：真包校验通过；全量固件测试套件 268 passed / 1 skipped / 0 failed，`git diff --check` 通过。

### 2026-12-11 10:04:00 +08:00｜Ciel
- 本次改动：按双轴代码审查结论修复旧版幂等发布回归（`platforms.py` `_same_publication_metadata` 补齐 `"brand"`）、`contains()` `==` 及带品牌范围隔离、非对称 `brand`/后缀校验、`preparation.py` 透传 `brand`，收敛 `normalize_version`/`validate_brand_version` 与测试 helper，补充 `test_firmware_brand_isolation.py` 覆盖全部下游模块，并同步更新 `docs/application-marketplace/firmware-implementation.zh-CN.md`。
- 验证结果：`test_firmware_contract.py` + `test_firmware_brand_isolation.py` 37/37 passed，全量 13 文件固件测试套件 **276 passed / 1 skipped / 0 failed**，线上真包 `v2.3.11-joby` 复测通过，`git diff --check` 通过。
- 尚存问题：待用户确认是否追加 commit / 推送并创建 PR。
