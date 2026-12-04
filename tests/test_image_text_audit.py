from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import audit_image_text as audit  # noqa: E402


class ImageTextAuditTests(unittest.TestCase):
    def test_input_paths_must_stay_under_source_and_be_unique(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            image = source / "frame.png"
            image.write_bytes(b"image")
            inputs = Path(temp) / "inputs.json"
            inputs.write_text(json.dumps(["frame.png", "frame.png"]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate_image_path"):
                audit.load_paths(inputs, source.resolve())

            inputs.write_text(json.dumps(["../outside.png"]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "outside_source_root"):
                audit.load_paths(inputs, source.resolve())

    def test_ocr_observations_produce_text_free_evidence_only_when_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            image = source / "frame.png"
            image.write_bytes(b"image")
            inputs = Path(temp) / "inputs.json"
            inputs.write_text(json.dumps(["frame.png"]), encoding="utf-8")
            paths = audit.load_paths(inputs, source.resolve())
            raw = {
                "schema": 1,
                "engine": "test-ocr",
                "recognition_languages": ["zh-Hans", "en-US"],
                "images": [{"path": str(image), "status": "complete", "text": [], "confidence": [], "error": None}],
            }
            result = audit.normalize_results(paths, raw)
            self.assertTrue(result[0]["text_free"])
            self.assertEqual(result[0]["ocr_text"], [])

    def test_delivery_audit_marks_text_observation_as_not_text_free(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            image = source / "frame.png"
            image.write_bytes(b"image")
            inputs = Path(temp) / "inputs.json"
            inputs.write_text(json.dumps(["frame.png"]), encoding="utf-8")
            args = [
                "audit_image_text.py", str(source), str(inputs), "--engine", "vision"
            ]
            raw = {
                "schema": 1,
                "engine": "test-ocr",
                "recognition_languages": ["zh-Hans", "en-US"],
                "images": [{"path": str(image), "status": "complete", "text": ["字幕"], "confidence": [0.9], "error": None}],
            }
            evidence = audit.normalize_results([image.resolve()], raw)[0]
            self.assertFalse(evidence["text_free"])
            self.assertTrue(evidence["burned_subtitle"])

    def test_failed_or_path_mismatched_ocr_cannot_issue_clean_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            image = source / "frame.png"
            image.write_bytes(b"image")
            failed = {
                "engine": "test-ocr",
                "recognition_languages": ["zh-Hans", "en-US"],
                "images": [{"path": str(image), "status": "failed", "text": []}],
            }
            with self.assertRaisesRegex(RuntimeError, "ocr_incomplete"):
                audit.normalize_results([image.resolve()], failed)
            wrong_path = {
                "engine": "test-ocr",
                "recognition_languages": ["zh-Hans", "en-US"],
                "images": [{"path": str(source / "other.png"), "status": "complete", "text": []}],
            }
            with self.assertRaisesRegex(RuntimeError, "ocr_result_path_mismatch"):
                audit.normalize_results([image.resolve()], wrong_path)

    def test_empty_ocr_text_without_chinese_language_is_not_clean_evidence(self) -> None:
        image = Path("/tmp/test.png")
        raw = {
            "engine": "test-ocr",
            "recognition_languages": ["en-US"],
            "images": [{"path": str(image), "status": "complete", "text": []}],
        }
        with self.assertRaisesRegex(RuntimeError, "ocr_chinese_language_unverified"):
            audit.normalize_results([image], raw)


if __name__ == "__main__":
    unittest.main()
