# 商店目录独立文件化与固件图片外置迁移（SDK）

- 日期：2026-12-23
- 分支：`feat/directory-catalog-and-external-firmware-images`
- 配套桌面端分支：`WatcheRobot_client` -> `feat/desktop-directory-catalog-copy`
- 计划发版版本：`v0.1.20`（本次暂不发版）

## 背景与目标

1. 彻底消除商店并发提 PR 必冲突问题：废除单文件 `app-list.json` 与 `firmware-list.json`，全部迁移为独立文件目录：
   - 应用：`apps/<app_id>.json`
   - 固件：`firmwares/<firmware_id>/<normalized_version>.json`（`schema_version: 2`）
2. 彻底消除固件目录体积膨胀问题：固件目录 JSON 禁止内嵌 base64 `icon_data_url` / `cover_data_url`，改为 `icon_path` / `cover_path`。
   - 新发布固件将图片作为独立文件随固件提交至开发者仓库（`versions/<ver>/icon.<ext>`、`versions/<ver>/cover.<ext>`）。
   - 历史迁移固件将解码后的图片存放于商店仓库 `firmwares/<firmware_id>/assets/<ver>/<icon|cover>.<ext>`。
   - SDK 读取市场时按 `(repo_id, commit, path)` 永久落盘缓存并输出受控 data URL 给桌面端，桌面端协议零改动。

## 主要变更

- Hub 目录读取与新建文件 PR 支持：`ports.py`、`gitee_git.py`、`gitee_public.py`、`gitee_repository.py`、`hf_marketplace.py`、`hf_publish.py`
- 应用目录化：`catalog_submission.py`、`marketplace.py`、`submit.py`
- 固件目录化与图片外置/永久缓存：`firmware/catalog.py`、`firmware/transfer.py`、`firmware/platforms.py`、`firmware/operations.py`
- 跨平台迁移脚本：`tools/migrate_store_to_directory.py`、`tools/migrate_store_to_directory.ps1`、`tools/migrate_store_to_directory.sh`
- 单元测试更新及新增：`tests/distribution/test_directory_migration_and_cache.py` 等

## 验证结果

- `pytest tests/distribution tests/firmware tests/test_release.py tests/provisioning examples/expression_lab/tests`：全部通过
- `mypy src/watcherobot`：0 issues（148 files）
- `node --test tests/js/*.mjs`：225/225 通过
- Gitee 线上真实验证：`orulink-sz/watcherobot-app-store` 已关闭旧 PR（#51, #50, #49, #48, #45）并推送目录迁移提交 `a75c463`；实测 SDK 读取 4 个应用与 4 个上架固件（4/4 icon + 4/4 cover 全部解析成功）。
- Hugging Face 线上真实验证：`Orulink/watcherobot-app-store` 已关闭旧 PR（#84, #71）并推送目录迁移提交 `9c6da96e0b51da394ff3bceb0491efe7478f6d6f`（4 应用 + 20 固件 + 17 张外置图片）；实测 SDK 读取 4 个应用与 4 个上架固件（4/4 icon + 4/4 cover 全部解析成功，warnings 为空）。
