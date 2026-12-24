# 海外商店快照目录为空

Thu Dec 24 14:41:55 CST 2026 orulink-wugui 建档，Codex 执行。main 无 Issue，进行中。海外商店有远端记录但桌面为零。验证 HF 同仓 blobs 与越界链接，不改本地安装校验及路由。

14:55 CST，Codex。此前快照遍历排除全部符号链接，海外 Hugging Face 正常 snapshot 文件指向同仓 blobs，因而目录静默为空。先用回归样本复现，再仅接受同仓符合摘要命名的普通文件，继续拒绝目录链接和越界。分发测试 23 通过。线上实读 11 个 ID、20 个版本，重启后磁盘目录生成。仅核对目录，不据此推断 UI 数或真机写入成功。

### 2026-12-24 18:38 UTC+8 · orulink-wugui / Codex · 功能分支待审
基于 7b41b7a 在 Python 3.12 下重新执行 tests/distribution/test_hf_marketplace.py，23 项通过。与 WatcheRobot_client 同名分支配套，不涉及设备业务帧或路由改动。未发布 SDK。

18:56 orulink-wugui 依 PR 190 审查补充共享对象路径和无效缓存测试。
18:56 orulink-wugui 支持同仓摘要与共享分片对象，拒绝错误层级和越界链接。三项红测转绿，目录单测 28 通过。配套 WatcheRobot_client 同名分支。
