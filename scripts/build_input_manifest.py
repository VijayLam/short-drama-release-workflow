#!/usr/bin/env python3
"""建立可恢复、可审计的短剧正式分集清单。

支持单个视频或源目录。默认只扫描直属视频文件。子目录视频必须显式使用
--include-subfolders，且重复集数、不可读视频和无法识别集数都会阻断
正式发行。单集失败会被记录到 manifest，其他集仍继续检查。
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".mkv", ".webm"}
EPISODE_PATTERNS = (
    re.compile(r"第\s*[-_ ]?(\d+|[零一二三四五六七八九十百两]+)\s*集"),
    re.compile(r"(?:第|(?<![a-z])ep?)\s*[-_ ]?(\d{1,3})(?![\da-z\u4e00-\u9fff])", re.I),
    re.compile(r"(?:^|[-_. ])(\d{1,3})(?=[-_. ]|$)"),
)


def check_environment() -> dict[str, Any]:
    """Probe local tools on demand, without opening videos or downloading models."""
    from audit_image_text import run_tesseract, run_vision
    from run_asr_batch import request_json, validate_loopback_host

    checks = {"python3.9+": sys.version_info >= (3, 9)}
    try:
        import xml.etree.ElementTree as ET
        import zipfile
        checks["docx"] = zipfile.zlib is not None and ET.fromstring("<word/>").tag == "word"
    except ImportError:
        checks["docx"] = False
    try:
        from PIL import Image
        checks["Pillow"] = bool(Image.new("RGB", (1, 1)))
    except (ImportError, OSError):
        checks["Pillow"] = False
    for tool in ("ffmpeg", "ffprobe"):
        try:
            checks[tool] = subprocess.run([tool, "-version"], capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            checks[tool] = False
    ocr = None
    for engine in ([run_vision, run_tesseract] if sys.platform == "darwin" else [run_tesseract]):
        try:
            ocr = engine([], 20)["engine"]
            break
        except (RuntimeError, OSError, subprocess.TimeoutExpired):
            continue
    checks["ocr"] = bool(ocr)
    audio = False
    if shutil.which("curl"):
        try:
            base = validate_loopback_host(os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434"))
            models = request_json(f"{base}/api/tags", timeout=2).get("models") or []
            audio = any(isinstance(m, dict) and "audio" in (m.get("capabilities") or []) for m in models)
        except (RuntimeError, ValueError, OSError):
            pass
    missing = [key for key, passed in checks.items() if not passed]
    return {"status": "blocked" if missing else "ready", "missing": missing,
            "checks": checks, "ocr_engine": ocr, "optional_asr_audio_model_detected": audio}


@dataclass
class EpisodeResult:
    episode_key: str | None
    path: str
    relative_path: str
    size: int | None
    mtime_ns: int | None
    sha256: str | None
    duration: float | None
    width: int | None
    height: int | None
    fps: str | None
    readable: bool
    status: str
    errors: list[str]


def natural_key(path: Path) -> tuple[Any, ...]:
    parts = re.split(r"(\d+)", path.name)
    return tuple(int(x) if x.isdigit() else x.lower() for x in parts)


def sha256_file(path: Path, chunk_size: int = 8 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            block = fh.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def source_manifest_fingerprint(episodes: list[dict[str, Any]]) -> str:
    pairs = sorted(
        (str(item["episode_key"]), str(item["sha256"]))
        for item in episodes
        if item.get("episode_key") and item.get("sha256")
    )
    raw = json.dumps(pairs, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def ffprobe(path: Path) -> tuple[dict[str, Any], str | None]:
    cmd = [
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height,r_frame_rate:format=duration",
        "-of", "json", str(path),
    ]
    try:
        raw = subprocess.check_output(cmd, text=True, stderr=subprocess.PIPE, timeout=30)
        data = json.loads(raw)
        streams = data.get("streams") or []
        if not streams:
            return {}, "没有可读视频流"
        stream = streams[0]
        fmt = data.get("format") or {}
        probe = {
            "duration": float(fmt["duration"]) if fmt.get("duration") else None,
            "width": int(stream["width"]) if stream.get("width") else None,
            "height": int(stream["height"]) if stream.get("height") else None,
            "fps": stream.get("r_frame_rate"),
        }
        if not probe["duration"] or not probe["width"] or not probe["height"]:
            return probe, "视频元数据不完整"
        return probe, None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return {}, f"ffprobe失败:{type(exc).__name__}"


def load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def episode_key_for(path: Path) -> str | None:
    stem = path.stem
    if not stem.isdecimal():
        stem = re.sub(r"[-_. ](?:360|480|540|720|1080|1440|2160)p?$", "", stem, flags=re.I)
    for pattern in EPISODE_PATTERNS:
        matches = pattern.findall(stem)
        if matches:
            token = matches[-1]
            if token.isdecimal():
                return f"e{int(token):03d}"
            number = digit = 0
            for char in token.replace("两", "二"):
                if char in "十百":
                    number += (digit or 1) * (10 if char == "十" else 100)
                    digit = 0
                else:
                    digit = digit * 10 + "零一二三四五六七八九".index(char)
            return f"e{number + digit:03d}"
    return None


def process_one(item: tuple[Path, Path, dict[str, Any], bool], single: bool = False) -> EpisodeResult:
    path, source_root, old, trust_metadata = item
    key = episode_key_for(path) or ("e001" if single else None)
    rel = path.relative_to(source_root).as_posix()
    old_item = old.get("by_relative_path", {}).get(rel, {})
    try:
        stat = path.stat()
        if (
            trust_metadata
            and (old_item.get("size"), old_item.get("mtime_ns")) == (stat.st_size, stat.st_mtime_ns)
            and old_item.get("path") == str(path)
            and old_item.get("status") == "ready"
            and old_item.get("sha256")
        ):
            digest = old_item["sha256"]
            probe = {k: old_item.get(k) for k in ("duration", "width", "height", "fps")}
            probe_error = None
        else:
            digest = sha256_file(path)
            probe, probe_error = ffprobe(path)
        errors = [probe_error] if probe_error else []
        if key is None:
            errors.append("无法从文件名识别集数")
        readable = not errors
        return EpisodeResult(
            episode_key=key,
            path=str(path),
            relative_path=rel,
            size=stat.st_size,
            mtime_ns=stat.st_mtime_ns,
            sha256=digest,
            duration=probe.get("duration"),
            width=probe.get("width"),
            height=probe.get("height"),
            fps=probe.get("fps"),
            readable=readable,
            status="ready" if readable else "failed",
            errors=errors,
        )
    except (OSError, ValueError) as exc:
        return EpisodeResult(
            episode_key=key,
            path=str(path),
            relative_path=rel,
            size=None,
            mtime_ns=None,
            sha256=None,
            duration=None,
            width=None,
            height=None,
            fps=None,
            readable=False,
            status="failed",
            errors=[f"文件读取失败:{type(exc).__name__}"],
        )


def discover_videos(source: Path, include_subfolders: bool) -> tuple[list[Path], list[dict[str, str]]]:
    videos: list[Path] = []
    excluded: list[dict[str, str]] = []
    for folder, children, names in os.walk(source):
        children[:] = [d for d in children if not d.startswith(".") and d not in {"原片提取", "二次创作发行"}]
        for name in names:
            path = Path(folder) / name
            if name.startswith(".") or path.suffix.lower() not in VIDEO_EXTS:
                continue
            if path.is_symlink():
                excluded.append({"path": str(path), "reason": "符号链接默认不作为正式输入"})
            elif path.is_file():
                videos.append(path)
        if not include_subfolders:
            break
    return sorted(videos, key=natural_key), excluded


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def main() -> int:
    parser = argparse.ArgumentParser(description="建立短剧正式分集索引和可审计缓存")
    parser.add_argument("source", type=Path, nargs="?", help="单个视频或包含正式短剧视频的源文件夹")
    parser.add_argument("--check", action="store_true", help="只检查本机环境，不生成索引")
    parser.add_argument("--cache", type=Path, default=None, help="缓存目录，默认源目录/.short-drama-cache")
    parser.add_argument("--workers", type=int, default=0, help="并行 worker 数，默认自动限制在1—4")
    parser.add_argument("--skill-version", default="2026.12-named-lead-role-gate-v13")
    parser.add_argument("--include-subfolders", action="store_true", help="显式允许扫描子目录视频")
    parser.add_argument("--trust-metadata-cache", action="store_true", help="仅在源文件不会被原地替换时，用大小和mtime跳过SHA256")
    args = parser.parse_args()

    if args.check:
        report = check_environment()
        print(json.dumps(report, ensure_ascii=False))
        return 2 if report["missing"] else 0
    if args.source is None:
        parser.error("请提供视频或文件夹路径")
    selected = args.source.expanduser()
    if selected.is_symlink():
        parser.error("请直接提供源视频或源目录，不能使用符号链接")
    selected = selected.resolve()
    single = selected.is_file() and selected.suffix.lower() in VIDEO_EXTS
    if not single and not selected.is_dir():
        parser.error(f"源路径不存在或不是支持的视频：{selected}")
    source = selected.parent if single else selected
    cache = (args.cache or (source / ".short-drama-cache")).expanduser()
    if cache.is_symlink():
        parser.error("不允许缓存目录指向符号链接")
    cache = cache.resolve()
    cache_file = cache / "manifest.json"
    old = load_json(cache_file)
    videos, excluded = ([selected], []) if single else discover_videos(source, args.include_subfolders)
    workers = args.workers or min(4, max(1, (os.cpu_count() or 2) - 1))
    workers = max(1, min(4, workers, len(videos)))
    started = time.time()
    jobs = [(path, source, old, args.trust_metadata_cache) for path in videos]
    with cf.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda job: process_one(job, single), jobs))
    results.sort(key=lambda item: natural_key(Path(item.relative_path)))

    duplicate_map: dict[str, list[str]] = {}
    for item in results:
        if item.episode_key:
            duplicate_map.setdefault(item.episode_key, []).append(item.relative_path)
    duplicates = {key: paths for key, paths in duplicate_map.items() if len(paths) > 1}
    for item in results:
        if item.episode_key in duplicates:
            item.status = "blocked"
            item.readable = False
            item.errors.append(f"重复集数:{item.episode_key}")

    result_dicts = [asdict(item) for item in results]
    failed = [item for item in result_dicts if item["status"] != "ready"]
    ready = [item for item in result_dicts if item["status"] == "ready"]
    payload = {
        "schema": 2,
        "skill_version": args.skill_version,
        "source": str(source),
        "scan_mode": "single_file" if single else ("recursive" if args.include_subfolders else "direct_children"),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "workers": workers,
        "elapsed_seconds": round(time.time() - started, 3),
        "status": "blocked" if failed or duplicates or not results else "ready",
        "source_manifest_sha256": source_manifest_fingerprint(ready),
        "episodes": ready,
        "failed": failed,
        "excluded": excluded,
        "duplicate_episode_keys": duplicates,
        "by_relative_path": {item["relative_path"]: item for item in result_dicts},
    }
    atomic_write_json(cache_file, payload)
    print(json.dumps({
        "source": str(source),
        "ready_episodes": len(ready),
        "failed": len(failed),
        "duplicates": sorted(duplicates),
        "status": payload["status"],
        "reason": "没有发现正式视频" if not results else None,
        "cache": str(cache_file),
        "elapsed_seconds": payload["elapsed_seconds"],
    }, ensure_ascii=False))
    return 0 if payload["status"] == "ready" else 2


if __name__ == "__main__":
    raise SystemExit(main())
