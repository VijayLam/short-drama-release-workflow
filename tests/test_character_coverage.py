from __future__ import annotations

import tempfile
import unittest
import json
from pathlib import Path
from unittest.mock import patch

from PIL import Image

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from validate_delivery import validate_character_library, validate_registry, validate_package  # noqa: E402
from workflow_state import state_dir  # noqa: E402


class CharacterCoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.output = self.source / "二次创作发行"
        self.output.mkdir(parents=True)
        self.state = state_dir(self.output)
        self.state.mkdir(parents=True)
        self.contact = self.source / ".short-drama-cache" / "contact-sheets"
        self.contact.mkdir(parents=True)
        Image.effect_noise((640, 640), 100).convert("RGB").save(self.contact / "e001.png")
        self.package = self.output / "01_输出款_第01集"
        self.package.mkdir()
        self.assets = [
            "01_输出款_第01集/人物_女主-林梅_正面看镜头_平静_第01集_00分01.0秒.png",
            "01_输出款_第01集/人物_女主-林梅_全身站立_克制_第01集_00分02.0秒.png",
            "01_输出款_第01集/人物_女主-林梅_抬手指向门口_愤怒_第01集_00分03.0秒.png",
            "01_输出款_第01集/人物_女主-林梅_侧身灰外套_惊讶_第01集_00分04.0秒.png",
        ]
        for relative in self.assets:
            Image.effect_noise((640, 640), 100).convert("RGB").save(self.output / relative)
        self.registry = {
            "run_id": "test-run",
            "source_manifest_sha256": "source-hash",
            "scanned_episodes": [1],
            "pending_new_characters": [],
            "unmatched_candidates": [],
            "episode_scans": {"e001": self.episode_scan()},
            "characters": {"林梅": self.character()},
        }
        self.write_registry()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_registry(self) -> None:
        (self.state / "人物角色注册表.json").write_text(
            json.dumps(self.registry, ensure_ascii=False), encoding="utf-8"
        )

    def episode_scan(self) -> dict:
        return {
            "status": "pass",
            "registered_roles": ["林梅"],
            "script_visible_roles": ["林梅"],
            "未登记人物": [],
            "待核验人物": [],
            "source_person_audit": {
                "status": "complete",
                "reviewer": "test-reviewer",
                "reviewed_at": "2026-11-24T10:00:00+08:00",
                "expected_scene_ids": ["e001-s001"],
                "reviewed_scene_ids": ["e001-s001"],
                "coverage_contact_sheet": ".short-drama-cache/contact-sheets/e001.png",
                "source_visible_characters": ["林梅"],
                "unresolved_candidates": [],
            },
        }

    def character(self) -> dict:
        return {
            "人物名": "林梅",
            "状态": "已确认",
            "出现集数": [1],
            "资产文件": self.assets,
            "资产数量": len(self.assets),
            "审核记录": {"单人": "通过", "清晰度": "通过", "身份一致性": "通过"},
            "资产审核记录": [
                {
                    "文件": name,
                    "单人": "通过",
                    "无可见文字": "通过",
                    "OCR状态": "complete",
                    "OCR引擎": "test-ocr",
                    "OCR语言": ["zh-Hans", "en-US"],
                    "OCR结果": [],
                    "清晰度": "通过",
                    "身份一致性": "通过",
                    "来源集数": 1,
                    "时间码": f"00:00:0{index}.0",
                }
                for index, name in enumerate(self.assets, 1)
            ],
            "视觉覆盖": {
                "正脸表情": self.assets[0],
                "全身或大半身": self.assets[1],
                "动作或表情": self.assets[2],
                "不同服装场景": [self.assets[3]],
            },
        }

    def test_missing_source_person_inventory_blocks(self) -> None:
        self.registry["episode_scans"]["e001"].pop("source_person_audit")
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("缺少独立原片人物出镜审核" in issue for issue in issues))

    def test_incomplete_scene_review_blocks(self) -> None:
        audit = self.registry["episode_scans"]["e001"]["source_person_audit"]
        audit["expected_scene_ids"].append("e001-s002")
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("本集场景覆盖不完整" in issue for issue in issues))

    def test_unresolved_visible_person_blocks(self) -> None:
        audit = self.registry["episode_scans"]["e001"]["source_person_audit"]
        audit["unresolved_candidates"] = ["p002"]
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("人物身份待确认" in issue for issue in issues))

    def test_source_character_without_assets_blocks(self) -> None:
        self.registry["episode_scans"]["e001"]["script_visible_roles"] = []
        self.registry["characters"]["林梅"]["资产文件"] = []
        self.registry["characters"]["林梅"]["资产数量"] = 0
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("原片出镜人物缺少已确认人物图" in issue for issue in issues))

    def test_unregistered_source_person_blocks(self) -> None:
        audit = self.registry["episode_scans"]["e001"]["source_person_audit"]
        audit["source_visible_characters"] = ["未登记角色"]
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("原片出镜人物未登记到角色表" in issue for issue in issues))

    def test_complete_source_character_library_passes(self) -> None:
        self.registry["episode_scans"]["e001"]["script_visible_roles"] = []
        self.write_registry()
        registry_issues = validate_registry(self.output, 1, self.source)
        image_cache: dict[tuple[int, int, int], list[str]] = {}
        library_issues = validate_character_library(self.output, self.registry, image_cache)
        self.assertEqual(registry_issues, [])
        self.assertEqual(library_issues, [])

    def test_missing_scene_contact_sheet_blocks(self) -> None:
        audit = self.registry["episode_scans"]["e001"]["source_person_audit"]
        audit["coverage_contact_sheet"] = ".short-drama-cache/contact-sheets/missing.png"
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("本集人物覆盖联系表不存在" in issue for issue in issues))

    def test_scene_evidence_cannot_escape_source_root(self) -> None:
        audit = self.registry["episode_scans"]["e001"]["source_person_audit"]
        audit["coverage_contact_sheet"] = "../../outside.png"
        self.write_registry()
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("联系表路径无效" in issue for issue in issues))

    def test_corrupt_scene_contact_sheet_blocks(self) -> None:
        evidence = self.contact / "e001.png"
        evidence.write_bytes(b"not-an-image")
        issues = validate_registry(self.output, 1, self.source)
        self.assertTrue(any("联系表图片无法读取" in issue for issue in issues))

    def test_same_photo_cannot_fill_all_visual_coverage_slots(self) -> None:
        coverage = self.registry["characters"]["林梅"]["视觉覆盖"]
        coverage["全身或大半身"] = self.assets[0]
        coverage["动作或表情"] = self.assets[0]
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("不同视觉覆盖项不能重复绑定同一截图" in issue for issue in issues))

    def test_duplicate_image_content_cannot_fake_visual_coverage(self) -> None:
        (self.output / self.assets[1]).write_bytes((self.output / self.assets[0]).read_bytes())
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("内容重复" in issue for issue in issues))

    def test_recognizes_registered_role_name_without_substring_matching(self) -> None:
        with patch("validate_delivery.check_image", return_value=[]):
            issues = validate_package(self.package, None, {"林梅"}, {"林梅": "已确认"}, {})
            self.assertFalse(any("未登记" in issue or "身份确认" in issue for issue in issues))
            issues = validate_package(self.package, None, {"梅"}, {"梅": "已确认"}, {})
            self.assertTrue(any("未登记" in issue for issue in issues))

    def test_unregistered_episode_person_image_blocks(self) -> None:
        Image.effect_noise((640, 640), 100).convert("RGB").save(
            self.package / "人物_未登记角色_站立_平静_第01集_00分05.0秒.png"
        )
        with patch("validate_delivery.check_image", return_value=[]):
            issues = validate_package(self.package, None, {"林梅"}, {"林梅": "已确认"}, {}, None)
        self.assertTrue(any("人物角色未登记" in issue for issue in issues))

    def test_missing_episode_person_file_blocks(self) -> None:
        (self.output / self.assets[1]).unlink()
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("登记的人物图不存在" in issue for issue in issues))

    def test_one_clear_asset_does_not_require_three_coverage_slots(self) -> None:
        keep = self.assets[0]
        for name in self.assets[1:]:
            (self.output / name).unlink()
        character = self.registry["characters"]["林梅"]
        character["资产文件"] = [keep]
        character["资产数量"] = 1
        character["资产审核记录"] = [character["资产审核记录"][0]]
        character["视觉覆盖"] = {"正脸表情": keep}

        issues = validate_character_library(self.output, self.registry, {})
        self.assertEqual(issues, [])

    def test_text_on_character_asset_blocks_delivery(self) -> None:
        self.registry["characters"]["林梅"]["资产审核记录"][0]["无可见文字"] = "未通过"
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("无文字" in issue for issue in issues))

    def test_character_asset_without_chinese_ocr_evidence_blocks_delivery(self) -> None:
        self.registry["characters"]["林梅"]["资产审核记录"][0]["OCR语言"] = ["en-US"]
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("缺少中文OCR语言证据" in issue for issue in issues))

    def test_character_asset_without_ocr_engine_evidence_blocks_delivery(self) -> None:
        self.registry["characters"]["林梅"]["资产审核记录"][0]["OCR引擎"] = ""
        issues = validate_character_library(self.output, self.registry, {})
        self.assertTrue(any("缺少OCR引擎信息" in issue for issue in issues))


if __name__ == "__main__":
    unittest.main()
