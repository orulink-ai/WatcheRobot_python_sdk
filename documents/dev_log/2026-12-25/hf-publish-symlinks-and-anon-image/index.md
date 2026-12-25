# 修复 Hugging Face 发布目录软链接漏读与公开固件图片匿名下载

- 日期：2026-12-25
- 分支：`fix/hf-publish-catalog-symlinks`（基于 `origin/main` `90704f0`）

## 问题与修复

1. **`hf_publish.py` 漏修 Hugging Face 快照软链接读取**
   - PR #190 仅修复了 `hf_marketplace.py` 的 `read_public_catalog_directory`，而 `hf_publish.py` 的 `read_catalog_directory` 仍直接跳过 symlink，导致 macOS / Linux 下提审校验与固件下架读不到任何目录条目。
   - 提取公共函数 `read_catalog_snapshot_directory` 至 `hf_marketplace.py`，由 `hf_marketplace.py` 和 `hf_publish.py` 共享，彻底消除重复代码和不同步隐患。
2. **`firmware/operations.py` 公开固件外置图片拉取未禁用本地过期 HF Token**
   - `_resolve_external_firmware_image` 原调用 `HfApi().hf_hub_download(...)` 会隐式携带本机过期的 `~/.cache/huggingface/token` / `HF_TOKEN`，导致海外固件 icon/封面静默 401 失败。
   - 改为 `HfApi(token=False).hf_hub_download(...)`，与 `hf_marketplace.py` 的公开匿名读取策略保持一致。

## 验证结果

- `pytest tests/distribution/test_hf_marketplace.py tests/distribution/test_hf_publish.py tests/distribution/test_directory_migration_and_cache.py`：全部通过
- `mypy src/watcherobot`：0 issues（148 files）
