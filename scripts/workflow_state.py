"""Resolve hidden workflow metadata without adding files to the visible delivery."""
from pathlib import Path
import shutil


STATE_PARENT = ".short-drama-cache/release-workflow"
LEGACY_STATE_FILES = (
    "run_manifest.json",
    "人物角色注册表.json",
    "生成清单.json",
    "source_manifest.json",
)


def state_dir(output: Path) -> Path:
    output = output.expanduser().resolve()
    return output.parent / STATE_PARENT / output.name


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
    issues: list[str] = []
    visible = [child for child in output.iterdir() if child.name != ".DS_Store"]
    issues.extend(
        f"正式输出根目录只允许普通逐集文件夹:{item.name}"
        for item in visible if item.is_symlink() or not item.is_dir()
    )
    actual_dirs = {item.name for item in visible if item.is_dir()}
    for name in sorted(actual_dirs - expected_packages):
        issues.append(f"正式输出根目录只允许逐集文件夹，发现额外目录:{name}")
    return issues


def flat_package_issues(package: Path, expected_files: set[str]) -> list[str]:
    """Only registered, regular files directly inside this episode are deliverable."""
    if package.is_symlink() or not package.is_dir():
        return [f"单集目录无效:{package.name}"]
    items = [p for p in package.iterdir() if p.name != '.DS_Store' or p.is_symlink() or not p.is_file()]
    invalid = {p.name for p in items if p.is_symlink() or not p.is_file()}
    invalid.update(expected_files.symmetric_difference(p.name for p in items))
    if invalid:
        return [f"单集文件夹必须只含平铺的人物图、场景图和Word脚本，检查:{', '.join(sorted(invalid))}"]
    return []
