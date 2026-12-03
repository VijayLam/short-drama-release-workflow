#!/usr/bin/env python3
"""Extract multiple exact source PTS frames with one sequential video decode."""
from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path

from extract_verified_frame import extract_frames


def main() -> int:
    parser = argparse.ArgumentParser(description="一次顺序解码并按多个源 PTS 精确提取 PNG")
    parser.add_argument("source", type=Path, help="源视频")
    parser.add_argument("targets_json", type=Path, help="目标列表 JSON: [{pts,time_base,output}, ...]")
    parser.add_argument("--source-root", type=Path, default=None, help="源目录；默认源视频所在目录")
    parser.add_argument("--source-sha256", default=None, help="复用输入 manifest 中的 SHA256")
    parser.add_argument("--source-size", type=int, default=None)
    parser.add_argument("--source-mtime-ns", type=int, default=None)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    args = parser.parse_args()

    source = args.source.expanduser()
    source_root = (args.source_root or source.parent).expanduser().resolve()
    targets_path = args.targets_json.expanduser().resolve()
    try:
        payload = json.loads(targets_path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload = payload.get("targets")
        if not isinstance(payload, list):
            raise ValueError("targets_json 必须是列表或包含 targets 列表的对象")
        targets = []
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("每个目标必须是对象")
            output = Path(str(item.get("output") or ""))
            if not output.is_absolute():
                output = source_root / output
            targets.append((item.get("pts"), str(item.get("time_base") or ""), output))
        result = extract_frames(
            source,
            targets,
            source_root,
            args.ffmpeg,
            args.ffprobe,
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
