#!/usr/bin/env python3
"""Run one batched OCR pass over exact candidate images and emit delivery evidence."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
VISION_RUNNER = ROOT / "scripts" / "audit_image_text.swift"


def load_paths(path: Path, source_root: Path) -> list[Path]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(payload, dict):
        payload = payload.get("images")
    if not isinstance(payload, list) or not payload:
        raise ValueError("images_json_must_be_non_empty_list")

    result: list[Path] = []
    seen: set[Path] = set()
    for item in payload:
        raw = item.get("path") if isinstance(item, dict) else item
        if not isinstance(raw, str) or not raw:
            raise ValueError("each_image_path_must_be_non_empty_string")
        candidate = Path(raw).expanduser()
        if candidate.is_symlink():
            raise ValueError("image_symlink_rejected")
        resolved = candidate.resolve() if candidate.is_absolute() else (source_root / candidate).resolve()
        if not resolved.is_relative_to(source_root):
            raise ValueError("image_path_outside_source_root")
        if not resolved.is_file():
            raise ValueError("image_file_missing")
        if resolved in seen:
            raise ValueError("duplicate_image_path")
        seen.add(resolved)
        result.append(resolved)
    return result


def run_vision(paths: list[Path], timeout: int) -> dict[str, Any]:
    swift = shutil.which("swift")
    if not swift:
        raise RuntimeError("ocr_engine_unavailable:swift_vision_not_found")
    with tempfile.TemporaryDirectory(prefix="short-drama-ocr-") as temp:
        input_path = Path(temp) / "images.json"
        input_path.write_text(json.dumps([str(path) for path in paths]), encoding="utf-8")
        completed = subprocess.run(
            [swift, str(VISION_RUNNER), str(input_path)],
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    if completed.returncode not in (0, 1):
        raise RuntimeError(f"ocr_engine_failed:{completed.stderr.strip()[-500:]}")
    try:
        result = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("ocr_engine_returned_invalid_json") from exc
    if result.get("engine") != "Apple Vision VNRecognizeTextRequest":
        raise RuntimeError("ocr_engine_identity_unverified")
    languages = result.get("recognition_languages")
    if not isinstance(languages, list) or not any(
        language in {"zh-Hans", "zh-Hant"} for language in languages
    ):
        raise RuntimeError("ocr_chinese_language_unverified")
    return result


def run_tesseract(paths: list[Path], timeout: int) -> dict[str, Any]:
    tesseract = shutil.which("tesseract")
    if not tesseract:
        raise RuntimeError("ocr_engine_unavailable:install_vision_or_tesseract_chinese_data")
    lang_result = subprocess.run(
        [tesseract, "--list-langs"], text=True, capture_output=True, check=False, timeout=10
    )
    languages = set((lang_result.stdout + lang_result.stderr).split())
    chinese = sorted(languages.intersection({"chi_sim", "chi_tra"}))
    if not chinese:
        raise RuntimeError("ocr_engine_unavailable:tesseract_chinese_language_data_missing")
    lang = "+".join(chinese + (["eng"] if "eng" in languages else []))
    rows = []
    for path in paths:
        completed = subprocess.run(
            [tesseract, str(path), "stdout", "-l", lang],
            text=True,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        if completed.returncode not in (0, 1):
            rows.append({"path": str(path), "status": "failed", "text": [], "error": "tesseract_failed"})
            continue
        text = [line.strip() for line in completed.stdout.splitlines() if line.strip()]
        rows.append({"path": str(path), "status": "complete", "text": text, "error": None})
    return {
        "schema": 1,
        "engine": f"Tesseract {lang}",
        "recognition_languages": lang.split("+"),
        "images": rows,
    }


def normalize_results(paths: list[Path], raw: dict[str, Any]) -> list[dict[str, Any]]:
    rows = raw.get("images")
    engine = str(raw.get("engine") or "").strip()
    languages = raw.get("recognition_languages")
    if not engine or not isinstance(rows, list) or len(rows) != len(paths):
        raise RuntimeError("ocr_result_image_count_or_engine_mismatch")
    if not isinstance(languages, list) or not all(isinstance(value, str) for value in languages):
        raise RuntimeError("ocr_recognition_languages_missing")
    if not any(value in {"zh-Hans", "zh-Hant", "chi_sim", "chi_tra"} for value in languages):
        raise RuntimeError("ocr_chinese_language_unverified")
    normalized = []
    for expected, row in zip(paths, rows):
        if not isinstance(row, dict) or Path(str(row.get("path") or "")).resolve() != expected:
            raise RuntimeError("ocr_result_path_mismatch")
        status = row.get("status")
        texts = row.get("text")
        if status != "complete" or not isinstance(texts, list) or not all(isinstance(value, str) for value in texts):
            raise RuntimeError(f"ocr_incomplete:{expected.name}")
        confidence = row.get("confidence", [])
        if not isinstance(confidence, list):
            raise RuntimeError(f"ocr_confidence_invalid:{expected.name}")
        normalized.append({
            "file": expected.name,
            "ocr_status": "complete",
            "ocr_engine": engine,
            "ocr_languages": languages,
            "ocr_text": texts,
            "ocr_confidence": confidence,
            "text_free": len(texts) == 0,
            "burned_subtitle": len(texts) > 0,
            "manual_review": "pending",
        })
    return normalized


def main() -> int:
    parser = argparse.ArgumentParser(description="批量 OCR 精确候选图；无文字证据写入可验收 JSON")
    parser.add_argument("source_root", type=Path)
    parser.add_argument("images_json", type=Path, help="JSON 字符串列表或 {images: [...]}")
    parser.add_argument("--engine", choices=("auto", "vision", "tesseract"), default="auto")
    parser.add_argument("--timeout", type=int, default=90)
    parser.add_argument("--output", type=Path, default=None)
    args = parser.parse_args()
    if args.timeout < 1 or args.timeout > 300:
        parser.error("--timeout must be between 1 and 300 seconds")
    source_root = args.source_root.expanduser().resolve()
    if not source_root.is_dir():
        parser.error("source_root_not_directory")
    try:
        paths = load_paths(args.images_json.expanduser().resolve(), source_root)
        selected = args.engine
        if selected == "auto":
            selected = "vision" if sys.platform == "darwin" and shutil.which("swift") else "tesseract"
        raw = run_vision(paths, args.timeout) if selected == "vision" else run_tesseract(paths, args.timeout)
        normalized = normalize_results(paths, raw)
        result = {"schema": 1, "engine": raw["engine"], "images": normalized}
        encoded = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            output = args.output.expanduser().resolve()
            if not output.is_relative_to(source_root):
                raise ValueError("output_path_outside_source_root")
            if output.is_symlink() or output.exists():
                raise ValueError("output_path_exists_or_is_symlink")
            output.parent.mkdir(parents=True, exist_ok=True)
            temporary = output.with_name(output.name + ".tmp")
            try:
                temporary.write_text(encoded + "\n", encoding="utf-8")
                temporary.replace(output)
            finally:
                temporary.unlink(missing_ok=True)
        print(encoded)
        return 0 if all(item["text_free"] for item in normalized) else 1
    except (ValueError, OSError, RuntimeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
