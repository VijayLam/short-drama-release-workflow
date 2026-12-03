#!/usr/bin/env python3
"""Extract one exact source frame by sequential decode and record its PTS."""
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


PTS_RE = re.compile(r"\bpts:\s*(-?\d+)\s+pts_time:\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))")
TIME_BASE_RE = re.compile(r"^(\d+)/(\d+)$")
FILTER_TIME_BASE_RE = re.compile(r"config in time_base:\s*(\d+/\d+)")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def time_base_seconds(value: str) -> float:
    match = TIME_BASE_RE.fullmatch(value)
    if not match:
        raise ValueError("time_base 必须是 num/den 格式")
    numerator, denominator = (int(part) for part in match.groups())
    if numerator <= 0 or denominator <= 0:
        raise ValueError("time_base 分子分母必须大于0")
    return numerator / denominator


def probe_dimensions(ffprobe: str, path: Path) -> tuple[int, int]:
    result = subprocess.run(
        [ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(path)],
        text=True,
        capture_output=True,
        check=False,
        timeout=20,
    )
    if result.returncode != 0:
        raise RuntimeError("ffprobe_image_failed")
    streams = json.loads(result.stdout).get("streams", [])
    if not streams:
        raise RuntimeError("image_has_no_video_stream")
    return int(streams[0]["width"]), int(streams[0]["height"])


def extract_frame(
    source: Path,
    expected_pts_ticks: int,
    time_base: str,
    output: Path,
    source_root: Path,
    ffmpeg: str,
    ffprobe: str,
    expected_source_sha256: str | None = None,
    expected_source_size: int | None = None,
    expected_source_mtime_ns: int | None = None,
) -> dict[str, Any]:
    if not isinstance(expected_pts_ticks, int):
        raise ValueError("源 PTS 必须是整数 ticks，不能从名义帧率换算帧序号")
    tick_seconds = time_base_seconds(time_base)
    expected_pts_seconds = expected_pts_ticks * tick_seconds
    if not math.isfinite(expected_pts_seconds) or expected_pts_seconds < 0:
        raise ValueError("源 PTS 与 time_base 必须对应非负有限时间")
    if source.expanduser().is_symlink() or output.expanduser().is_symlink():
        raise ValueError("拒绝通过符号链接读取源视频或写入输出图片")
    source = source.expanduser().resolve()
    source_root = source_root.expanduser().resolve()
    output = output.expanduser().resolve()
    if not source.is_file() or source.is_symlink():
        raise ValueError("源视频不存在或为符号链接")
    source_stat = source.stat()
    if (expected_source_size is None) != (expected_source_mtime_ns is None):
        raise ValueError("expected source size 和 mtime_ns 必须同时提供")
    if expected_source_size is not None and (
        source_stat.st_size != expected_source_size
        or source_stat.st_mtime_ns != expected_source_mtime_ns
    ):
        raise RuntimeError("source_changed_since_frame_index")
    if expected_source_sha256 is not None and expected_source_size is None:
        raise ValueError("复用源 SHA256 时必须同时提供 size 和 mtime_ns")
    if not inside(source, source_root) or not inside(output, source_root):
        raise ValueError("源视频与输出图片都必须位于指定源目录内")
    if output.suffix.lower() != ".png":
        raise ValueError("输出图片必须使用 .png")
    if output.exists():
        raise FileExistsError(f"拒绝覆盖已有图片: {output}")

    output.parent.mkdir(parents=True, exist_ok=True)
    source_sha = expected_source_sha256 or sha256_file(source)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", source_sha):
        raise ValueError("source_sha256 格式无效")
    relative = output.relative_to(source_root).as_posix()
    artifact_key = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:20]
    cache_root = source_root / ".short-drama-cache"
    preview = cache_root / "frame-previews" / f"{artifact_key}.png"
    evidence = cache_root / "frame-evidence" / f"{artifact_key}.json"
    if preview.exists() or evidence.exists():
        raise FileExistsError("该输出路径已有帧预览或提取证据，拒绝覆盖")

    with tempfile.NamedTemporaryFile(prefix=".frame-", suffix=".png", dir=output.parent, delete=False) as temp_file:
        temporary_frame = Path(temp_file.name)
    with tempfile.NamedTemporaryFile(prefix=".preview-", suffix=".png", dir=output.parent, delete=False) as temp_file:
        temporary_preview = Path(temp_file.name)

    try:
        filter_graph = f"select=eq(pts\\,{expected_pts_ticks}),showinfo"
        command = [
            ffmpeg, "-hide_banner", "-loglevel", "info", "-copyts", "-i", str(source),
            "-map", "0:v:0", "-vf", filter_graph, "-frames:v", "1", "-an",
            "-c:v", "png", "-f", "image2", "-update", "1", "-y", str(temporary_frame),
        ]
        result = subprocess.run(command, text=True, capture_output=True, check=False, timeout=300)
        filter_time_bases = FILTER_TIME_BASE_RE.findall(result.stderr)
        if len(filter_time_bases) != 1:
            raise RuntimeError(f"source_time_base_unverified:{len(filter_time_bases)}")
        if Fraction(filter_time_bases[0]) != Fraction(time_base):
            raise RuntimeError(f"source_time_base_mismatch:{filter_time_bases[0]}!={time_base}")
        pts_values = PTS_RE.findall(result.stderr)
        if not pts_values:
            if "Output file is empty" in result.stderr:
                raise RuntimeError("requested_source_pts_not_found")
            raise RuntimeError("sequential_frame_decode_no_pts")
        if result.returncode != 0 or temporary_frame.stat().st_size == 0:
            raise RuntimeError("sequential_frame_decode_failed")
        if len(pts_values) != 1:
            showinfo = "\n".join(line for line in result.stderr.splitlines() if "showinfo" in line)
            raise RuntimeError(f"expected_one_source_pts_got_{len(pts_values)}:{showinfo}")
        actual_pts_ticks = int(pts_values[0][0])
        actual_pts = float(pts_values[0][1])
        if actual_pts_ticks != expected_pts_ticks:
            raise RuntimeError(f"source_pts_mismatch:{actual_pts_ticks}!={expected_pts_ticks}")
        expected_seconds_from_ticks = float(Fraction(expected_pts_ticks) * Fraction(time_base))
        if abs(actual_pts - expected_seconds_from_ticks) > tick_seconds / 2 + 1e-9:
            raise RuntimeError("source_pts_timecode_mismatch")

        preview.parent.mkdir(parents=True, exist_ok=True)
        preview_command = [
            ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(temporary_frame),
            "-vf", "scale=w='min(480,iw)':h=-2:flags=lanczos", "-frames:v", "1",
            "-update", "1", "-y", str(temporary_preview),
        ]
        preview_result = subprocess.run(preview_command, text=True, capture_output=True, check=False, timeout=30)
        if preview_result.returncode != 0 or temporary_preview.stat().st_size == 0:
            raise RuntimeError("preview_thumbnail_failed")

        width, height = probe_dimensions(ffprobe, temporary_frame)
        preview_width, preview_height = probe_dimensions(ffprobe, temporary_preview)
        if preview_width > width or preview_height > height:
            raise RuntimeError("preview_thumbnail_was_upscaled")
        current_stat = source.stat()
        if (current_stat.st_dev, current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns) != (
            source_stat.st_dev, source_stat.st_ino, source_stat.st_size, source_stat.st_mtime_ns
        ):
            raise RuntimeError("source_changed_during_frame_extraction")
        temporary_frame.replace(output)
        temporary_preview.replace(preview)
        evidence_record = {
            "schema": 1,
            "source_video": str(source),
            "source_sha256": source_sha,
            "extraction_method": "ffmpeg_sequential_decode_select_source_pts_no_seek",
            "expected_source_pts_ticks": expected_pts_ticks,
            "source_time_base": time_base,
            "expected_source_pts_seconds": expected_seconds_from_ticks,
            "actual_source_pts_ticks": actual_pts_ticks,
            "actual_source_pts_seconds": actual_pts,
            "pts_delta_ticks": 0,
            "timecode_hhmmss_mmm": format_timecode(actual_pts),
            "filename_timecode_0_1s": format_filename_timecode(actual_pts),
            "image_file": str(output),
            "image_dimensions": [width, height],
            "preview_thumbnail": str(preview),
            "preview_dimensions": [preview_width, preview_height],
            "visual_review_status": "pending",
            "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "evidence_file": str(evidence),
        }
        atomic_json(evidence, evidence_record)
        return evidence_record
    except Exception:
        output.unlink(missing_ok=True)
        preview.unlink(missing_ok=True)
        evidence.unlink(missing_ok=True)
        raise
    finally:
        temporary_frame.unlink(missing_ok=True)
        temporary_preview.unlink(missing_ok=True)


def extract_frames(
    source: Path,
    targets: list[tuple[int, str, Path]],
    source_root: Path,
    ffmpeg: str,
    ffprobe: str,
    expected_source_sha256: str | None = None,
    expected_source_size: int | None = None,
    expected_source_mtime_ns: int | None = None,
) -> list[dict[str, Any]]:
    """Extract multiple exact PTS frames with one sequential source decode."""
    if not targets:
        raise ValueError("批量提取至少需要一个目标 PTS")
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

    source_stat = source.stat()
    if (expected_source_size is None) != (expected_source_mtime_ns is None):
        raise ValueError("expected source size 和 mtime_ns 必须同时提供")
    if expected_source_size is not None and (
        source_stat.st_size != expected_source_size
        or source_stat.st_mtime_ns != expected_source_mtime_ns
    ):
        raise RuntimeError("source_changed_since_frame_index")
    if expected_source_sha256 is not None and expected_source_size is None:
        raise ValueError("复用源 SHA256 时必须同时提供 size 和 mtime_ns")
    source_sha = expected_source_sha256 or sha256_file(source)
    if not re.fullmatch(r"[0-9a-fA-F]{64}", source_sha):
        raise ValueError("source_sha256 格式无效")

    normalized: list[tuple[int, str, Path, float]] = []
    seen_pts: set[int] = set()
    seen_outputs: set[Path] = set()
    for pts_ticks, time_base, output_value in targets:
        if isinstance(pts_ticks, bool) or not isinstance(pts_ticks, int):
            raise ValueError("源 PTS 必须是整数 ticks")
        tick_seconds = time_base_seconds(time_base)
        seconds = pts_ticks * tick_seconds
        if not math.isfinite(seconds) or seconds < 0:
            raise ValueError("源 PTS 与 time_base 必须对应非负有限时间")
        if pts_ticks in seen_pts:
            raise ValueError(f"批量提取包含重复 PTS:{pts_ticks}")
        seen_pts.add(pts_ticks)
        output_value = Path(output_value).expanduser()
        if output_value.is_symlink():
            raise ValueError("拒绝通过符号链接写入输出图片")
        output = output_value.resolve()
        try:
            output.relative_to(source_root)
        except ValueError:
            raise ValueError("输出图片必须位于指定源目录内") from None
        if output.suffix.lower() != ".png":
            raise ValueError("输出图片必须使用 .png")
        if output in seen_outputs:
            raise ValueError(f"批量提取包含重复输出路径:{output}")
        seen_outputs.add(output)
        normalized.append((pts_ticks, time_base, output, seconds))

    time_bases = {item[1] for item in normalized}
    if len(time_bases) != 1:
        raise ValueError("同一源视频的批量目标必须使用相同 time_base")
    normalized.sort(key=lambda item: item[0])

    cache_root = source_root / ".short-drama-cache"
    temp_root = cache_root / "frame-batch-tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    preview_paths: list[Path] = []
    evidence_paths: list[Path] = []
    final_records: list[dict[str, Any]] = []
    for _, _, output, _ in normalized:
        relative = output.relative_to(source_root).as_posix()
        artifact_key = hashlib.sha256(relative.encode("utf-8")).hexdigest()[:20]
        preview = cache_root / "frame-previews" / f"{artifact_key}.png"
        evidence = cache_root / "frame-evidence" / f"{artifact_key}.json"
        if output.exists() or preview.exists() or evidence.exists():
            raise FileExistsError(f"输出图片或证据已存在，拒绝覆盖:{output}")
        preview_paths.append(preview)
        evidence_paths.append(evidence)

    published: list[Path] = []
    try:
        with tempfile.TemporaryDirectory(prefix=".frame-batch-", dir=temp_root) as temporary_directory:
            temporary_root = Path(temporary_directory)
            pattern = temporary_root / "selected-%06d.png"
            pts_expression = "+".join(
                f"eq(pts\\,{pts_ticks})" for pts_ticks, _, _, _ in normalized
            )
            filter_graph = f"select={pts_expression},showinfo"
            command = [
                ffmpeg, "-hide_banner", "-loglevel", "info", "-copyts", "-i", str(source),
                "-map", "0:v:0", "-vf", filter_graph, "-fps_mode", "passthrough",
                "-frames:v", str(len(normalized)), "-an", "-c:v", "png", "-f", "image2",
                "-start_number", "0", "-y", str(pattern),
            ]
            result = subprocess.run(command, text=True, capture_output=True, check=False, timeout=180)
            filter_time_bases = FILTER_TIME_BASE_RE.findall(result.stderr)
            if len(filter_time_bases) != 1:
                raise RuntimeError(f"source_time_base_unverified:{len(filter_time_bases)}")
            source_time_base = normalized[0][1]
            if Fraction(filter_time_bases[0]) != Fraction(source_time_base):
                raise RuntimeError(f"source_time_base_mismatch:{filter_time_bases[0]}!={source_time_base}")
            pts_values = PTS_RE.findall(result.stderr)
            if not pts_values and "Output file is empty" in result.stderr:
                raise RuntimeError("requested_source_pts_not_found")
            if result.returncode != 0:
                raise RuntimeError("sequential_batch_frame_decode_failed")
            actual_pts = [int(item[0]) for item in pts_values]
            expected_pts = [item[0] for item in normalized]
            if actual_pts != expected_pts:
                raise RuntimeError(f"batch_source_pts_mismatch:{actual_pts}!={expected_pts}")
            temporary_frames = sorted(temporary_root.glob("selected-*.png"))
            if len(temporary_frames) != len(normalized) or any(not frame.stat().st_size for frame in temporary_frames):
                raise RuntimeError(f"batch_frame_count_mismatch:{len(temporary_frames)}!={len(normalized)}")

            staged: list[tuple[Path, Path, Path, dict[str, Any]]] = []
            time_base = normalized[0][1]
            for index, ((pts_ticks, _, output, _), temporary_frame, preview, evidence) in enumerate(
                zip(normalized, temporary_frames, preview_paths, evidence_paths)
            ):
                actual_seconds = float(pts_values[index][1])
                expected_from_ticks = float(Fraction(pts_ticks) * Fraction(time_base))
                if abs(actual_seconds - expected_from_ticks) > time_base_seconds(time_base) / 2 + 1e-9:
                    raise RuntimeError(f"batch_source_pts_timecode_mismatch:{pts_ticks}")
                temporary_preview = temporary_root / f"preview-{index:06d}.png"
                preview_command = [
                    ffmpeg, "-hide_banner", "-loglevel", "error", "-i", str(temporary_frame),
                    "-vf", "scale=w='min(480,iw)':h=-2:flags=lanczos", "-frames:v", "1",
                    "-update", "1", "-y", str(temporary_preview),
                ]
                preview_result = subprocess.run(preview_command, text=True, capture_output=True, check=False, timeout=30)
                if preview_result.returncode != 0 or not temporary_preview.is_file() or not temporary_preview.stat().st_size:
                    raise RuntimeError(f"batch_preview_thumbnail_failed:{pts_ticks}")
                width, height = probe_dimensions(ffprobe, temporary_frame)
                preview_width, preview_height = probe_dimensions(ffprobe, temporary_preview)
                if preview_width > width or preview_height > height:
                    raise RuntimeError(f"batch_preview_thumbnail_was_upscaled:{pts_ticks}")
                record = {
                    "schema": 1,
                    "source_video": str(source),
                    "source_sha256": source_sha,
                    "extraction_method": "ffmpeg_single_pass_sequential_decode_select_source_pts",
                    "expected_source_pts_ticks": pts_ticks,
                    "source_time_base": time_base,
                    "expected_source_pts_seconds": expected_from_ticks,
                    "actual_source_pts_ticks": actual_pts[index],
                    "actual_source_pts_seconds": actual_seconds,
                    "pts_delta_ticks": 0,
                    "timecode_hhmmss_mmm": format_timecode(actual_seconds),
                    "filename_timecode_0_1s": format_filename_timecode(actual_seconds),
                    "image_file": str(output),
                    "image_dimensions": [width, height],
                    "preview_thumbnail": str(preview),
                    "preview_dimensions": [preview_width, preview_height],
                    "visual_review_status": "pending",
                    "extracted_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                    "evidence_file": str(evidence),
                }
                staged.append((temporary_frame, output, temporary_preview, record))

            current_stat = source.stat()
            if (current_stat.st_dev, current_stat.st_ino, current_stat.st_size, current_stat.st_mtime_ns) != (
                source_stat.st_dev, source_stat.st_ino, source_stat.st_size, source_stat.st_mtime_ns
            ):
                raise RuntimeError("source_changed_during_batch_frame_extraction")

            for (temporary_frame, output, temporary_preview, record), preview, evidence in zip(
                staged, preview_paths, evidence_paths
            ):
                output.parent.mkdir(parents=True, exist_ok=True)
                preview.parent.mkdir(parents=True, exist_ok=True)
                evidence.parent.mkdir(parents=True, exist_ok=True)
                if output.exists() or preview.exists() or evidence.exists():
                    raise FileExistsError(f"批量提取目标在提交前已出现:{output}")
                temporary_frame.replace(output)
                published.append(output)
                temporary_preview.replace(preview)
                published.append(preview)
                atomic_json(evidence, record)
                published.append(evidence)
                final_records.append(record)
    except Exception:
        for path in published:
            path.unlink(missing_ok=True)
        raise
    return final_records


def format_timecode(seconds: float) -> str:
    millis_total = int(round(seconds * 1000))
    hours, millis_total = divmod(millis_total, 3_600_000)
    minutes, millis_total = divmod(millis_total, 60_000)
    whole_seconds, millis = divmod(millis_total, 1000)
    return f"{hours:02d}:{minutes:02d}:{whole_seconds:02d}.{millis:03d}"


def format_filename_timecode(seconds: float) -> str:
    minutes = int(seconds // 60)
    remainder = seconds - minutes * 60
    return f"{minutes:02d}分{remainder:04.1f}秒"


def main() -> int:
    parser = argparse.ArgumentParser(description="顺序解码并按源 PTS ticks 精确提取带证据的 PNG")
    parser.add_argument("source", type=Path, help="源视频")
    parser.add_argument("output", type=Path, help="源目录内的 stage 图片路径")
    parser.add_argument("--pts", type=int, required=True, help="ffprobe/showinfo记录的源 PTS ticks")
    parser.add_argument("--time-base", required=True, help="源视频帧时间基，例如 1/90000")
    parser.add_argument("--source-root", type=Path, default=None, help="源视频目录；默认源视频所在目录")
    parser.add_argument("--source-sha256", default=None, help="复用逐帧索引中的源 SHA256")
    parser.add_argument("--source-size", type=int, default=None, help="与 --source-sha256 配套的源文件大小")
    parser.add_argument("--source-mtime-ns", type=int, default=None, help="与 --source-sha256 配套的源 mtime_ns")
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()
    source = args.source.expanduser()
    source_root = (args.source_root or source.parent).expanduser()
    try:
        result = extract_frame(
            source, args.pts, args.time_base, args.output, source_root,
            args.ffmpeg, args.ffprobe,
            expected_source_sha256=args.source_sha256,
            expected_source_size=args.source_size,
            expected_source_mtime_ns=args.source_mtime_ns,
        )
    except (ValueError, FileExistsError, RuntimeError, OSError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
