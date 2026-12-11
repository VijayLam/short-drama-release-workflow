from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from delivery_fingerprint import compute  # noqa: E402
from workflow_state import state_dir, state_file  # noqa: E402


class DeliveryFingerprintTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "delivery"
        self.root.mkdir()
        self.state = state_dir(self.root)
        self.state.mkdir(parents=True)
        state_file(self.root, "生成清单.json").write_text(
            json.dumps({"packages": [], "delivery_fingerprint": None}, ensure_ascii=False),
            encoding="utf-8",
        )
        state_file(self.root, "人物角色注册表.json").write_text('{"characters":{}}', encoding="utf-8")
        package = self.root / "01_输出款_第01集"
        (package / "01_人物图片").mkdir(parents=True)
        (package / "02_场景图片").mkdir()
        (package / "01_人物图片" / "人物_甲_站立_平静_第01集_00分01.0秒.png").write_bytes(b"asset-a")
        (package / "03_第01集剧集脚本.docx").write_bytes(b"word-script")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_fingerprint_covers_formal_assets_and_unlisted_files_but_skips_hidden_state(self) -> None:
        before = compute(self.root)["fingerprint"]
        registry = state_file(self.root, "人物角色注册表.json")
        registry.write_text('{"characters":{"甲":{}}}', encoding="utf-8")
        self.assertEqual(before, compute(self.root)["fingerprint"])

        before = compute(self.root)["fingerprint"]
        asset = next((self.root / "01_输出款_第01集" / "01_人物图片").iterdir())
        asset.write_bytes(b"asset-b")
        self.assertNotEqual(before, compute(self.root)["fingerprint"])

        before = compute(self.root)["fingerprint"]
        (self.root / "意外文件.txt").write_text("extra", encoding="utf-8")
        self.assertNotEqual(before, compute(self.root)["fingerprint"])

    def test_fingerprint_is_stable_after_its_value_is_written(self) -> None:
        expected = compute(self.root)["fingerprint"]
        manifest_path = state_file(self.root, "生成清单.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["delivery_fingerprint"] = expected
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(expected, compute(self.root)["fingerprint"])

    def test_stage_cache_and_temporary_files_do_not_change_formal_fingerprint(self) -> None:
        expected = compute(self.root)["fingerprint"]
        stage = self.root / "stage" / "episodes"
        stage.mkdir(parents=True)
        (stage / "unpublished.md").write_text("stage", encoding="utf-8")
        (self.root / "scratch.tmp").write_text("temp", encoding="utf-8")
        self.assertEqual(expected, compute(self.root)["fingerprint"])


if __name__ == "__main__":
    unittest.main()
