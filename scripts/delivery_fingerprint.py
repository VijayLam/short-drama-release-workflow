#!/usr/bin/env python3
"""Fingerprint the complete formal delivery tree, not only episode packages."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
from pathlib import Path
from typing import Any


SKIP_DIRS = {"stage", ".short-drama-cache", "__pycache__"}
SKIP_NAMES = {".DS_Store"}


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def canonical_manifest(path: Path) -> bytes:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("生成清单无法读取，不能建立交付指纹") from exc
    if not isinstance(value, dict):
        raise RuntimeError("生成清单必须是JSON对象")
    value.pop("delivery_fingerprint", None)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute(root: Path) -> dict[str, Any]:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"交付目录不存在:{root}")
    manifest_path = root / "生成清单.json"
    entries: list[tuple[str, str]] = []
    for path in sorted(root.rglob("*"), key=lambda item: item.relative_to(root).as_posix()):
        relative_path = path.relative_to(root)
        parts = relative_path.parts
        if any(part in SKIP_DIRS for part in parts) or path.name in SKIP_NAMES or path.name.endswith(".tmp"):
            continue
        relative = relative_path.as_posix()
        if path.is_symlink():
            entries.append((relative, "SYMLINK:" + str(path.readlink())))
        elif path.is_dir():
            entries.append((relative + "/", "DIRECTORY"))
        elif path.is_file():
            if path == manifest_path:
                digest = hashlib.sha256(canonical_manifest(path)).hexdigest()
            else:
                digest = sha256_file(path)
            entries.append((relative, digest))
    canonical = "\n".join(f"{path}\t{digest}" for path, digest in entries).encode("utf-8")
    return {
        "schema": 2,
        "fingerprint": hashlib.sha256(canonical).hexdigest(),
        "file_count": sum(not path.endswith("/") and digest != "DIRECTORY" and not digest.startswith("SYMLINK:") for path, digest in entries),
        "entry_count": len(entries),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="计算正式交付目录的完整内容指纹")
    parser.add_argument("root", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    started = time.perf_counter()
    result = compute(args.root)
    result["elapsed_seconds"] = round(time.perf_counter() - started, 4)
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else result["fingerprint"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
