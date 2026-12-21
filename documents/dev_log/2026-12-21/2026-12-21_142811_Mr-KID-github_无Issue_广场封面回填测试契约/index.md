# 应用广场默认封面回填测试契约

2026-12-21 14:28:11 +08:00，建档 Mr-KID-github，参与 Codex，无 Issue。分支 `codex/avoid-macos-websocket-port-conflict`，基线 `5221433`。独立的测试契约修复，进行中，未提交。

## 范围与历史

排查 SDK 本地 CI 时发现，`2c3b882` 已为无可用封面的应用补上分类默认封面。[原应用发布图片校验与广场首图拉取](../../2026-12-18/2026-12-18_150500_Ciel_无Issue_应用发布图片校验与广场首图拉取/index.md)中封面和图标的独立预算、优先采用首图等规则继续适用。仅更新[图片回归用例](../../../../tests/distribution/test_application_images.py)中过期的空值断言，同时核对实际回填的资源、序列化和读取行为。不修改生产代码、模板或预算。

## 验证记录

- 14:27 +08:00 · Codex。带端口修复的 SDK 和通过 `git archive 5221433` 提取的无修改基线均复现原第 566 行断言失败。10 字节的封面预算不足，实际获得本地 WebP 模板，旧断言要求为空。基线执行 `python -m pytest tests/distribution/test_application_images.py -k marketplace_keeps_icon_and_cover_budgets_independent_and_handles_missing_cover`，1 失败、45 未选。此处为复现已发生的 CI 回归，非新增功能的先测后改。
- 14:30 +08:00 · Codex。10 字节封面预算时不读远端封面，两个应用仍保留原始 SVG 图标和本地 general 封面。正常预算时核对两次读取路径、实际首图的压缩缩略图、缺图应用的 general 默认封面和序列化值。未取消用例或弱化为只判断值非空。已补原档案反向链接。
- macOS、Python 3.11.15 隔离环境重跑该场景，1 通过。执行 `python -m pytest tests/distribution/test_application_images.py tests/distribution/test_visual_templates.py tests/runtime/test_daemon_port_conflict.py`，63 通过。
- 2026-12-21 14:34 +0800 · Codex。交付复核后将本次基线修正与 Daemon 端口改动分开提交。仅调整测试和档案，不更改生产图片处理行为。全量 CI 结果随同分支端口交付记录维护。
- 14:33 +08:00 · Codex。临时 editable 安装运行 `python -m pytest` 全套，2626 通过、30 跳过、3 警告、0 失败。此轮后续复核使用加上两项返回数量断言的最终测试文件，避免空列表使循环自动通过。
- 14:34:52 +08:00 · Codex。在另一个装有 SDK wheel 的独立环境以最终源码快照运行 `python -m pytest -r fEs`，2626 通过、30 跳过、5 警告、0 失败。两条应用记录的数量断言也在本轮执行，测试契约已修复并完成本地验证。
