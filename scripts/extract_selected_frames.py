#!/usr/bin/env python3
"""Seek only to selected clip times and keep a frame only after its real PTS is verified."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

from PIL import Image


PTS_RE = re.compile(r"\bpts:\s*(-?\d+)\s+pts_time:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
TIME_BASE_RE = re.compile(r"config in time_base:\s*(\d+/\d+)")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def timecode(seconds: float) -> str:
    milliseconds = int(round(seconds * 1000))
    hours, milliseconds = divmod(milliseconds, 3_600_000)
    minutes, milliseconds = divmod(milliseconds, 60_000)
    whole_seconds, milliseconds = divmod(milliseconds, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}.{milliseconds:03d}"


def filename_timecode(seconds: float) -> str:
    minutes = int(seconds // 60)
    remainder = seconds - minutes * 60
    return f"{minutes:02d}分{remainder:04.1f}秒"


def output_with_actual_timecode(path: Path, seconds: float) -> Path:
    pattern = re.compile(r"\d+分\d{2}\.\d秒")
    if not pattern.search(path.name):
        return path
    return path.with_name(pattern.sub(filename_timecode(seconds), path.name))


def probe_timing(ffprobe: str, source: Path) -> tuple[Fraction, float]:
    result = subprocess.run(
        [
            ffprobe, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=time_base,start_time", "-of", "json", str(source),
        ],
        text=True, capture_output=True, check=False, timeout=30,
    )
    if result.returncode:
        raise RuntimeError("source_timing_probe_failed")
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        raise RuntimeError("source_video_stream_missing")
    stream = streams[0]
    try:
        base = Fraction(str(stream["time_base"]))
        start = float(stream.get("start_time", 0) or 0)
    except (KeyError, ValueError, ZeroDivisionError):
        raise RuntimeError("source_time_base_or_start_time_invalid") from None
    if base <= 0 or not math.isfinite(start):
        raise RuntimeError("source_time_base_or_start_time_invalid")
    return base, start


def _extract_one(
    source: Path,
    requested_seconds: float,
    temporary: Path,
    ffmpeg: str,
    time_base: Fraction,
    start_time: float,
    max_drift_seconds: float,
) -> dict[str, Any]:
    command = [
        ffmpeg, "-hide_banner", "-loglevel", "info",
        "-ss", f"{requested_seconds:.6f}", "-copyts", "-accurate_seek",
        "-i", str(source), "-map", "0:v:0", "-vf", "showinfo",
        "-frames:v", "1", "-an", "-c:v", "png", "-f", "image2",
        "-update", "1", "-y", str(temporary),
    ]
    result = subprocess.run(command, text=True, capture_output=True, check=False, timeout=90)
    bases = TIME_BASE_RE.findall(result.stderr)
    if len(bases) != 1 or Fraction(bases[0]) != time_base:
        raise RuntimeError("seek_source_time_base_unverified")
    pts_rows = PTS_RE.findall(result.stderr)
    if not pts_rows or result.returncode or not temporary.is_file() or temporary.stat().st_size == 0:
        raise RuntimeError("seek_frame_extract_failed")

    pts_ticks = int(pts_rows[0][0])
    reported_seconds = float(pts_rows[0][1])
    actual_seconds = float(Fraction(pts_ticks) * time_base)
    if abs(reported_seconds - actual_seconds) > float(time_base) / 2 + 1e-9:
        raise RuntimeError("seek_frame_pts_time_mismatch")
    clip_seconds = actual_seconds - start_time
    drift = clip_seconds - requested_seconds
    if drift < -float(time_base) / 2 or drift > max_drift_seconds:
        raise RuntimeError(f"seek_frame_time_drift:{drift:.6f}")
    with Image.open(temporary) as image:
        image.verify()
    with Image.open(temporary) as image:
        width, height = image.size
    return {
        "requested_clip_seconds": requested_seconds,
        "actual_source_pts_ticks": pts_ticks,
        "source_time_base": f"{time_base.numerator}/{time_base.denominator}",
        "actual_source_seconds": actual_seconds,
        "actual_clip_seconds": clip_seconds,
        "time_drift_seconds": drift,
        "timecode": timecode(clip_seconds),
        "filename_timecode_0_1s": filename_timecode(clip_seconds),
        "image_dimensions": [width, height],
        "extraction_method": "accurate_input_seek_with_verified_source_pts",
    }


def extract_selected_frames(
    source: Path,
    targets: list[tuple[float, Path]],
    source_root: Path,
    ffmpeg: str = "ffmpeg",
    ffprobe: str = "ffprobe",
    expected_source_sha256: str | None = None,
    expected_source_size: int | None = None,
    expected_source_mtime_ns: int | None = None,
    max_drift_seconds: float = 0.25,
) -> list[dict[str, Any]]:
    if not targets:
        raise ValueError("至少需要一个已选定的截图时间点")
    if not math.isfinite(max_drift_seconds) or max_drift_seconds < 0:
        raise ValueError("max_drift_seconds必须为非负有限值")
    if source.expanduser().is_symlink():
        raise ValueError("拒绝通过符号链接读取源视频")
    source = source.expanduser().resolve()
    source_root = source_root.expanduser().resolve()
    if not source.is_file() or source.is_symlink():
        raise ValueError("源视频不存在或为符号链接")
    try:
        source.relative_to(source_root)
    except ValueError:
        raise ValueError("源视频必须位于指定源目录内") from None

    before = source.stat()
    if (expected_source_size is None) != (expected_source_mtime_ns is None):
        raise ValueError("source_size和source_mtime_ns必须同时提供")
    if expected_source_size is not None and (
        before.st_size != expected_source_size or before.st_mtime_ns != expected_source_mtime_ns
    ):
        raise RuntimeError("source_changed_since_manifest")
    if expected_source_sha256 and expected_source_size is None:
        raise ValueError("复用source_sha256时必须同时提供size和mtime_ns")
    source_sha = expected_source_sha256 or sha256_file(source)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", source_sha):
        raise ValueError("source_sha256格式无效")
    time_base, start_time = probe_timing(ffprobe, source)

    normalized: list[tuple[float, Path]] = []
    seen_times: set[float] = set()
    seen_outputs: set[Path] = set()
    for seconds, output_value in targets:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise ValueError("截图时间必须为秒数")
        seconds = float(seconds)
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("截图时间必须为非负有限值")
        output_value = Path(output_value).expanduser()
        if output_value.is_symlink():
            raise ValueError("拒绝通过符号链接写入截图")
        output = output_value.resolve()
        try:
            output.relative_to(source_root)
        except ValueError:
            raise ValueError("输出图片必须位于指定源目录内") from None
        if output.suffix.lower() != ".png":
            raise ValueError("输出图片必须使用.png")
        if seconds in seen_times or output in seen_outputs:
            raise ValueError("截图时间或输出路径重复")
        if output.exists():
            raise FileExistsError(f"拒绝覆盖已有图片:{output}")
        seen_times.add(seconds)
        seen_outputs.add(output)
        normalized.append((seconds, output))

    cache = source_root / ".short-drama-cache"
    cache.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    published: list[Path] = []
    try:
        with tempfile.TemporaryDirectory(prefix="selected-frames-", dir=cache) as temp_dir:
            temp_root = Path(temp_dir)
            staged: list[tuple[Path, Path, dict[str, Any]]] = []
            final_paths: set[Path] = set()
            for index, (seconds, output) in enumerate(normalized):
                temporary = temp_root / f"frame-{index:04d}.png"
                item = _extract_one(
                    source, seconds, temporary, ffmpeg, time_base, start_time, max_drift_seconds
                )
                final_output = output_with_actual_timecode(output, item["actual_clip_seconds"])
                if final_output in final_paths or final_output.exists():
                    raise FileExistsError(f"按实际帧时码生成的图片路径冲突:{final_output}")
                final_paths.add(final_output)
                item.update({
                    "source_video": str(source),
                    "source_sha256": source_sha,
                    "source_size": before.st_size,
                    "source_mtime_ns": before.st_mtime_ns,
                    "image_file": str(final_output),
                })
                staged.append((temporary, final_output, item))

            after = source.stat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
            ):
                raise RuntimeError("source_changed_during_frame_extraction")
            for temporary, output, item in staged:
                output.parent.mkdir(parents=True, exist_ok=True)
                if output.exists():
                    raise FileExistsError(f"输出图片在发布前已出现:{output}")
                temporary.replace(output)
                published.append(output)
                records.append(item)
    except Exception:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    return records


def main() -> int:
    parser = argparse.ArgumentParser(description="快速定位已选时间点，验证真实源PTS后批量提取PNG")
    parser.add_argument("source", type=Path)
    parser.add_argument("targets_json", type=Path, help='[{"seconds": 3.2, "output": "stage/image.png"}]')
    parser.add_argument("--source-root", type=Path, default=None)
    parser.add_argument("--source-sha256", default=None)
    parser.add_argument("--source-size", type=int, default=None)
    parser.add_argument("--source-mtime-ns", type=int, default=None)
    parser.add_argument("--max-drift-seconds", type=float, default=0.25)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    source_root = (args.source_root or args.source.parent).expanduser().resolve()
    try:
        payload = json.loads(args.targets_json.expanduser().read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload = payload.get("targets")
        if not isinstance(payload, list):
            raise ValueError("targets_json必须是列表或包含targets列表的对象")
        targets = []
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("每个目标必须是对象")
            output = Path(str(item.get("output") or ""))
            if not output.is_absolute():
                output = source_root / output
            targets.append((item.get("seconds"), output))
        result = extract_selected_frames(
            args.source, targets, source_root, args.ffmpeg, args.ffprobe,
            args.source_sha256, args.source_size, args.source_mtime_ns,
            args.max_drift_seconds,
        )
    except (ValueError, FileExistsError, RuntimeError, OSError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
