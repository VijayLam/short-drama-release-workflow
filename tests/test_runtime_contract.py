from __future__ import annotations

import json
import contextlib
import io
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
import xml.etree.ElementTree as ET
from unittest.mock import patch
from pathlib import Path
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "scripts" / "build_input_manifest.py"
VALIDATOR = ROOT / "scripts" / "validate_delivery.py"
sys.path.insert(0, str(ROOT / "scripts"))
import validate_delivery as validator  # noqa: E402
from workflow_state import state_dir  # noqa: E402
from validate_delivery import (
    DEFAULT_SCRIPT_CONTRACT,
    IMAGE_REF_RE,
    SHOT_HEAD_RE,
    normalize_script_contract,
    read_docx_text,
    scope_registry_to_episode,
    validate_package_image_audit,
    validate_script_diversity,
    validate_source_evidence,
)  # noqa: E402


W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def write_minimal_docx(path: Path, paragraphs: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    document = ET.Element(f"{{{W_NS}}}document")
    body = ET.SubElement(document, f"{{{W_NS}}}body")
    for value in paragraphs:
        paragraph = ET.SubElement(body, f"{{{W_NS}}}p")
        run = ET.SubElement(paragraph, f"{{{W_NS}}}r")
        text = ET.SubElement(run, f"{{{W_NS}}}t")
        text.text = value
    ET.SubElement(body, f"{{{W_NS}}}sectPr")
    document_xml = ET.tostring(document, encoding="utf-8", xml_declaration=True)
    content_types = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="xml" ContentType="application/xml"/>
<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>'''
    relationships = b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>'''
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", relationships)
        archive.writestr("word/document.xml", document_xml)


class RuntimeContractTests(unittest.TestCase):
    def run_script(self, script: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(script), *args],
            text=True,
            capture_output=True,
            check=False,
        )

    def partial_manifest(self) -> dict[str, object]:
        return {
            "schema": 2,
            "run_id": "test-run",
            "source_manifest": {"source_root": "/tmp/source"},
            "config_fingerprint": "test-config",
            "registry_gate": "passed_for_scanned_episodes",
            "delivery_scope": "partial",
            "delivery_status": "partial",
            "packages": [
                {
                    "package": "01_输出款_第01集",
                    "episode": "1",
                    "variant": "输出款",
                    "artifact_id": "e001-test",
                    "script": "第01集_剧情脚本.docx",
                }
            ],
        }

    def test_docx_reader_preserves_paragraph_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            docx = Path(temp) / "script.docx"
            write_minimal_docx(docx, ["标题", "镜头01｜0.0—3.0秒", "台词：先停。"])
            self.assertEqual(read_docx_text(docx), "标题\n镜头01｜0.0—3.0秒\n台词：先停。")

    def test_image_reference_regex_matches_real_person_and_scene_png_names(self) -> None:
        person = "人物_蒋美云_指人_愤怒_第18集_00分06.0秒.png"
        scene = "场景_接警室_录像取样袋_第18集_00分08.0秒.png"
        self.assertEqual(IMAGE_REF_RE.findall(f"使用图片：{person}；场景图：{scene}"), [person, scene])

    def test_shot_time_regex_stops_at_newline_and_reads_full_timestamp(self) -> None:
        source = "### 镜头01｜0.0—3.1秒\n动作：人物看向门口。\n### 镜头02｜3.1—6.0秒"
        self.assertEqual(SHOT_HEAD_RE.findall(source), [("0.0", "3.1"), ("3.1", "6.0")])

    def test_partial_validation_requires_explicit_scope(self) -> None:
        manifest = self.partial_manifest()
        self.assertEqual(validate_source_evidence(Path("/tmp/output"), manifest, partial=True), [])
        manifest["packages"][0]["variant"] = "爆款款"
        type_issues = validate_source_evidence(Path("/tmp/output"), manifest, partial=True)
        self.assertTrue(any("只允许输出款" in issue for issue in type_issues))
        manifest["packages"][0]["variant"] = "输出款"
        manifest.pop("delivery_scope")
        issues = validate_source_evidence(Path("/tmp/output"), manifest, partial=True)
        self.assertTrue(any("delivery_scope=partial" in issue for issue in issues))

    def test_package_image_audit_requires_text_free_person_and_scene_images(self) -> None:
        people = [Path("人物_甲_站立_平静_第01集_00分01.0秒.png")]
        scenes = [Path("场景_客厅_餐桌与沙发_第01集_00分02.0秒.png")]
        expected = {
            "image_audit": {
                "person_images": [{
                    "file": people[0].name,
                    "single_person": True,
                    "ocr_status": "complete",
                    "ocr_engine": "mock-ocr",
                    "ocr_languages": ["zh-Hans", "en-US"],
                    "ocr_text": [],
                    "text_free": True,
                    "clarity": "pass",
                    "manual_review": "pass",
                }],
                "scene_images": [{
                    "file": scenes[0].name,
                    "scene_empty": False,
                    "environment_clear": True,
                    "ocr_status": "complete",
                    "ocr_engine": "mock-ocr",
                    "ocr_languages": ["zh-Hans", "en-US"],
                    "ocr_text": [],
                    "text_free": True,
                    "clarity": "pass",
                    "manual_review": "pass",
                }],
            }
        }
        self.assertEqual(validate_package_image_audit(expected, people, scenes), [])
        expected["image_audit"]["scene_images"][0]["environment_clear"] = False
        self.assertTrue(validate_package_image_audit(expected, people, scenes))
        expected["image_audit"]["scene_images"][0]["environment_clear"] = True
        expected["image_audit"]["scene_images"][0]["text_free"] = False
        issues = validate_package_image_audit(expected, people, scenes)
        self.assertTrue(any("场景图没有通过无可见文字检查" in issue for issue in issues))
        expected["image_audit"]["scene_images"][0]["text_free"] = True
        expected["image_audit"]["scene_images"][0]["ocr_text"] = ["字幕文字"]
        issues = validate_package_image_audit(expected, people, scenes)
        self.assertTrue(any("OCR 检出可见文字" in issue for issue in issues))
        expected["image_audit"]["scene_images"][0]["ocr_text"] = []
        expected["image_audit"]["scene_images"][0]["ocr_languages"] = ["en-US"]
        issues = validate_package_image_audit(expected, people, scenes)
        self.assertTrue(any("没有中文 OCR 识别能力" in issue for issue in issues))

    def test_only_one_script_package_is_allowed_per_episode(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            packages = {
                "01_输出款_第01集": {"episode": "e001", "script": "第01集_剧情脚本.docx"},
                "02_输出款_第01集": {"episode": "e001", "script": "第01集_剧情脚本.docx"},
            }
            for name in packages:
                script = root/name/"第01集_剧情脚本.docx"
                write_minimal_docx(script, [name])
            issues = validate_script_diversity(root, packages)
            self.assertTrue(any("发行包数量超过1" in issue for issue in issues))

    def test_full_validation_rejects_partial_manifest(self) -> None:
        issues = validate_source_evidence(
            Path("/tmp/output"), self.partial_manifest(), partial=False
        )
        self.assertTrue(any("全量验收不能接受部分交付" in issue for issue in issues))

    def test_partial_registry_scope_ignores_other_episode_pending_roles(self) -> None:
        registry = {
            "run_id": "test-run",
            "source_manifest_sha256": "source-hash",
            "scanned_episodes": [1, 2],
            "pending_new_characters": [{"episode": "e002", "character_id": "新角色"}],
            "unmatched_candidates": [{"episode": "e002", "candidate_id": "p002"}],
            "episode_scans": {
                "e001": {"source_person_audit": {"source_visible_characters": ["甲"]}},
                "e002": {"source_person_audit": {"source_visible_characters": ["乙"]}},
            },
            "characters": {
                "甲": {"人物名": "甲", "出现集数": [1]},
                "乙": {"人物名": "乙", "出现集数": [2]},
            },
        }
        scoped, unscoped = scope_registry_to_episode(registry, 1)
        self.assertEqual(unscoped, [])
        self.assertEqual(scoped["scanned_episodes"], [1])
        self.assertEqual(list(scoped["episode_scans"]), ["e001"])
        self.assertEqual(set(scoped["characters"]), {"甲"})
        self.assertEqual(scoped["pending_new_characters"], [])
        self.assertEqual(scoped["unmatched_candidates"], [])

    def test_partial_manifest_returns_passed_packages_when_other_episode_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            root = source / "二次创作发行"
            root.mkdir(parents=True)
            state = state_dir(root)
            state.mkdir(parents=True)
            package_names = ["01_输出款_第01集", "02_输出款_第02集"]
            for package_name in package_names:
                (root / package_name).mkdir()
            manifest = self.partial_manifest()
            manifest["source_manifest"]["source_root"] = str(source)
            manifest["packages"] = [
                {"package": package_names[0], "episode": "e001", "variant": "输出款", "artifact_id": "a1"},
                {"package": package_names[1], "episode": "e002", "variant": "输出款", "artifact_id": "a2"},
            ]
            (state / "生成清单.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            contact_dir = source / ".short-drama-cache" / "contact-sheets"
            contact_dir.mkdir(parents=True)
            for number in (1, 2):
                Image.effect_noise((64, 64), 100).convert("RGB").save(contact_dir / f"e{number:03d}.png")

            def scan(number: int) -> dict[str, object]:
                return {
                    "status": "pass",
                    "script_visible_roles": [],
                    "source_person_audit": {
                        "status": "complete",
                        "reviewer": "test",
                        "reviewed_at": "2026-11-27T10:00:00+08:00",
                        "expected_scene_ids": [f"e{number:03d}-s001"],
                        "reviewed_scene_ids": [f"e{number:03d}-s001"],
                        "coverage_contact_sheet": f".short-drama-cache/contact-sheets/e{number:03d}.png",
                        "source_visible_characters": [],
                        "unresolved_candidates": ["p002"] if number == 2 else [],
                    },
                }

            for number in (1, 2):
                manifest["packages"][number - 1]["image_audit"] = {
                    "person_images": [],
                    "scene_images": [],
                }

            registry = {
                "run_id": "test-run",
                "source_manifest_sha256": "source-hash",
                "scanned_episodes": [1, 2],
                "pending_new_characters": [{"episode": "e002", "candidate_id": "p002"}],
                "unmatched_candidates": [{"episode": "e002", "candidate_id": "p002"}],
                "episode_scans": {
                    "e001": scan(1),
                    "e002": scan(2),
                },
                "characters": {},
            }
            (state / "人物角色注册表.json").write_text(json.dumps(registry), encoding="utf-8")

            stdout = io.StringIO()
            with (
                patch.object(sys, "argv", [str(VALIDATOR), str(root), "--partial", "--json"]),
                patch.object(validator, "validate_package", return_value=[]),
                patch.object(validator, "validate_script_diversity", return_value=[]),
                contextlib.redirect_stdout(stdout),
            ):
                exit_code = validator.main()
            payload = json.loads(stdout.getvalue())
            self.assertEqual(exit_code, 0)
            self.assertEqual(payload["status"], "partial_passed")
            self.assertEqual(payload["passed_packages"], [package_names[0]])
            self.assertEqual(payload["blocked_packages"], [package_names[1]])
            self.assertFalse(payload["root_issues"])

    def test_script_contract_accepts_custom_duration_and_rejects_bad_split(self) -> None:
        contract, issues = normalize_script_contract({
            "script_contract": {
                "total_duration_seconds": 45,
                "segment_boundary_seconds": 20,
                "min_shots": 6,
                "max_shots": 10,
            }
        })
        self.assertEqual(issues, [])
        self.assertEqual(contract["total_duration_seconds"], 45.0)
        self.assertEqual(contract["segment_boundary_seconds"], 20.0)
        self.assertEqual((contract["min_shots"], contract["max_shots"]), (6, 10))
        _, issues = normalize_script_contract({
            "script_contract": {"total_duration_seconds": 30, "segment_boundary_seconds": 30}
        })
        self.assertTrue(any("segment_boundary_seconds" in issue for issue in issues))

    def test_package_validator_uses_custom_script_duration(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "01_输出款_第01集"
            package.mkdir()
            script = [
                "家人逼我带娃｜第01集｜输出款",
                "▲预估时长：45秒｜画幅：9:16竖屏｜清晰度：720p以上",
                "场景在场人物集合=无",
                "当前行动人物=无",
                "人物连续性：没有镜内人物。",
                "开场承接：第一段从餐桌旁开始。",
                "【一键复制开始】",
                "人物：无出镜人物。台词、字幕、BGM、音效、尾帧、禁止项均按镜头标明。",
                "第一段尾帧动作保持；第二段从上一段尾帧连续承接。权力变化1；权力变化2；权力变化3；转折1；转折2；讨论问题；尾帧问题。",
            ]
            boundaries = [0, 5, 10, 15, 20, 26, 32, 38, 45]
            for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
                script.extend([
                    f"### 镜头{index:02d}｜{start:.1f}—{end:.1f}秒｜客厅｜镜内可见人物：无｜画外在场人物：无",
                    "动作：抬手后停住。神态：眼神转向门口。",
                    "台词：无对白；字幕：无字幕；BGM：无；音效：脚步声。",
                    "使用图片：无。场景图：无合格场景图，按文字场景生成。",
                ])
            script.append("【一键复制结束】")
            write_minimal_docx(package / "第01集_剧情脚本.docx", script)
            contract, issues = normalize_script_contract({
                "script_contract": {
                    "total_duration_seconds": 45,
                    "segment_boundary_seconds": 20,
                    "min_shots": 8,
                    "max_shots": 8,
                }
            })
            self.assertEqual(issues, [])
            package_issues = validator.validate_package(package, None, set(), {}, {}, contract)
            self.assertFalse(any("时间轴" in issue or "镜头数" in issue or "承接点" in issue for issue in package_issues), package_issues)
            self.assertTrue(any("缺少必需的无文字场景图" in issue for issue in package_issues))

    def test_package_validator_reads_docx_from_episode_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "01_输出款_第01集"
            package.mkdir()
            scene = package / "场景_客厅_餐桌与沙发_第01集_00分02.0秒.png"
            Image.effect_noise((256, 256), 64).convert("RGB").save(scene)
            paragraphs = [
                "家人逼我带娃｜第01集｜输出款",
                "▲预估时长：30秒｜画幅：9:16竖屏｜清晰度：720p以上",
                "场景在场人物集合=无；当前行动人物=无。人物连续性：没有镜内人物。开场承接：客厅开场。",
                "第一段｜0.0—15.0秒。第一段尾帧：桌边停住。第二段｜15.0—30.0秒：从上一段尾帧继续。",
                "权力变化1；权力变化2；权力变化3；转折1；转折2；讨论问题；尾帧问题；禁止项。",
                "【一键复制开始】",
            ]
            boundaries = [0, 5, 10, 15, 20, 25, 28, 29, 30]
            for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
                paragraphs.extend([
                    f"### 镜头{index:02d}｜{start:.1f}—{end:.1f}秒｜客厅｜镜内可见人物：无｜画外在场人物：无",
                    "动作：手抬起后停住。神态：视线转向桌面。",
                    "台词：无对白；字幕：无字幕；BGM：轻音乐；音效：室内底噪。",
                    f"使用图片：无。场景图：{scene.name}。",
                ])
            paragraphs.append("【一键复制结束】")
            write_minimal_docx(package / "第01集_剧情脚本.docx", paragraphs)
            with patch.object(validator, "check_image", return_value=[]):
                issues = validator.validate_package(package, None, set(), {}, {}, DEFAULT_SCRIPT_CONTRACT)
            self.assertEqual(issues, [])
            audit = {"person_images": [], "scene_images": [{
                "file": scene.name, "scene_empty": False, "environment_clear": True,
                "manual_review": "pass", "clarity": "pass", "ocr_status": "complete",
                "ocr_engine": "test", "ocr_languages": ["zh-Hans"], "ocr_text": [], "text_free": True,
            }]}
            def validate():
                with patch.object(validator, "check_image", return_value=[]):
                    return validator.validate_package(package, {"episode": "e001", "image_audit": audit}, set(), {}, {})
            self.assertTrue(any("仅参考环境" in issue for issue in validate()))
            paragraphs.insert(6, "场景图仅参考环境，忽略图中人物，角色以独立人物图为准。")
            write_minimal_docx(package / "第01集_剧情脚本.docx", paragraphs)
            self.assertEqual(validate(), [])
            (package / "笔记.txt").write_text("extra", encoding="utf-8")
            self.assertTrue(any("笔记.txt" in issue for issue in validate()))
            (package / "旧图片").mkdir()
            self.assertTrue(any("旧图片" in issue for issue in validate()))
            (package / "场景_客厅_沙发_第01集_01分00.0秒.png").symlink_to(scene)
            self.assertTrue(any("01分00.0秒" in issue for issue in validate()))

    def test_markdown_script_cannot_pass_the_word_delivery_gate(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            package = Path(temp) / "01_输出款_第01集"
            package.mkdir(parents=True)
            (package / "03_脚本").mkdir()
            (package / "03_脚本" / "Seedance_一键复制.md").write_text("旧脚本", encoding="utf-8")
            issues = validator.validate_package(package, None, set(), {}, {}, DEFAULT_SCRIPT_CONTRACT)
            self.assertTrue(any("Word脚本不存在" in issue for issue in issues))
            self.assertTrue(any("不得输出Markdown" in issue for issue in issues))

    def test_partial_pass_returns_success_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "01_输出款_第01集").mkdir()
            state = state_dir(root)
            state.mkdir(parents=True)
            (state / "生成清单.json").write_text(
                json.dumps(self.partial_manifest(), ensure_ascii=False), encoding="utf-8"
            )
            (state / "人物角色注册表.json").write_text(
                json.dumps({
                    "run_id": "test-run",
                    "source_manifest_sha256": "source-hash",
                    "scanned_episodes": [1],
                    "pending_new_characters": [],
                    "unmatched_candidates": [],
                    "episode_scans": {
                        "e001": {"source_person_audit": {"source_visible_characters": []}}
                    },
                    "characters": {},
                }),
                encoding="utf-8",
            )
            with (
                patch.object(sys, "argv", [str(VALIDATOR), str(root), "--partial"]),
                patch.object(validator, "validate_source_evidence", return_value=[]),
                patch.object(validator, "validate_registry", return_value=[]),
                patch.object(validator, "validate_character_library", return_value=[]),
                patch.object(validator, "validate_package", return_value=[]),
                patch.object(validator, "validate_script_diversity", return_value=[]),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(validator.main(), 0)

    def test_empty_source_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            result = self.run_script(MANIFEST, str(source))
            self.assertEqual(result.returncode, 2)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "blocked")
            self.assertEqual(payload["reason"], "没有发现正式视频")

    @unittest.skipUnless(shutil.which("ffmpeg"), "需要ffmpeg生成最小视频")
    def test_duplicate_episode_is_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            for name in ("剧集-第1集.mp4", "测试-1.mp4"):
                output = source / name
                subprocess.run(
                    [
                        "ffmpeg",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        "color=c=black:s=128x256:d=0.2",
                        "-pix_fmt",
                        "yuv420p",
                        "-y",
                        str(output),
                    ],
                    check=True,
                )
            result = self.run_script(MANIFEST, str(source), "--include-subfolders")
            self.assertEqual(result.returncode, 2)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "blocked")
            self.assertEqual(payload["duplicates"], ["e001"])

    def test_validator_is_fail_closed_without_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            result = self.run_script(VALIDATOR, temp, "--json")
            self.assertEqual(result.returncode, 2)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["status"], "blocked")
            self.assertGreater(payload["issue_count"], 0)


if __name__ == "__main__":
    unittest.main()

