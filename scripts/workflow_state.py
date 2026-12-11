"""Resolve hidden workflow metadata without adding files to the visible delivery."""
from pathlib import Path
import shutil


STATE_DIRNAME = ".short-drama-cache/release-workflow"
LEGACY_STATE_FILES = (
    "run_manifest.json",
    "人物角色注册表.json",
    "生成清单.json",
    "source_manifest.json",
)


def state_dir(output: Path) -> Path:
    return output / STATE_DIRNAME


def state_file(output: Path, name: str) -> Path:
    return state_dir(output) / name


def migrate_legacy_state(output: Path) -> list[str]:
    """Move known old root-level workflow metadata into hidden state, without overwriting."""
    output = output.expanduser().resolve()
    if not output.is_dir():
        return []
    legacy = [output / name for name in LEGACY_STATE_FILES if (output / name).is_file()]
    if not legacy:
        return []
    state = state_dir(output)
    conflicts = [path.name for path in legacy if (state / path.name).exists()]
    if conflicts:
        return conflicts
    state.mkdir(parents=True, exist_ok=True)
    for path in legacy:
        shutil.move(str(path), str(state / path.name))
    return []


def validate_visible_delivery_root(output: Path, expected_packages: set[str]) -> list[str]:
    """The visible delivery root contains only the requested episode folders."""
    if not output.is_dir():
        return ["正式输出目录不存在"]
    state = output / ".short-drama-cache"
    issues: list[str] = []
    if state.exists() and (state.is_symlink() or not state.is_dir()):
        issues.append("隐藏运行状态路径必须是输出目录内的普通目录")
    visible = [child for child in output.iterdir() if child.name not in {".DS_Store", ".short-drama-cache"}]
    issues.extend(
        f"正式输出根目录只允许普通逐集文件夹:{item.name}"
        for item in visible if item.is_symlink() or not item.is_dir()
    )
    actual_dirs = {item.name for item in visible if item.is_dir()}
    for name in sorted(actual_dirs - expected_packages):
        issues.append(f"正式输出根目录只允许逐集文件夹，发现额外目录:{name}")
    return issues


def validate_image_directory(path: Path) -> list[str]:
    """Image folders may contain only direct image files and Finder metadata."""
    if not path.is_dir():
        return [f"图片目录不存在:{path.name}"]
    issues: list[str] = []
    allowed = {".png", ".jpg", ".jpeg", ".webp"}
    for item in path.iterdir():
        if item.name == ".DS_Store":
            continue
        if item.is_symlink() or not item.is_file() or item.suffix.lower() not in allowed:
            issues.append(f"图片目录只允许图片文件:{path.name}/{item.name}")
    return issues

