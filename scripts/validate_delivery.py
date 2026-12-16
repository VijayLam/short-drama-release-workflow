#!/usr/bin/env python3
"""短剧二次发行验收器，支持全量或单集合格包的部分验收。

验收以生成清单.json声明的包集合为准，不以目录前缀猜测包。
两种模式都严格检查已交付包。默认模式还要求全剧角色扫描完成；--partial
只允许交付清单标记为 partial 的已完成集数，不把部分结果判成全剧完成。
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import re
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from PIL import Image, ImageFilter, ImageStat
from docx_text import read_docx_text
from workflow_state import flat_package_issues, state_file, validate_visible_delivery_root

REQUIRED = ["镜头", "人物", "台词", "字幕", "BGM", "音效", "尾帧", "禁止项"]
FORBIDDEN = ("待补", "时间待定", "自行发挥", "见 Excel", "TODO", "字幕：字幕：", "第一帧")
TIME_RE = re.compile(r"(\d+(?:\.\d+)?)\s*[—-]\s*(\d+(?:\.\d+)?)\s*秒")
SHOT_HEAD_RE = re.compile(r"^###\s*镜头[^\n]*?(\d+(?:\.\d+)?)\s*[—-]\s*(\d+(?:\.\d+)?)\s*秒", re.M)
PERSON_NAME_RE = re.compile(r"^人物_.+?_.+?_.+?_第\d+集_\d+分\d+(?:\.\d+)?秒$")
SCENE_NAME_RE = re.compile(r"^场景_.+?_.+?_第\d+集_\d+分\d+(?:\.\d+)?秒$")
IMAGE_REF_RE = re.compile(r"[\w\u4e00-\u9fff（）()【】\[\]、，,。._\-]+\.(?:png|jpg|jpeg|webp)", re.I)
DEFAULT_SCRIPT_CONTRACT = {
    "total_duration_seconds": 30.0,
    "segment_boundary_seconds": 15.0,
    "min_shots": 8,
    "max_shots": 12,
}


def normalize_role(value: str) -> str:
    return str(value or "").strip().replace("-", "_")


def person_identity(path: Path, registered: set[str]) -> str:
    label = path.stem.split("_", 2)[1]
    full = normalize_role(label)
    return full if full in registered else normalize_role(label.partition("-")[2] or label)


def parse_episode_number(value: Any) -> int | None:
    match = re.search(r"\d+", str(value or ""))
    return int(match.group()) if match else None


def normalize_script_contract(manifest: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    raw = manifest.get("script_contract", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        return dict(DEFAULT_SCRIPT_CONTRACT), ["script_contract必须为对象"]

    issues: list[str] = []
    contract = dict(DEFAULT_SCRIPT_CONTRACT)
    try:
        duration = float(raw.get("total_duration_seconds", contract["total_duration_seconds"]))
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError
        contract["total_duration_seconds"] = duration
    except (TypeError, ValueError):
        issues.append("script_contract.total_duration_seconds必须为正数")

    default_boundary = contract["total_duration_seconds"] / 2
    try:
        boundary = float(raw.get("segment_boundary_seconds", default_boundary))
        if not math.isfinite(boundary) or not 0 < boundary < contract["total_duration_seconds"]:
            raise ValueError
        contract["segment_boundary_seconds"] = boundary
    except (TypeError, ValueError):
        issues.append("script_contract.segment_boundary_seconds必须位于总时长范围内")

    for field in ("min_shots", "max_shots"):
        value = raw.get(field, contract[field])
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            issues.append(f"script_contract.{field}必须为正整数")
        else:
            contract[field] = value
    if contract["min_shots"] > contract["max_shots"]:
        issues.append("script_contract.min_shots不能大于max_shots")
    return contract, issues


def _episode_value(value: Any) -> int | None:
    if isinstance(value, dict):
        for key in ("episode", "episode_key", "episode_number", "集数", "出现集数"):
            if key in value:
                parsed = parse_episode_number(value[key])
                if parsed is not None:
                    return parsed
        return None
    return parse_episode_number(value)


def scope_registry_to_episode(
    registry: dict[str, Any], episode_number: int
) -> tuple[dict[str, Any], list[str]]:
    """Build a registry view for one package so unrelated episodes cannot block it."""
    scoped = copy.deepcopy(registry)
    scans = registry.get("episode_scans", {})
    scans = scans if isinstance(scans, dict) else {}
    matching_scans = {
        str(key): value
        for key, value in scans.items()
        if parse_episode_number(key) == episode_number
    }
    scope_issues: list[str] = []
    if not matching_scans:
        scope_issues.append(f"第{episode_number}集:角色注册表缺少本集扫描记录")

    chars = registry.get("characters", {})
    if isinstance(chars, list):
        chars = {
            str(item.get("人物名", "")): item
            for item in chars if isinstance(item, dict) and item.get("人物名")
        }
    if not isinstance(chars, dict):
        chars = {}

    candidate_episodes: dict[str, set[int]] = {}
    role_episodes: dict[str, set[int]] = {}
    for key, record in chars.items():
        if not isinstance(record, dict):
            continue
        appearances = record.get("出现集数", record.get("appearance_episodes", []))
        if isinstance(appearances, list):
            for appearance in appearances:
                number = _episode_value(appearance)
                if number is not None:
                    role_episodes.setdefault(normalize_role(str(key)), set()).add(number)
                    role_episodes.setdefault(normalize_role(str(record.get("人物名") or key)), set()).add(number)

    relevant_roles: set[str] = set()
    for key, scan in matching_scans.items():
        if not isinstance(scan, dict):
            continue
        for field in ("script_visible_roles", "registered_roles"):
            values = scan.get(field, [])
            if isinstance(values, list):
                relevant_roles.update(normalize_role(str(value)) for value in values)
        audit = scan.get("source_person_audit")
        if not isinstance(audit, dict):
            continue
        visible = audit.get("source_visible_characters", [])
        if isinstance(visible, list):
            relevant_roles.update(normalize_role(str(value)) for value in visible)
        candidates = audit.get("candidates", [])
        if isinstance(candidates, list):
            for candidate in candidates:
                if not isinstance(candidate, dict):
                    continue
                candidate_id = str(candidate.get("candidate_id") or "")
                if candidate_id:
                    candidate_episodes.setdefault(candidate_id, set()).add(episode_number)
                role = candidate.get("character_id")
                if role and candidate.get("resolution") == "character":
                    relevant_roles.add(normalize_role(str(role)))
        unresolved = audit.get("unresolved_candidates", [])
        if isinstance(unresolved, list):
            for candidate_id in unresolved:
                candidate_episodes.setdefault(str(candidate_id), set()).add(episode_number)

    for role, appearances in role_episodes.items():
        if episode_number in appearances:
            relevant_roles.add(role)
    selected_chars: dict[str, Any] = {}
    for key, record in chars.items():
        if not isinstance(record, dict):
            continue
        normalized_names = {
            normalize_role(str(key)),
            normalize_role(str(record.get("人物名") or key)),
        }
        if normalized_names & relevant_roles:
            selected = copy.deepcopy(record)
            for field in ("出现集数", "appearance_episodes"):
                if field in selected:
                    selected[field] = [episode_number]
            selected_chars[str(key)] = selected
            if record.get("人物名"):
                relevant_roles.add(normalize_role(str(record["人物名"])) )

    def filter_rows(field: str) -> list[Any]:
        selected: list[Any] = []
        for item in registry.get(field, []) or []:
            number = _episode_value(item)
            if number is None:
                candidate_id = ""
                role_id = ""
                if isinstance(item, dict):
                    candidate_id = str(item.get("candidate_id") or item.get("候选ID") or "")
                    role_id = normalize_role(str(item.get("character_id") or item.get("人物名") or item.get("role") or ""))
                else:
                    text = str(item)
                    candidate_id = text
                    role_id = normalize_role(text)
                candidate_eps = candidate_episodes.get(candidate_id, set())
                role_eps = role_episodes.get(role_id, set())
                all_eps = candidate_eps | role_eps
                if len(all_eps) == 1:
                    number = next(iter(all_eps))
                else:
                    scope_issues.append(f"注册表{field}条目未能唯一关联集数:{item}")
                    continue
            if number == episode_number:
                selected.append(item)
        return selected

    scoped["episode_scans"] = matching_scans
    scoped["scanned_episodes"] = [episode_number] if matching_scans else []
    scoped["characters"] = selected_chars
    scoped["pending_new_characters"] = filter_rows("pending_new_characters")
    scoped["unmatched_candidates"] = filter_rows("unmatched_candidates")
    return scoped, scope_issues


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def file_identity(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return (st.st_dev, st.st_ino, st.st_size)


def check_image(path: Path, cache: dict[tuple[int, int, int], list[str]]) -> list[str]:
    key = file_identity(path)
    if key in cache:
        return list(cache[key])
    issues: list[str] = []
    try:
        with Image.open(path) as im:
            im.verify()
        with Image.open(path) as opened:
            if min(opened.size) < 480:
                issues.append(f"分辨率过低:{opened.size[0]}x{opened.size[1]}")
            with opened.convert("L") as im:
                small = im.resize((256, 256))
                mean = ImageStat.Stat(small.resize((64, 64))).mean[0]
                if mean < 8:
                    issues.append("过暗")
                edge_std = ImageStat.Stat(small.filter(ImageFilter.FIND_EDGES)).stddev[0]
                if edge_std < 8.0:
                    issues.append(f"清晰度不足:边缘锐度{edge_std:.2f}")
    except Exception as exc:
        issues.append(f"无法读取:{type(exc).__name__}")
    cache[key] = list(issues)
    return issues


def validate_source_evidence(
    root: Path,
    manifest: dict[str, Any],
    partial: bool = False,
) -> list[str]:
    issues: list[str] = []
    if not manifest:
        return ["缺少或无法读取生成清单.json"]
    if manifest.get("schema", 0) < 2:
        issues.append("生成清单schema低于2：缺少生产级运行证据")
    if not manifest.get("run_id"):
        issues.append("生成清单缺少run_id")
    if not manifest.get("source_manifest"):
        issues.append("生成清单缺少source_manifest，无法绑定源视频指纹")
    if not manifest.get("config_fingerprint"):
        issues.append("生成清单缺少config_fingerprint")
    _, contract_issues = normalize_script_contract(manifest)
    issues.extend(contract_issues)
    scope = str(manifest.get("delivery_scope") or "full")
    if partial:
        if scope != "partial":
            issues.append("部分验收必须在生成清单中标记delivery_scope=partial")
        if str(manifest.get("delivery_status") or "") != "partial":
            issues.append("部分验收必须标记delivery_status=partial")
        accepted_gates = {"passed_for_scanned_episodes", "partial_pass"}
    else:
        if scope != "full":
            issues.append(f"全量验收不能接受部分交付清单:{scope}")
        accepted_gates = {"passed", "通过"}
    if str(manifest.get("registry_gate") or "").lower() not in accepted_gates:
        issues.append(f"人物注册表交付门禁未通过:{manifest.get('registry_gate')}")
    packages = manifest.get("packages")
    if not isinstance(packages, list) or not packages:
        issues.append("生成清单packages不是非空列表")
    package_names: list[str] = []
    for item in packages or []:
        if not isinstance(item, dict) or not item.get("package"):
            issues.append("生成清单含无效package记录")
            continue
        name = str(item["package"])
        if Path(name).name != name or name in {".", ".."}:
            issues.append(f"package名称存在路径穿越风险:{name}")
        package_names.append(name)
        if not item.get("episode") or not item.get("variant"):
            issues.append(f"package缺少episode或variant:{name}")
        elif str(item.get("variant")) != "输出款":
            issues.append(f"package类型只允许输出款:{name}:{item.get('variant')}")
        episode_number = parse_episode_number(item.get("episode"))
        if episode_number is not None and name != f"{episode_number:02d}_输出款_第{episode_number:02d}集":
            issues.append(f"单集目录名必须按NN_输出款_第NN集格式:{name}")
        if not item.get("artifact_id"):
            issues.append(f"package缺少artifact_id:{name}")
    if len(package_names) != len(set(package_names)):
        issues.append("生成清单存在重复package名称")
    return issues


def validate_registry(
    root: Path,
    source_count: int | None,
    source_root: Path | None = None,
    registry_data: dict[str, Any] | None = None,
) -> list[str]:
    path = state_file(root, "人物角色注册表.json")
    if registry_data is None and not path.exists():
        return ["缺少人物角色注册表.json"]
    data = registry_data if registry_data is not None else read_json(path)
    if not data:
        return ["人物角色注册表.json无法读取或为空"]
    issues: list[str] = []
    chars = data.get("characters", {})
    if isinstance(chars, list):
        chars = {str(item.get("人物名", "")): item for item in chars if isinstance(item, dict)}
    if not isinstance(chars, dict):
        return ["人物角色注册表缺少characters对象"]
    source_root = (source_root or root.parent).expanduser().resolve()
    roles = {normalize_role(name): record for name, record in chars.items() if isinstance(record, dict)}
    required_evidence = ("run_id", "source_manifest_sha256", "episode_scans", "scanned_episodes")
    for key in required_evidence:
        if not data.get(key):
            issues.append(f"人物注册表缺少真实证据字段:{key}")
    scanned = data.get("scanned_episodes", [])
    if source_count is not None:
        try:
            expected = set(range(1, int(source_count) + 1))
            actual = {int(x) for x in scanned}
            if actual != expected:
                issues.append(f"逐集扫描集合不一致:缺少={sorted(expected-actual)} 多出={sorted(actual-expected)}")
        except (TypeError, ValueError):
            issues.append("scanned_episodes格式错误")
    pending = data.get("pending_new_characters", [])
    unmatched = data.get("unmatched_candidates", [])
    if pending:
        issues.append(f"存在{len(pending)}个待核验人物")
    if unmatched:
        issues.append(f"存在{len(unmatched)}条未处理人物候选")
    scans = data.get("episode_scans", {})
    if not isinstance(scans, dict):
        issues.append("episode_scans不是对象")
    else:
        visible_by_episode: dict[int, set[str]] = {}
        for episode, scan in scans.items():
            if not isinstance(scan, dict) or scan.get("status") in {"failed", "blocked"}:
                issues.append(f"{episode}:逐集扫描未成功")
            if isinstance(scan, dict) and (scan.get("未登记人物") or scan.get("待核验人物")):
                issues.append(f"{episode}:仍有未登记或待核验人物")
            if not isinstance(scan, dict):
                continue
            try:
                episode_number = int(str(episode).lstrip("eE"))
            except ValueError:
                issues.append(f"{episode}:集数编号无效")
                continue
            audit = scan.get("source_person_audit")
            if not isinstance(audit, dict) or audit.get("status") != "complete":
                issues.append(f"{episode}:缺少独立原片人物出镜审核")
                continue
            expected_scenes = audit.get("expected_scene_ids")
            reviewed_scenes = audit.get("reviewed_scene_ids")
            if not isinstance(expected_scenes, list) or not expected_scenes:
                issues.append(f"{episode}:原片人物审核缺少场景清单")
                continue
            if not isinstance(reviewed_scenes, list):
                issues.append(f"{episode}:缺少本集场景覆盖清单")
                continue
            expected_ids = {str(value) for value in expected_scenes}
            reviewed_ids = {str(value) for value in reviewed_scenes}
            if len(expected_ids) != len(expected_scenes) or len(reviewed_ids) != len(reviewed_scenes):
                issues.append(f"{episode}:场景覆盖清单含重复ID")
            if expected_ids != reviewed_ids:
                issues.append(f"{episode}:本集场景覆盖不完整:缺少={sorted(expected_ids-reviewed_ids)} 多出={sorted(reviewed_ids-expected_ids)}")
            evidence = Path(str(audit.get("coverage_contact_sheet") or ""))
            if evidence.is_absolute() or ".." in evidence.parts or not evidence.parts:
                issues.append(f"{episode}:本集人物覆盖联系表路径无效")
            else:
                evidence_path = (source_root / evidence).resolve()
                try:
                    evidence_path.relative_to(source_root)
                except ValueError:
                    issues.append(f"{episode}:本集人物覆盖联系表越出源目录")
                else:
                    if evidence_path.is_symlink() or not evidence_path.is_file():
                        issues.append(f"{episode}:本集人物覆盖联系表不存在")
                    else:
                        try:
                            with Image.open(evidence_path) as evidence_image:
                                evidence_image.verify()
                        except Exception:
                            issues.append(f"{episode}:本集人物覆盖联系表图片无法读取")
            if not audit.get("reviewer") or not audit.get("reviewed_at"):
                issues.append(f"{episode}:原片人物出镜清点缺少审核人或时间")
            declared_visible = audit.get("source_visible_characters")
            if not isinstance(declared_visible, list):
                issues.append(f"{episode}:缺少原片出镜人物集合")
                declared_visible = []
            declared_ids = {normalize_role(str(value)) for value in declared_visible}
            if len(declared_ids) != len(declared_visible):
                issues.append(f"{episode}:原片出镜人物集合含重复角色")
            unresolved = audit.get("unresolved_candidates", [])
            if not isinstance(unresolved, list):
                issues.append(f"{episode}:unresolved_candidates必须是列表")
                unresolved = []
            if unresolved:
                issues.append(f"{episode}:仍有{len(unresolved)}个人物身份待确认")
            visible_by_episode[episode_number] = declared_ids
            for role in declared_ids:
                record = roles.get(role)
                if record is None:
                    issues.append(f"{episode}:原片出镜人物未登记到角色表:{role}")
                    continue
                role_name = str(record.get("人物名") or role)
                status = str(record.get("状态") or record.get("status") or "")
                appearances = record.get("出现集数", record.get("appearance_episodes", []))
                if not isinstance(appearances, list) or episode_number not in {int(x) for x in appearances if str(x).isdigit()}:
                    issues.append(f"{episode}/{role_name}:出镜人物未登记到该角色出现集数")
                assets = record.get("资产文件", record.get("assets", []))
                if status != "已确认" or not isinstance(assets, list) or not assets:
                    issues.append(f"{episode}/{role_name}:原片出镜人物缺少已确认人物图")
        for role, record in roles.items():
            appearances = record.get("出现集数", record.get("appearance_episodes", []))
            if not isinstance(appearances, list):
                issues.append(f"角色{role}:出现集数必须是列表")
                continue
            for value in appearances:
                try:
                    episode_number = int(value)
                except (TypeError, ValueError):
                    issues.append(f"角色{role}:出现集数编号无效:{value}")
                    continue
                if episode_number in visible_by_episode and role not in visible_by_episode[episode_number]:
                    issues.append(f"角色{role}:注册的第{episode_number}集出镜记录未出现在原片人物清单")
    for key, record in chars.items():
        if not isinstance(record, dict):
            issues.append(f"角色{key}:注册记录不是对象")
            continue
        name = str(record.get("人物名") or key)
        status = str(record.get("状态") or record.get("status") or "")
        if status in {"待核验", "pending", "blocked"}:
            issues.append(f"角色{name}:状态未通过:{status}")
        assets = record.get("资产文件", record.get("assets", []))
        if isinstance(assets, list) and len(assets) > 5:
            issues.append(f"角色{name}:资产超过5张")
        if status == "无合格单人物图" and not (record.get("排除证据") or record.get("exclusion_evidence")):
            issues.append(f"角色{name}:无合格单人物图但缺少逐图排除证据")
        review = record.get("review") or record.get("审核记录")
        if status == "已确认" and not review:
            issues.append(f"角色{name}:已确认但缺少审核记录")
    return issues


def validate_character_library(
    root: Path,
    registry: dict[str, Any],
    image_cache: dict[tuple[int, int, int], list[str]],
    check_unreferenced: bool = True,
) -> list[str]:
    """Validate registered character reference images stored inside episode packages."""
    issues: list[str] = []
    chars = registry.get("characters", {})
    if isinstance(chars, list):
        chars = {str(item.get("人物名", "")): item for item in chars if isinstance(item, dict)}
    scans = registry.get("episode_scans", {})
    visible_roles = {
        normalize_role(str(role))
        for scan in scans.values() if isinstance(scan, dict)
        for role in ((scan.get("source_person_audit") or {}).get("source_visible_characters", [])
                     if isinstance(scan.get("source_person_audit"), dict) else [])
    }
    if not visible_roles:
        return issues
    role_records = {normalize_role(str(k)): v for k, v in chars.items()} if isinstance(chars, dict) else {}
    for role in sorted(visible_roles):
        record = role_records.get(role)
        if not isinstance(record, dict):
            issues.append(f"角色{role}:原片出镜但角色表记录缺失")
            continue
        name = str(record.get("人物名") or role)
        assets = record.get("资产文件", record.get("assets", []))
        if not isinstance(assets, list) or not 1 <= len(assets) <= 5:
            issues.append(f"角色{name}:不同人物参考图数量必须为1—5张")
            continue
        if len(set(map(str, assets))) != len(assets):
            issues.append(f"角色{name}:人物素材清单含重复路径")
        try:
            if int(record.get("资产数量", len(assets)) or 0) != len(assets):
                issues.append(f"角色{name}:资产数量与资产文件清单不一致")
        except (TypeError, ValueError):
            issues.append(f"角色{name}:资产数量无效")
        review_rows = record.get("资产审核记录", [])
        reviews = {
            str(row.get("文件")): row
            for row in review_rows if isinstance(row, dict) and row.get("文件")
        } if isinstance(review_rows, list) else {}
        asset_hashes: dict[str, str] = {}
        for relative in assets:
            if not isinstance(relative, str) or Path(relative).is_absolute() or ".." in Path(relative).parts:
                issues.append(f"角色{name}:人物图片相对路径无效:{relative}")
                continue
            candidate = root / relative
            if (len(Path(relative).parts) != 2 or candidate.is_symlink() or candidate.parent.is_symlink()
                    or not re.fullmatch(r"(\d{2,})_输出款_第\1集", candidate.parent.name)):
                issues.append(f"角色{name}:人物图必须直接放在对应单集目录:{relative}")
                continue
            image_path = candidate.resolve()
            try:
                image_path.relative_to(root.resolve())
            except ValueError:
                issues.append(f"角色{name}:人物图片路径越出发行目录:{relative}")
                continue
            if not image_path.is_file():
                issues.append(f"角色{name}:登记的人物图不存在:{relative}")
                continue
            filename = image_path.name
            if not PERSON_NAME_RE.match(image_path.stem) or person_identity(image_path, {normalize_role(name)}) != normalize_role(name):
                issues.append(f"角色{name}:{filename}人物文件名或身份绑定错误")
            review = reviews.get(relative) or reviews.get(filename)
            if not isinstance(review, dict) or any(
                review.get(field) not in {"通过", "pass"}
                for field in ("单人", "无可见文字", "清晰度", "身份一致性")
            ):
                issues.append(f"角色{name}:{filename}缺少单人/无文字/清晰度/身份审核通过证据")
            if isinstance(review, dict):
                ocr_status = review.get("OCR状态", review.get("ocr_status"))
                ocr_engine = review.get("OCR引擎", review.get("ocr_engine"))
                ocr_text = review.get("OCR结果", review.get("ocr_text"))
                ocr_languages = review.get("OCR语言", review.get("ocr_languages"))
                if ocr_status != "complete" or not isinstance(ocr_text, list):
                    issues.append(f"角色{name}:{filename}缺少完整OCR结果")
                elif ocr_text:
                    issues.append(f"角色{name}:{filename}OCR发现可见文字")
                if not isinstance(ocr_engine, str) or not ocr_engine.strip():
                    issues.append(f"角色{name}:{filename}缺少OCR引擎信息")
                if not isinstance(ocr_languages, list) or not any(
                    language in {"zh-Hans", "zh-Hant", "chi_sim", "chi_tra"}
                    for language in ocr_languages
                ):
                    issues.append(f"角色{name}:{filename}缺少中文OCR语言证据")
                if not (review.get("来源集数") or review.get("source_episode")) or not (review.get("时间码") or review.get("timestamp")):
                    issues.append(f"角色{name}:{filename}缺少来源集数或时间码")
            issues.extend(f"{filename}:{issue}" for issue in check_image(image_path, image_cache))
            asset_hashes[relative] = hashlib.sha256(image_path.read_bytes()).hexdigest()
        coverage = record.get("视觉覆盖")
        if coverage is not None:
            if not isinstance(coverage, dict):
                issues.append(f"角色{name}:人物视觉覆盖必须为对象")
            else:
                bound = [coverage.get(key) for key in ("正脸表情", "全身或大半身", "动作或表情") if coverage.get(key)]
                if any(value not in assets for value in bound):
                    issues.append(f"角色{name}:视觉覆盖项未绑定已验收图片")
                if len(bound) != len(set(bound)):
                    issues.append(f"角色{name}:不同视觉覆盖项不能重复绑定同一截图")
                elif len({asset_hashes.get(value) for value in bound if value in asset_hashes}) != len(bound):
                    issues.append(f"角色{name}:不同视觉覆盖项不能引用内容重复的图片")
                variants = coverage.get("不同服装场景", [])
                if not isinstance(variants, list) or any(value not in assets for value in variants):
                    issues.append(f"角色{name}:不同服装/场景覆盖项引用错误")
                elif len(variants) != len(set(variants)) or any(value in bound for value in variants):
                    issues.append(f"角色{name}:不同服装/场景覆盖项必须引用独立图片")
                elif any(
                    value in asset_hashes and asset_hashes[value] in {asset_hashes.get(item) for item in bound}
                    for value in variants
                ):
                    issues.append(f"角色{name}:不同服装/场景图片与基础覆盖图片内容重复")
    return issues

def package_entries(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(item["package"]): item
        for item in manifest.get("packages", [])
        if isinstance(item, dict) and item.get("package")
    }


def validate_package_image_audit(
    expected: dict[str, Any] | None,
    person_files: list[Path],
    scene_files: list[Path],
) -> list[str]:
    """Require a text-free visual audit for every delivered image."""
    if expected is None:
        return []
    audit = expected.get("image_audit")
    if not isinstance(audit, dict):
        return ["生成清单缺少人物图/场景图无文字审核记录"]

    issues: list[str] = []
    for key, actual_files, label in (
        ("person_images", person_files, "人物图"),
        ("scene_images", scene_files, "场景图"),
    ):
        rows = audit.get(key)
        if not isinstance(rows, list):
            issues.append(f"生成清单缺少{label}审核列表")
            continue
        by_name = {
            str(row.get("file") or ""): row
            for row in rows if isinstance(row, dict) and row.get("file")
        }
        actual_names = {path.name for path in actual_files}
        audited_names = {Path(name).name for name in by_name}
        if len(by_name) != len(rows) or actual_names != audited_names:
            issues.append(f"生成清单{label}审核记录与实际图片不一致")
        for name, row in by_name.items():
            if row.get("ocr_status") != "complete" or not isinstance(row.get("ocr_text"), list):
                issues.append(f"{Path(name).name}:{label}缺少完整 OCR 文字检查证据")
            elif row.get("ocr_text"):
                issues.append(f"{Path(name).name}:{label}OCR 检出可见文字")
            if not str(row.get("ocr_engine") or "").strip():
                issues.append(f"{Path(name).name}:{label}缺少 OCR 引擎信息")
            languages = row.get("ocr_languages")
            if not isinstance(languages, list) or not all(isinstance(value, str) for value in languages):
                issues.append(f"{Path(name).name}:{label}缺少 OCR 识别语言证据")
            elif not any(value in {"zh-Hans", "zh-Hant", "chi_sim", "chi_tra"} for value in languages):
                issues.append(f"{Path(name).name}:{label}没有中文 OCR 识别能力")
            if row.get("manual_review") != "pass":
                issues.append(f"{Path(name).name}:{label}缺少原尺寸人工复核通过记录")
            if row.get("text_free") is not True or row.get("burned_subtitle") is True:
                issues.append(f"{Path(name).name}:{label}没有通过无可见文字检查")
            if row.get("clarity") not in {"pass", "通过"}:
                issues.append(f"{Path(name).name}:{label}没有通过清晰度检查")
            if key == "person_images" and row.get("single_person") is not True:
                issues.append(f"{Path(name).name}:人物图没有通过单人检查")
            if key == "scene_images" and (row.get("environment_clear") is not True or not isinstance(row.get("scene_empty"), bool)):
                issues.append(f"{Path(name).name}:场景图需确认空间清晰并记录是否有人")
    return issues


def validate_script_diversity(root: Path, expected: dict[str, dict[str, Any]]) -> list[str]:
    """Reject title-only variants and duplicate script bodies."""
    issues: list[str] = []
    by_episode: dict[str, list[tuple[str, str]]] = {}
    for package_name, item in expected.items():
        episode_number = parse_episode_number(item.get("episode"))
        default_script = f"第{episode_number or 1:02d}集_剧情脚本.docx"
        if Path(package_name).name != package_name or package_name in {".", ".."}:
            continue
        path = root / package_name / default_script
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        episode = str(item.get("episode") or "")
        by_episode.setdefault(episode, []).append((package_name, digest))
    for episode, rows in by_episode.items():
        if len(rows) > 1:
            issues.append(f"第{episode}集发行包数量超过1")
        seen: dict[str, list[str]] = {}
        for package_name, digest in rows:
            seen.setdefault(digest, []).append(package_name)
        if any(len(names) > 1 for names in seen.values()):
            duplicates = [names for names in seen.values() if len(names) > 1]
            issues.append(f"第{episode}集多个脚本存在重复内容哈希:{duplicates}")
    all_hashes: dict[str, list[str]] = {}
    for rows in by_episode.values():
        for package_name, digest in rows:
            all_hashes.setdefault(digest, []).append(package_name)
    for digest, names in all_hashes.items():
        if len(names) > 1:
            issues.append(f"跨包脚本内容重复:{names[:8]}")
    return issues


def validate_package(
    pkg: Path,
    expected: dict[str, Any] | None,
    registry_roles: set[str],
    registry_status: dict[str, str],
    image_cache: dict[tuple[int, int, int], list[str]],
    contract: dict[str, Any] | None = None,
) -> list[str]:
    issues: list[str] = []
    contract = contract or dict(DEFAULT_SCRIPT_CONTRACT)
    if pkg.is_symlink() or not pkg.is_dir():
        return [f"单集目录无效:{pkg.name}"]
    episode_number = parse_episode_number((expected or {}).get("episode") or pkg.name)
    script_name = f"第{episode_number or 1:02d}集_剧情脚本.docx"
    if expected and expected.get("script", script_name) != script_name:
        issues.append(f"脚本路径必须使用单集Word命名:{script_name}")
    expected_script = pkg / script_name
    if expected_script.is_symlink() or not expected_script.is_file():
        issues.append(f"每集必需的Word脚本不存在或为符号链接:{script_name}")
    if (pkg / "03_脚本").exists() or list(pkg.glob("*.md")):
        issues.append("每集脚本必须是文件夹根目录的DOCX，不得输出Markdown或旧03_脚本目录")
    images = sorted(p for p in pkg.iterdir() if not p.is_symlink() and p.is_file()
                    and p.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"})
    person_files = [p for p in images if p.name.startswith("人物_")]
    scene_files = [p for p in images if p.name.startswith("场景_")]
    image_names = {p.name for p in person_files + scene_files}
    issues.extend(flat_package_issues(pkg, image_names | {script_name}))
    role_counts: dict[str, int] = {}
    for p in person_files:
        if not PERSON_NAME_RE.match(p.stem):
            issues.append(f"{p.name}:人物文件名不符合规范")
        role = person_identity(p, registry_roles)
        role_counts[role] = role_counts.get(role, 0) + 1
        if role not in registry_roles:
            issues.append(f"{p.name}:人物角色未登记:{role}")
        elif registry_status.get(role) != "已确认":
            issues.append(f"{p.name}:人物角色未完成身份确认:{role}")
        issues.extend(f"{p.name}:{x}" for x in check_image(p, image_cache))
    for role, count in role_counts.items():
        if count > 5:
            issues.append(f"人物{role}图片超过5张")
    if len(scene_files) > 5:
        issues.append(f"场景图超过5张:{len(scene_files)}")
    for p in scene_files:
        if not SCENE_NAME_RE.match(p.stem):
            issues.append(f"{p.name}:场景文件名不符合规范")
        if any(token in p.stem for token in ("人物", "角色", "脸", "眼", "泪", "表情", "说话", "原片空间与道具")):
            issues.append(f"{p.name}:疑似人物近景或泛化场景名")
        issues.extend(f"{p.name}:{x}" for x in check_image(p, image_cache))
    issues.extend(validate_package_image_audit(expected, person_files, scene_files))
    if expected_script.is_file() and not expected_script.is_symlink():
        script = expected_script
        try:
            text = read_docx_text(script)
        except (OSError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError):
            issues.append(f"Word脚本无法读取:{script.name}")
            return issues
        if not text.strip():
            issues.append(f"Word脚本内容为空:{script.name}")
        if not scene_files:
            issues.append(f"{script.name}:缺少必需的无文字场景图")
        for token in REQUIRED:
            if token not in text:
                issues.append(f"{script.name}:缺少{token}")
        for token in FORBIDDEN:
            if token in text:
                issues.append(f"{script.name}:含占位词{token}")
        if "【一键复制开始】" not in text or "【一键复制结束】" not in text:
            issues.append(f"{script.name}:缺少一键复制范围")
        if text.count("【一键复制开始】") != 1 or text.count("【一键复制结束】") != 1:
            issues.append(f"{script.name}:一键复制标记不唯一")
        if text.find("【一键复制开始】") > text.find("【一键复制结束】"):
            issues.append(f"{script.name}:一键复制标记顺序错误")
        audit = (expected or {}).get("image_audit")
        scenes = audit.get("scene_images") if isinstance(audit, dict) else None
        if isinstance(scenes, list) and any(isinstance(row, dict) and row.get("scene_empty") is False for row in scenes):
            prompt = text.partition("【一键复制开始】")[2].partition("【一键复制结束】")[0]
            if "仅参考环境" not in prompt or "忽略图中人物" not in prompt:
                issues.append(f"{script.name}:含人场景图需在复制区说明仅参考环境，忽略图中人物")
        shot_blocks = [
            x for x in re.split(r"(?=^###\s*镜头)", text, flags=re.M)
            if x.lstrip().startswith("###") and "镜头" in x[:40]
        ]
        if not contract["min_shots"] <= len(shot_blocks) <= contract["max_shots"]:
            issues.append(
                f"{script.name}:镜头数必须为{contract['min_shots']}—{contract['max_shots']}，实际{len(shot_blocks)}"
            )
        shot_times = [(float(a), float(b)) for a, b in SHOT_HEAD_RE.findall(text)]
        if len(shot_times) != len(shot_blocks):
            issues.append(f"{script.name}:每个镜头必须有明确起止时间")
        duration = float(contract["total_duration_seconds"])
        boundary = float(contract["segment_boundary_seconds"])
        if not shot_times or shot_times[0][0] != 0.0 or abs(shot_times[-1][1] - duration) > 1e-6:
            issues.append(f"{script.name}:镜头时间轴必须覆盖0.0—{duration:g}秒")
        for prev, curr in zip(shot_times, shot_times[1:]):
            if abs(prev[1] - curr[0]) > 1e-6:
                issues.append(f"{script.name}:镜头时间轴有空档或重叠:{prev[1]}->{curr[0]}")
        if not any(abs(a - boundary) < 1e-6 or abs(b - boundary) < 1e-6 for a, b in shot_times):
            issues.append(f"{script.name}:缺少{boundary:g}秒前后承接点")
        if "第一段尾帧" not in text or "第二段" not in text or "从上一段尾帧" not in text:
            issues.append(f"{script.name}:缺少前后{boundary:g}秒连续承接证据")
        if len(re.findall(r"权力变化|立场变化", text)) < 3:
            issues.append(f"{script.name}:权力/立场变化少于3次")
        if len(re.findall(r"转折", text)) < 2:
            issues.append(f"{script.name}:转折少于2次")
        if "讨论问题" not in text or "尾帧问题" not in text:
            issues.append(f"{script.name}:缺少讨论问题或尾帧问题")
        for idx, block in enumerate(shot_blocks, 1):
            if not re.search(r"动作|抬|放|压|指|转身|走|站|坐|推|拉|举|拍|移|停", block):
                issues.append(f"{script.name}:镜头{idx}缺少可执行动作")
            if not re.search(r"神态|表情|眼神|眉|嘴角|下颌|呼吸|视线|目光", block):
                issues.append(f"{script.name}:镜头{idx}缺少面部/神态细节")
            if "使用图片" not in block or "场景图" not in block:
                issues.append(f"{script.name}:镜头{idx}缺少人物/场景图片绑定")
            if "台词：无对白" in block and "字幕：无字幕" not in block:
                issues.append(f"{script.name}:镜头{idx}无对白却有强制字幕")
            if "字幕：无对白" in block:
                issues.append(f"{script.name}:镜头{idx}把无对白错误写成字幕")
            for ref in IMAGE_REF_RE.findall(block):
                if ref not in image_names:
                    issues.append(f"{script.name}:镜头{idx}引用不存在:{ref}")
    return issues


def main() -> int:
    parser = argparse.ArgumentParser(description="严格验收短剧二次发行包")
    parser.add_argument("root", type=Path)
    parser.add_argument("--manifest", type=Path, default=None, help="内部生成清单路径；默认读取隐藏运行状态目录")
    parser.add_argument("--partial", action="store_true", help="只验收生成清单中明确标记为 partial 的已完成集数")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    root = args.root.expanduser().resolve()
    manifest_path = (args.manifest or state_file(root, "生成清单.json")).expanduser().resolve()
    manifest = read_json(manifest_path)
    root_issues = validate_source_evidence(root, manifest, partial=args.partial)
    contract, contract_issues = normalize_script_contract(manifest)
    root_issues.extend(contract_issues)
    source_count = None if args.partial else manifest.get("source_count") if manifest else None
    source_manifest = manifest.get("source_manifest", {}) if manifest else {}
    source_root_value = source_manifest.get("source_root") if isinstance(source_manifest, dict) else None
    source_root = Path(str(source_root_value)).expanduser().resolve() if source_root_value else root.parent
    if manifest and not source_root_value:
        root_issues.append("source_manifest缺少source_root，无法核验原片人物审核证据")
    registry = read_json(state_file(root, "人物角色注册表.json"))
    if not args.partial:
        root_issues.extend(validate_registry(root, source_count, source_root, registry))
    image_cache: dict[tuple[int, int, int], list[str]] = {}
    if not args.partial:
        root_issues.extend(validate_character_library(root, registry, image_cache))
    expected = package_entries(manifest)
    actual_dirs = {
        p.name: p for p in root.iterdir()
        if not p.is_symlink() and p.is_dir() and not p.name.startswith(".") and p.name not in {"__pycache__"}
    } if root.is_dir() else {}
    actual_packages = {
        name: path
        for name, path in actual_dirs.items()
        if re.match(r"^\d{2,}_", name) and name in expected
    }
    expected_names = set(expected)
    actual_names = set(actual_packages)
    root_issues.extend(validate_visible_delivery_root(root, expected_names))
    for name in sorted(expected_names - actual_names):
        root_issues.append(f"缺少清单声明的发行包:{name}")
    for name in sorted(actual_names - expected_names):
        root_issues.append(f"存在清单未声明的发行包:{name}")
    if manifest.get("package_count") is not None and int(manifest["package_count"]) != len(expected_names):
        root_issues.append("package_count与packages集合数量不一致")
    chars = registry.get("characters", {}) if isinstance(registry, dict) else {}
    if isinstance(chars, list):
        chars = {str(x.get("人物名", "")): x for x in chars if isinstance(x, dict)}
    registry_roles = {normalize_role(k) for k in chars} if isinstance(chars, dict) else set()
    registry_status: dict[str, str] = {}
    if isinstance(chars, dict):
        for key, value in chars.items():
            if isinstance(value, dict):
                status = str(value.get("状态") or value.get("status") or "")
                registry_status[normalize_role(key)] = status
                if value.get("人物名"):
                    registry_status[normalize_role(value["人物名"])] = status
    issues: dict[str, list[str]] = {}
    for name in sorted(expected_names & actual_names):
        item = expected.get(name)
        package_issues: list[str] = []
        if args.partial:
            episode_number = parse_episode_number(item.get("episode") if item else None)
            if episode_number is None:
                package_issues.append(f"{name}:部分验收清单缺少可识别集数")
            else:
                scoped_registry, scope_issues = scope_registry_to_episode(registry, episode_number)
                package_issues.extend(scope_issues)
                package_issues.extend(
                    validate_registry(
                        root,
                        None,
                        source_root,
                        registry_data=scoped_registry,
                    )
                )
                package_issues.extend(
                    validate_character_library(
                        root,
                        scoped_registry,
                        image_cache,
                        check_unreferenced=False,
                    )
                )
        package_issues.extend(
            validate_package(
                actual_packages[name], item, registry_roles, registry_status, image_cache, contract
            )
        )
        issues[name] = package_issues

    if args.partial:
        packages_by_episode: dict[int, dict[str, dict[str, Any]]] = {}
        for name, item in expected.items():
            episode_number = parse_episode_number(item.get("episode"))
            if episode_number is not None:
                packages_by_episode.setdefault(episode_number, {})[name] = item
        for episode_packages in packages_by_episode.values():
            diversity_issues = validate_script_diversity(root, episode_packages)
            if diversity_issues:
                for name in episode_packages:
                    if name in issues:
                        issues[name].extend(diversity_issues)
    else:
        root_issues.extend(validate_script_diversity(root, expected))

    passed_packages = sorted(name for name, package_issues in issues.items() if not package_issues)
    blocked_packages = sorted(name for name, package_issues in issues.items() if package_issues)
    if args.partial:
        status = "partial_passed" if passed_packages and not root_issues else "blocked"
    else:
        status = "passed" if not root_issues and not blocked_packages else "blocked"
    result = {
        "root": str(root),
        "manifest": str(manifest_path),
        "delivery_scope": "partial" if args.partial else "full",
        "package_count": len(actual_packages),
        "expected_package_count": len(expected_names),
        "unique_image_checks": len(image_cache),
        "passed_packages": passed_packages,
        "blocked_packages": blocked_packages,
        "root_issues": root_issues,
        "issues": issues,
        "issue_count": len(root_issues) + sum(len(v) for v in issues.values()),
        "status": status,
    }
    print(json.dumps(result, ensure_ascii=False, indent=2) if args.json else f"packages={result['package_count']} issues={result['issue_count']} status={result['status']}")
    return 0 if result["status"] in {"passed", "partial_passed"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
