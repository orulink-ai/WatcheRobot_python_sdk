"""Tests for data-driven SDK visual templates loaded from templates.json."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from watcherobot.distribution.visual_templates import (
    default_app_cover_data_url,
    default_app_icon_data_url,
    default_firmware_cover_data_url,
    default_firmware_icon_data_url,
    list_visual_templates,
    load_template_registry,
    resolve_category,
)
from watcherobot.firmware.contract import firmware_cover, firmware_icon


def test_registry_loads_all_categories_from_templates_json_with_valid_distinct_assets() -> None:
    registry = load_template_registry()
    templates = list_visual_templates()
    assert len(templates) == len(registry.categories)
    assert len(templates) >= 8
    assert registry.default_category in registry.by_id

    for item in templates:
        assert item["app_icon_data_url"].startswith("data:image/webp;base64,")
        assert item["app_cover_data_url"].startswith("data:image/webp;base64,")
        assert item["firmware_icon_data_url"].startswith("data:image/webp;base64,")
        assert item["firmware_cover_data_url"].startswith("data:image/webp;base64,")
        # Icon and cover must be genuinely distinct assets
        assert item["app_icon_data_url"] != item["app_cover_data_url"]
        assert item["firmware_icon_data_url"] != item["firmware_cover_data_url"]
        # Firmware assets satisfy SDK size & format contract
        assert firmware_icon(item["firmware_icon_data_url"]) == item["firmware_icon_data_url"]
        assert firmware_cover(item["firmware_cover_data_url"]) == item["firmware_cover_data_url"]


def test_resolve_category_handles_explicit_keywords_and_unknown_fallback() -> None:
    assert resolve_category("ai", "watcher-snake") == "ai"
    assert resolve_category(None, "local.watcher_desktop_pet") == "companion"
    assert resolve_category(None, "local.stock_watcher_app") == "ambient"
    assert resolve_category(None, "local.typing_buddy_app") == "productivity"
    assert resolve_category(None, "watcher-snake") == "games"
    assert resolve_category(None, "local.watcher_wifi_speaker") == "media"
    assert resolve_category(None, "watcher-visual-focus-training") == "wellness"
    assert resolve_category(None, "com.orulink.expression_lab") == "creative"
    # Unknown category smoothly falls back to default_category without error
    assert resolve_category("future_unregistered_category") == "general"
    assert resolve_category(None, "unknown.app.xyz") == "general"
    # Multilingual labels & descriptions (Japanese / Chinese / English / unsupported language fallback)
    assert resolve_category("AI アシスタント") == "ai"
    assert resolve_category("办公效率") == "productivity"
    assert resolve_category(None, "my.app", "音楽スピーカーアプリ") == "media"
    assert resolve_category(None, "my.app", "デスクトップペット") == "companion"
    assert resolve_category(None, "my.app", "Bonjour le monde sans mot-cle") == "general"

    assert default_app_cover_data_url("companion") != default_app_cover_data_url("ai")
    assert default_app_icon_data_url("games") != default_app_icon_data_url("media")
    assert default_firmware_icon_data_url("ambient") != default_firmware_cover_data_url("ambient")


def test_dynamic_extensibility_without_python_code_changes(tmp_path: Path) -> None:
    """Adding a brand-new category in templates.json works with zero code changes."""
    src_registry = load_template_registry()
    sample_dir = tmp_path / "robotics"
    sample_dir.mkdir()
    general_src = src_registry.root_dir / "general"
    for name in ("app_cover.webp", "app_icon.webp", "firmware_icon.webp", "firmware_cover.webp"):
        shutil.copy(general_src / name, sample_dir / name)

    (tmp_path / "templates.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "default_category": "robotics",
                "categories": [
                    {
                        "id": "robotics",
                        "labels": {"zh-CN": "机器人控制", "en": "Robotics"},
                        "description_zh": "自定义新增分类测试",
                        "keywords": ["arm", "servo"],
                        "assets": {
                            "app_cover": "robotics/app_cover.webp",
                            "app_icon": "robotics/app_icon.webp",
                            "firmware_icon": "robotics/firmware_icon.webp",
                            "firmware_cover": "robotics/firmware_cover.webp",
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    assert resolve_category("robotics", templates_dir=tmp_path) == "robotics"
    assert resolve_category(None, "servo-demo", templates_dir=tmp_path) == "robotics"
    items = list_visual_templates(templates_dir=tmp_path)
    assert len(items) == 1 and items[0]["category"] == "robotics"
    assert items[0]["label_zh"] == "机器人控制"


def test_list_visual_templates_falls_back_to_default_assets_for_partial_category(tmp_path: Path) -> None:
    src_registry = load_template_registry()
    general_dir = tmp_path / "general"
    partial_dir = tmp_path / "partial"
    general_dir.mkdir()
    partial_dir.mkdir()
    general_src = src_registry.root_dir / "general"
    ai_src = src_registry.root_dir / "ai"
    for name in ("app_cover.webp", "app_icon.webp", "firmware_icon.webp", "firmware_cover.webp"):
        shutil.copy(general_src / name, general_dir / name)
    shutil.copy(ai_src / "app_cover.webp", partial_dir / "app_cover.webp")

    (tmp_path / "templates.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "default_category": "general",
                "categories": [
                    {
                        "id": "partial",
                        "labels": {"zh-CN": "部分资源", "en": "Partial"},
                        "description_zh": "仅声明 app_cover，其余应回退默认分类",
                        "keywords": ["partial"],
                        "assets": {"app_cover": "partial/app_cover.webp"},
                    },
                    {
                        "id": "general",
                        "labels": {"zh-CN": "通用默认", "en": "General"},
                        "description_zh": "默认兜底",
                        "keywords": [],
                        "assets": {
                            "app_cover": "general/app_cover.webp",
                            "app_icon": "general/app_icon.webp",
                            "firmware_icon": "general/firmware_icon.webp",
                            "firmware_cover": "general/firmware_cover.webp",
                        },
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    items = list_visual_templates(templates_dir=tmp_path)
    by_cat = {item["category"]: item for item in items}
    assert by_cat["partial"]["app_cover_data_url"] != by_cat["general"]["app_cover_data_url"]
    assert by_cat["partial"]["app_icon_data_url"] == by_cat["general"]["app_icon_data_url"]
    assert by_cat["partial"]["firmware_icon_data_url"] == by_cat["general"]["firmware_icon_data_url"]
    assert by_cat["partial"]["firmware_cover_data_url"] == by_cat["general"]["firmware_cover_data_url"]


def test_resolve_category_uses_weighted_scoring_so_ai_does_not_hijack_other_categories() -> None:
    # Voice-enabled non-AI apps should match their primary domain rather than being hijacked by AI
    assert resolve_category(None, "local.calendar_reminder", "语音日程提醒助手", "支持飞书会议和待办日程提醒") == "productivity"
    assert resolve_category(None, "local.english_coach", "英语口语语音学习", "每天跟读背单词练习口语") == "wellness"
    assert resolve_category(None, "local.voice_speaker", "语音控制音乐音箱", "支持歌词显示和音乐播放") == "media"
    # Genuine AI apps still resolve to ai
    assert resolve_category(None, "local.codex_bridge", "Codex AI 智能体", "通过 MCP 桥接进行对话") == "ai"
    assert resolve_category(None, "local.gpt_chat", "LLM Chat", "A GPT powered assistant") == "ai"
