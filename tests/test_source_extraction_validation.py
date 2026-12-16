from __future__ import annotations

from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from validate_source_extraction import source_fingerprint, validate_source_extraction  # noqa: E402
from build_input_manifest import source_manifest_fingerprint  # noqa: E402
from workflow_state import state_dir  # noqa: E402

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"

def write_minimal_docx(path: Path, paragraph: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = ET.Element(f"{{{W_NS}}}document")
    body = ET.SubElement(document, f"{{{W_NS}}}body")
    para = ET.SubElement(body, f"{{{W_NS}}}p")
    run = ET.SubElement(para, f"{{{W_NS}}}r")
    text = ET.SubElement(run, f"{{{W_NS}}}t")
    text.text = paragraph
    ET.SubElement(body, f"{{{W_NS}}}sectPr")
    document_xml = ET.tostring(document, encoding="utf-8", xml_declaration=True)
    content_types = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>'''
    relationships = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>'''
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("word/document.xml", document_xml)


class SourceExtractionValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.source = self.base / "source"
        self.output = self.source / "原片提取"
        (self.source / ".short-drama-cache").mkdir(parents=True)
        self.output.mkdir(parents=True)
        self.state = state_dir(self.output)
        self.state.mkdir(parents=True)
        self.source_hash = "a" * 64
        self.write_json(self.source / ".short-drama-cache" / "manifest.json", {
            "status": "ready",
            "episodes": [{
                "episode_key": "e001",
                "relative_path": "第1集.mp4",
                "sha256": self.source_hash,
                "status": "ready",
            }],
            "source_manifest_sha256": source_manifest_fingerprint([{
                "episode_key": "e001",
                "sha256": self.source_hash,
            }]),
        })
        self.package_name = "第01集"
        self.person_path = f"{self.package_name}/人物_女主-主角_站立_平静_第01集_00分01.0秒.png"
        self.scene_path = f"{self.package_name}/场景_客厅_沙发与餐桌_第01集_00分01.0秒.png"
        self.make_image(self.output / self.person_path)
        self.make_image(self.output / self.scene_path)
        write_minimal_docx(
            self.output / self.package_name / "第01集_剧情脚本.docx",
            "出场人物\n主角（女主）\n场景描述\n客厅，沙发与餐桌分居两边。\n本集完整剧情\n本集主角拒绝家人替她作决定，家人提出要求后，她拿出证据并要求当面说清，双方关系由争执转为僵持。",
        )
        self.write_json(self.state / "人物角色注册表.json", self.registry())
        self.write_json(self.state / "run_manifest.json", self.run_manifest())

    def tearDown(self) -> None:
        self.temp.cleanup()

    @staticmethod
    def write_json(path: Path, value: dict) -> None:
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def make_image(path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 640), (100, 120, 140)).save(path)

    def asset(self, file: str, asset_type: str) -> dict:
        row = {
            "file": file,
            "episode_key": "e001",
            "source_sha256": self.source_hash,
            "requested_seconds": 1.0,
            "actual_pts_ticks": 30,
            "time_base": "1/30",
            "image_dimensions": [640, 640],
            "manual_review": "pass",
            "clarity": "pass",
            "ocr_languages": ["zh-Hans"],
            "ocr_text": [],
        }
        row["single_person" if asset_type == "person" else "scene_empty"] = True
        if asset_type == "scene":
            row["environment_clear"] = True
        return row

    def registry(self) -> dict:
        return {
            "schema": 2,
            "characters": [{
                "name": "主角",
                "identity_status": "confirmed",
                "name_status": "confirmed",
                "gender": "女",
                "narrative_role": "女主",
                "appearances": [{"episode_key": "e001", "time_seconds": 1.0}],
                "assets": [self.person_path],
                "episode_assets": {"e001": [self.person_path]},
                "asset_evidence": [self.asset(self.person_path, "person")],
            }],
            "lead_roles": {
                "female_lead": {
                    "status": "confirmed",
                    "name": "主角",
                    "gender": "女",
                    "role": "女主",
                    "narrative_evidence": "本样例的唯一可见角色推动主要冲突。",
                    "asset_files": [self.person_path],
                    "evidence": [{
                        "episode_key": "e001",
                        "source_sha256": self.source_hash,
                        "time_seconds": 1.0,
                        "source_text": "片中身份字卡确认",
                        "evidence_type": "on_screen_identity_card",
                    }],
                },
                "male_lead": {
                    "status": "not_applicable",
                    "name": "",
                    "gender": "unknown",
                    "role": "无",
                    "asset_files": [],
                    "evidence": [{
                        "episode_key": "e001",
                        "source_sha256": self.source_hash,
                        "time_seconds": 1.0,
                        "source_text": "样例盘点未发现男性主角",
                        "evidence_type": "episode_inventory",
                    }],
                },
            },
            "scene_assets": [{
                **self.asset(self.scene_path, "scene"),
                "scene_id": "客厅",
            }],
            "episode_inventory": {
                "e001": {
                    "source_sha256": self.source_hash,
                    "status": "complete",
                    "visible_characters": ["主角"],
                    "visible_scenes": ["客厅"],
                    "script_file": "第01集/第01集_剧情脚本.docx",
                    "text_status": "audio_human_verified",
                }
            },
        }

    def run_manifest(self) -> dict:
        started = datetime.fromisoformat("2026-12-08T10:00:00+08:00")
        events = []
        for index, stage in enumerate(("input_manifest", "role_scene_coverage", "asset_extract_ocr", "script", "validation")):
            stage_start = started + timedelta(seconds=index * 2)
            events.append({
                "stage": stage,
                "started_at": stage_start.isoformat(),
                "finished_at": (stage_start + timedelta(seconds=1)).isoformat(),
                "wall_seconds": 1.0,
            })
        return {
            "source_manifest_sha256": source_fingerprint({"e001": self.source_hash}),
            "started_at": started.isoformat(),
            "deadline_at": (started + timedelta(seconds=3600)).isoformat(),
            "finished_at": (started + timedelta(seconds=20)).isoformat(),
            "hard_limit_seconds": 3600,
            "actual_elapsed_seconds": 20,
            "stage_events": events,
            "delivery_status": "complete",
            "delivered_episodes": ["e001"],
            "episode_status": {"e001": "complete"},
        }

    def test_flat_occupied_scene_after_minute_is_valid(self):
        from validate_source_extraction import validate_asset
        relative = "第01集/场景_客厅_夜间_第01集_01分05.0秒.png"
        self.make_image(self.output / relative)
        asset = dict(self.asset(relative, "scene"), scene_empty=False, environment_clear=True,
                     requested_seconds=65, actual_pts_ticks=1950)
        _, issues = validate_asset(self.output, {"e001": self.source_hash}, asset, "scene")
        self.assertEqual(issues, [])

    def test_flat_extra_folder_rejected(self):
        from workflow_state import flat_package_issues
        d=self.output / "第01集"
        (d / "人物图片").mkdir(parents=True)
        self.assertTrue(flat_package_issues(d, set()))

    def test_occupied_scene_requires_clear_environment_and_word_instruction(self):
        data = self.registry()
        scene = data["scene_assets"][0]
        scene["scene_empty"] = False
        self.write_json(self.state / "人物角色注册表.json", data)
        result, code = validate_source_extraction(self.source, self.output)
        self.assertEqual(code, 2)
        self.assertIn("仅参考环境", str(result))
        write_minimal_docx(self.output / self.package_name / "第01集_剧情脚本.docx",
                           "出场人物\n主角（女主）\n场景描述\n客厅有沙发，仅参考环境，忽略图中人物。\n本集完整剧情\n主角回家后说明情况。")
        self.assertEqual(validate_source_extraction(self.source, self.output)[1], 0)
        scene["environment_clear"] = False
        self.write_json(self.state / "人物角色注册表.json", data)
        self.assertEqual(validate_source_extraction(self.source, self.output)[1], 2)

    def test_single_lead_without_other_gender_slot(self):
        data = self.registry()
        del data["lead_roles"]["male_lead"]
        self.write_json(self.state / "人物角色注册表.json", data)
        self.assertEqual(validate_source_extraction(self.source, self.output)[1], 0)

    def test_minute_rollover(self):
        from extract_selected_frames import filename_timecode
        self.assertEqual(filename_timecode(59.98), "01分00.0秒")

    def test_complete_source_extraction_passes(self) -> None:
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 0)
        self.assertEqual(result["status"], "passed")
        self.assertEqual(result["delivered_episodes"], ["e001"])
        self.assertFalse((self.output / ".short-drama-cache").exists())
        visible = {item.name for item in self.output.iterdir() if not item.name.startswith(".")}
        self.assertEqual(visible, {self.package_name})

    def test_visible_root_file_is_rejected(self) -> None:
        (self.output / "处理说明.md").write_text("额外可见文件", encoding="utf-8")
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("只允许普通逐集文件夹" in issue for issue in result["root_issues"]))

    def test_visible_root_non_episode_directory_is_rejected(self) -> None:
        (self.output / "附加说明").mkdir()
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("只允许逐集文件夹" in issue for issue in result["root_issues"]))

    def test_hidden_cache_inside_formal_output_is_rejected(self) -> None:
        (self.output / ".short-drama-cache").mkdir()
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("只允许逐集文件夹" in issue for issue in result["root_issues"]))

    def test_extra_notes_in_package_are_rejected(self) -> None:
        extra = self.output / self.package_name / "备注.txt"
        extra.write_text("额外文件", encoding="utf-8")
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("单集文件夹必须只含" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_hidden_package_extra_is_rejected(self) -> None:
        (self.output / self.package_name / ".额外说明").write_text("隐藏额外文件", encoding="utf-8")
        result, exit_code = validate_source_extraction(self.source, self.output)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("单集文件夹必须只含" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_missing_scene_image_blocks_episode(self) -> None:
        (self.output / self.scene_path).unlink()
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertEqual(result["status"], "blocked")
        self.assertIn("e001", result["blocked_episodes"])

    def test_visible_character_without_asset_blocks_episode(self) -> None:
        registry = self.registry()
        registry["episode_inventory"]["e001"]["visible_characters"].append("新人物")
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("出镜人物未登记或缺图" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_confirmed_female_lead_requires_a_linked_person_image(self) -> None:
        registry = self.registry()
        registry["lead_roles"]["female_lead"]["asset_files"] = []
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("女主主角缺少已绑定的单人图片" in issue for issue in result["root_issues"]))

    def test_person_filename_cannot_use_clothing_as_character_name(self) -> None:
        registry = self.registry()
        generic = "第01集/人物_灰衣女性_站立_平静_第01集_00分01.0秒.png"
        self.make_image(self.output / generic)
        registry["characters"][0]["assets"] = [generic]
        evidence = registry["characters"][0]["asset_evidence"][0]
        evidence["file"] = generic
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("图片名必须绑定已核实名字" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_lead_gender_and_role_must_match_slot(self) -> None:
        registry = self.registry()
        registry["lead_roles"]["female_lead"]["gender"] = "男"
        registry["lead_roles"]["female_lead"]["role"] = "男主"
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("姓名、性别或角色分类字段不规范" in issue for issue in result["root_issues"]))

    def test_registry_appearance_missing_from_episode_inventory_blocks(self) -> None:
        registry = self.registry()
        registry["characters"][0]["appearances"].append({"episode_key": "e001", "time_seconds": 2.0})
        registry["episode_inventory"]["e001"]["visible_characters"] = []
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("出镜清单不一致" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_stale_source_hash_blocks_episode(self) -> None:
        registry = self.registry()
        registry["characters"][0]["asset_evidence"][0]["source_sha256"] = "b" * 64
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("当前源文件指纹" in issue for issue in result["episode_results"]["e001"]["issues"]))

    def test_mismatched_input_manifest_fingerprint_blocks_run(self) -> None:
        manifest_path = self.source / ".short-drama-cache" / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["source_manifest_sha256"] = "b" * 64
        self.write_json(manifest_path, manifest)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("输入清单缺少或未通过源指纹校验" in issue for issue in result["root_issues"]))

    def test_caption_only_is_partial_and_needs_explicit_partial_acceptance(self) -> None:
        registry = self.registry()
        registry["episode_inventory"]["e001"]["status"] = "partial"
        registry["episode_inventory"]["e001"]["text_status"] = "caption_text_only"
        self.write_json(self.state / "人物角色注册表.json", registry)
        run = self.run_manifest()
        run["delivery_status"] = "partial"
        run["episode_status"]["e001"] = "partial"
        self.write_json(self.state / "run_manifest.json", run)
        strict_result, strict_code = validate_source_extraction(self.source, self.output)
        partial_result, partial_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(strict_code, 2)
        self.assertEqual(strict_result["status"], "blocked")
        self.assertEqual(partial_code, 0)
        self.assertEqual(partial_result["status"], "partial_passed")

    def test_deadline_overrun_can_only_be_accepted_as_partial(self) -> None:
        run = self.run_manifest()
        started = datetime.fromisoformat(run["started_at"])
        run["finished_at"] = (started + timedelta(seconds=3601)).isoformat()
        run["actual_elapsed_seconds"] = 3601
        self.write_json(self.state / "run_manifest.json", run)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 0)
        self.assertEqual(result["status"], "partial_passed")
        self.assertTrue(any("超过硬截止" in warning for warning in result["warnings"]))

    def test_more_than_five_person_images_fails(self) -> None:
        registry = self.registry()
        for index in range(2, 7):
            name = f"第01集/人物_女主-主角_动作{index}_平静_第01集_00分0{index}.0秒.png"
            self.make_image(self.output / name)
            registry["characters"][0]["assets"].append(name)
            registry["characters"][0]["asset_evidence"].append(self.asset(name, "person"))
        self.write_json(self.state / "人物角色注册表.json", registry)
        result, exit_code = validate_source_extraction(self.source, self.output, allow_partial=True)
        self.assertEqual(exit_code, 2)
        self.assertTrue(any("1—5" in issue for issue in result["episode_results"]["e001"]["issues"]))


if __name__ == "__main__":
    unittest.main()
