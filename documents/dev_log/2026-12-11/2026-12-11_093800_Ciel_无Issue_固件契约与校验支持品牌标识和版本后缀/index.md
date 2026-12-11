# 固件契约与校验支持品牌标识和版本后缀

## 基本信息

- 创建时间及时区：2026-12-11 09:38:00 +08:00（Asia/Shanghai）
- 建档作者：Ciel
- 参与者：Ciel / Antigravity
- 最后更新时间：2026-12-11 09:42:00 +08:00
- 关联 Issue / 需求：无Issue（配套 `orulink-ai/WatcheRobot_esp32#362`、`orulink-ai/WatcheRobot_esp32#367` 与桌面端 `WatcheRobot_client` 提交 `55cbc476`）
- 相关分支：`feat/firmware-brand-manifest-support`
- 关联 PR：待创建
- 涉及模块：`src/watcherobot/firmware/{contract.py,package.py,catalog.py,operations.py,platforms.py,status.py,transfer.py}`、`tests/distribution/test_firmware_contract.py`
- 类型：功能 / 修复
- 任务状态：已完成
- 交付状态：已提交（本地分支 `feat/firmware-brand-manifest-support`，待推送/创建 PR）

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
- 线上真包实测：`inspect_package` + `inspect_installation(require_layout=True)` 原生通过线上 `watcherobot-joyinside-joby-v2.3.11-esp32s3.zip`（`id=watcherobot-joby-joyinside`、`version=2.3.11-joby`、`brand=joby`、9 分段、15 分区、`mode=full`）。
- 全量固件单测：`tests/distribution/test_firmware_*.py`（全部 12 个文件）+ `tests/application/test_firmware_metadata_bridge.py`：**268 passed, 1 skipped, 0 failed**。

## 变更记录

### 2026-12-11 09:42:00 +08:00｜Ciel
- 本次改动：在 `feat/firmware-brand-manifest-support` 分支完成 SDK 原生固件品牌字段与 `-<brand>` 版本后缀支持，并补齐单测与线上真包验证。
- 修改原因及决策变化：与桌面端 `55cbc476` 配套，使 SDK 原生支持 JOBY 及后续品牌固件包，为后续 SDK 发版与桌面端升级锁版本做好准备。
- 验证结果：真包校验通过；全量固件测试套件 268 passed / 1 skipped / 0 failed，`git diff --check` 通过。
- 尚存问题：尚未 commit/push，待用户确认是否提交并创建 PR。
