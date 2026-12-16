#!/usr/bin/env python3
"""Validate original-footage extraction packages against current source evidence."""
from __future__ import annotations

import argparse
from datetime import datetime
from fractions import Fraction
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
import zipfile
import xml.etree.ElementTree as ET
from typing import Any

from PIL import Image

from path_guard import OutputPathError, resolve_output_path
from docx_text import read_docx_text
from workflow_state import state_file, flat_package_issues, validate_visible_delivery_root

TEXT_STATES = {
    "plot_verified",
    "audio_human_verified",
    "embedded_subtitle_complete",
    "caption_text_only",
    "asr_draft",
    "partial",
}
FULL_TEXT_STATES = {"plot_verified", "audio_human_verified", "embedded_subtitle_complete"}
OCR_LANGUAGES = {"zh-Hans", "zh-Hant", "chi_sim", "chi_tra"}
REQUIRED_STAGES = {"input_manifest", "role_scene_coverage", "asset_extract_ocr", "script", "validation"}
CONFIRMED_IDENTITY = {"confirmed", "已确认"}
VALID_GENDERS = {"女", "男", "未知"}
LEAD_ROLES = {"女主", "男主", "第二女主", "第二男主", "主角", "群像主角"}
VALID_ROLES = {"女主", "男主", "女配", "男配", "反派", "家属", "长辈", "其他", "待确认", "主角", "第二女主", "第二男主", "儿童角色", "群像主角", "配角"}


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def episode_key(value: Any) -> str:
    text = str(value).strip().lower()
    match = re.fullmatch(r"e?(\d+)", text)
    return f"e{int(match.group(1)):03d}" if match else text


def input_hashes(manifest: dict[str, Any]) -> dict[str, str]:
    return {
        episode_key(item.get("episode_key")): str(item.get("sha256"))
        for item in manifest.get("episodes", [])
        if isinstance(item, dict)
        and item.get("status") == "ready"
        and item.get("episode_key")
        and re.fullmatch(r"[0-9a-fA-F]{64}", str(item.get("sha256", "")))
    }


def source_fingerprint(hashes: dict[str, str]) -> str:
    raw = json.dumps(sorted(hashes.items()), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def safe_file(root: Path, value: Any) -> Path | None:
    relative = PurePosixPath(str(value or ""))
    if not relative.parts or relative.is_absolute() or ".." in relative.parts:
        return None
    candidate = root / Path(*relative.parts)
    if candidate.is_symlink():
        return None
    target = candidate.resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    if not target.is_file():
        return None
    return target


def validate_asset(
    root: Path,
    hashes: dict[str, str],
    item: dict[str, Any],
    asset_type: str,
    expected_name: str | None = None,
) -> tuple[str | None, list[str]]:
    issues: list[str] = []
    filename = str(item.get("file") or "")
    target = safe_file(root, filename)
    if target is None:
        return None, [f"资产路径无效或文件不存在:{filename}"]
    relative = PurePosixPath(filename)
    if len(relative.parts) != 2 or not re.fullmatch(r"第\d{2,}集", relative.parent.name):
        issues.append(f"图片必须直接平铺在本集目录:{filename}")
    parts = relative.stem.split("_")
    time_match = re.fullmatch(r"第(\d+)集_(\d{2,})分([0-5]\d\.\d)秒", "_".join(parts[-2:]))
    if asset_type == "person":
        if len(parts) != 6 or parts[0] != "人物" or parts[1] != expected_name or not all(parts) or not time_match:
            issues.append(f"人物图片名必须绑定已核实名字或候选编号、动作、神态和时码:{filename}")
    elif len(parts) != 5 or parts[0] != "场景" or not all(parts) or not time_match:
        issues.append(f"场景图片名不符合场景/地点/状态/集数/时间格式:{filename}")
    if target.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
        issues.append(f"图片格式不支持:{filename}")
    try:
        with Image.open(target) as image:
            image.verify()
        with Image.open(target) as image:
            dimensions = [int(image.width), int(image.height)]
    except Exception:
        return filename, issues + [f"图片无法解码:{filename}"]
    if dimensions[0] < 320 or dimensions[1] < 240:
        issues.append(f"图片像素不足:{filename}:{dimensions[0]}x{dimensions[1]}")
    if item.get("image_dimensions") != dimensions:
        issues.append(f"登记尺寸与实际图片不一致:{filename}")

    ep = episode_key(item.get("episode_key", ""))
    if ep not in hashes or str(item.get("source_sha256", "")) != hashes.get(ep):
        issues.append(f"资产未绑定当前源文件指纹:{filename}")
    try:
        pts = int(item["actual_pts_ticks"])
        time_base = Fraction(str(item["time_base"]))
        actual = float(pts * time_base) - float(item.get("start_time", 0))
        if time_match and (episode_key(time_match[1]) != ep or abs(int(time_match[2]) * 60 + float(time_match[3]) - actual) > 0.051):
            issues.append(f"图片集数或时码与原片不符:{filename}")
        if time_base <= 0 or not math.isfinite(actual):
            raise ValueError
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        issues.append(f"PTS/time_base 缺失或无效:{filename}")
        actual = None
    try:
        requested = float(item["requested_seconds"])
        if not math.isfinite(requested) or actual is None or abs(actual - requested) > 0.25:
            issues.append(f"实际帧与请求时间偏差超过0.25秒:{filename}")
    except (KeyError, TypeError, ValueError):
        issues.append(f"缺少请求时间:{filename}")

    if item.get("manual_review") != "pass" or item.get("clarity") != "pass":
        issues.append(f"人工清晰度/用途复核未通过:{filename}")
    languages = set(item.get("ocr_languages") or [])
    if not languages.intersection(OCR_LANGUAGES):
        issues.append(f"缺少中文 OCR 证据:{filename}")
    if item.get("ocr_text") != []:
        issues.append(f"OCR 检出可读文字或结果缺失:{filename}")
    if asset_type == "person" and item.get("single_person") is not True:
        issues.append(f"人物图未确认只有目标人物:{filename}")
    if asset_type == "scene" and (not isinstance(item.get("scene_empty"), bool) or item.get("environment_clear") is not True):
        issues.append(f"场景必须核实有无人及环境是否清晰可用:{filename}")
    return filename, issues


def validate_lead_roles(
    root: Path,
    hashes: dict[str, str],
    registry: dict[str, Any],
    characters: dict[str, dict[str, Any]],
) -> list[str]:
    issues: list[str] = []
    leads = registry.get("lead_roles", {})
    if not isinstance(leads, dict):
        return ["lead_roles 必须按实际主角登记"]
    expected = {name for name, char in characters.items() if char.get("narrative_role") in LEAD_ROLES}
    seen = set()
    for item in leads.values():
        if not isinstance(item, dict):
            issues.append("主角记录格式无效")
            continue
        role_name = str(item.get("role", ""))
        allowed_gender = {"女"} if role_name.endswith("女主") else {"男"} if role_name.endswith("男主") else VALID_GENDERS
        status = str(item.get("status") or "")
        evidence = item.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            issues.append(f"{role_name}缺少姓名/身份来源证据")
            evidence = []
        for proof in evidence:
            if not isinstance(proof, dict):
                issues.append(f"{role_name}证据格式无效")
                continue
            ep = episode_key(proof.get("episode_key", ""))
            try:
                seconds = float(proof["time_seconds"])
                valid_time = math.isfinite(seconds) and seconds >= 0
            except (KeyError, TypeError, ValueError):
                valid_time = False
            if ep not in hashes or proof.get("source_sha256") != hashes.get(ep) or not valid_time:
                issues.append(f"{role_name}证据没有绑定有效集数、源指纹和时间码")
            if not proof.get("source_text") or not proof.get("evidence_type"):
                issues.append(f"{role_name}证据缺少片中文字/画面依据")

        if status == "not_applicable":
            continue
        if status not in {"confirmed", "pending"}:
            issues.append(f"{role_name}身份状态无效")
            continue
        name = str(item.get("name") or "").strip()
        gender = str(item.get("gender") or "").strip()
        if not name or gender not in allowed_gender or role_name not in LEAD_ROLES or characters.get(name, {}).get("narrative_role") != role_name:
            issues.append(f"{role_name}姓名、性别或角色分类字段不规范")
            continue
        character = characters.get(name)
        if character is None:
            issues.append(f"{role_name}没有对应的人物档案:{name}")
            continue
        if status == "pending" and (
            character.get("name_status") != "pending"
            or character.get("identity_status") not in {"pending", "待核"}
            or not re.search(r"姓名待核-P\d{3,}$", name)
        ):
            issues.append(f"{role_name}姓名待核标记与人物档案不一致:{name}")
            continue
        if not str(item.get("narrative_evidence") or "").strip():
            issues.append(f"{role_name}{name}缺少剧情主线依据，不能仅凭亲属关系定主角")
        seen.add(name)
        files = item.get("asset_files")
        registered = set(map(str, character.get("assets") or []))
        if not isinstance(files, list) or not files or not set(map(str, files)).issubset(registered):
            issues.append(f"{role_name}{name}缺少已绑定的单人图片")
            continue
        for filename in files:
            if safe_file(root, filename) is None:
                issues.append(f"{role_name}{name}图片不存在或路径无效:{filename}")
    if seen != expected:
        issues.append("主角与人物档案不一致:" + ",".join(sorted(seen ^ expected)))
    return issues


def validate_timing(run: dict[str, Any]) -> tuple[list[str], list[str]]:
    issues: list[str] = []
    warnings: list[str] = []
    try:
        started = datetime.fromisoformat(str(run["started_at"]))
        deadline = datetime.fromisoformat(str(run["deadline_at"]))
        finished = datetime.fromisoformat(str(run["finished_at"]))
        limit = float(run["hard_limit_seconds"])
        elapsed = float(run["actual_elapsed_seconds"])
        if not (limit > 0 and limit <= 3600):
            issues.append("hard_limit_seconds 必须在1—3600秒内")
        if abs((deadline - started).total_seconds() - limit) > 2:
            issues.append("deadline_at 与开始时间/硬时限不一致")
        if abs((finished - started).total_seconds() - elapsed) > 2:
            issues.append("actual_elapsed_seconds 与实际时间戳不一致")
        if finished > deadline:
            warnings.append("任务超过硬截止时间；只能按部分交付处理")
    except (KeyError, TypeError, ValueError):
        issues.append("缺少有效的开始、截止、结束时间或总耗时")

    events = run.get("stage_events")
    if not isinstance(events, list):
        return issues + ["缺少实际阶段计时记录 stage_events"], warnings
    seen: set[str] = set()
    for event in events:
        if not isinstance(event, dict) or not event.get("stage"):
            issues.append("阶段计时记录格式无效")
            continue
        stage = str(event["stage"])
        seen.add(stage)
        try:
            stage_start = datetime.fromisoformat(str(event["started_at"]))
            stage_end = datetime.fromisoformat(str(event["finished_at"]))
            wall = float(event["wall_seconds"])
            if wall < 0 or abs((stage_end - stage_start).total_seconds() - wall) > 2:
                issues.append(f"阶段耗时与真实起止时间不一致:{stage}")
        except (KeyError, TypeError, ValueError):
            issues.append(f"阶段缺少真实起止时间/耗时:{stage}")
    missing = sorted(REQUIRED_STAGES - seen)
    if missing:
        issues.append("缺少必需阶段计时:" + ",".join(missing))
    return issues, warnings


def validate_source_extraction(source: Path, output: Path, allow_partial: bool = False) -> tuple[dict[str, Any], int]:
    source = source.resolve()
    root_issues: list[str] = []
    cache_manifest = read_json(source / ".short-drama-cache" / "manifest.json")
    run = read_json(state_file(output, "run_manifest.json"))
    registry = read_json(state_file(output, "人物角色注册表.json"))
    hashes = input_hashes(cache_manifest)
    if cache_manifest.get("status") != "ready" or not hashes:
        root_issues.append("当前源目录缺少 ready 的输入清单")
    if not run:
        root_issues.append("缺少或无法读取 run_manifest.json")
    if not registry:
        root_issues.append("缺少或无法读取人物角色注册表.json")
    expected_fingerprint = source_fingerprint(hashes) if hashes else ""
    if cache_manifest.get("source_manifest_sha256") != expected_fingerprint:
        root_issues.append("输入清单缺少或未通过源指纹校验")
    if run.get("source_manifest_sha256") != expected_fingerprint:
        root_issues.append("运行记录未绑定当前源清单指纹")
    timing_issues, timing_warnings = validate_timing(run)
    root_issues.extend(timing_issues)

    inventory = registry.get("episode_inventory")
    if not isinstance(inventory, dict):
        root_issues.append("人物角色注册表缺少 episode_inventory，无法证明逐集人物/场景覆盖")
        inventory = {}
    characters_value = registry.get("characters")
    if isinstance(characters_value, dict):
        characters = [dict(value, name=value.get("name") or key) for key, value in characters_value.items() if isinstance(value, dict)]
    elif isinstance(characters_value, list):
        characters = [item for item in characters_value if isinstance(item, dict)]
    else:
        characters = []
        root_issues.append("characters 必须是角色对象列表或映射")

    character_records: dict[str, dict[str, Any]] = {}
    character_asset_issues: dict[str, list[str]] = {}
    character_asset_hashes: dict[str, set[str]] = {}
    appearance_issues_by_episode: dict[str, list[str]] = {}
    for character in characters:
        label = str(character.get("name") or character.get("temporary_label") or "").strip()
        if not label or label in character_records:
            root_issues.append(f"角色名缺失或重复:{label or '(空)'}")
            continue
        character_records[label] = character
        files = character.get("assets") or []
        evidence = character.get("asset_evidence") or []
        issues: list[str] = []
        name_status = character.get("name_status")
        gender = character.get("gender")
        narrative_role = character.get("narrative_role")
        if gender not in VALID_GENDERS:
            issues.append(f"人物性别状态缺失或无效:{label}")
        if narrative_role not in VALID_ROLES:
            issues.append(f"人物叙事分类缺失或无效:{label}")
        if name_status == "confirmed":
            if not character.get("name") or character.get("name") != label:
                issues.append(f"已确认人物必须用姓名作为正式标识:{label}")
        elif name_status == "pending":
            candidate_id = str(character.get("candidate_id") or "")
            if not re.fullmatch(r"P\d{3,}", candidate_id) or "姓名待核" not in label or candidate_id not in label:
                issues.append(f"待核人物必须使用唯一候选编号并标记待确认:{label}")
        else:
            issues.append(f"人物必须明确标记姓名 confirmed 或 pending:{label}")
        appearances = character.get("appearances")
        if not isinstance(appearances, list):
            issues.append(f"人物缺少逐集出镜记录:{label}")
            appearances = []
        for appearance in appearances:
            if not isinstance(appearance, dict):
                issues.append(f"人物出镜记录格式无效:{label}")
                continue
            ep = episode_key(appearance.get("episode_key", appearance.get("episode", "")))
            record = inventory.get(ep) or inventory.get(ep.lstrip("e"))
            visible = record.get("visible_characters") if isinstance(record, dict) else None
            if ep not in hashes or not isinstance(visible, list) or label not in {str(value) for value in visible}:
                issue = f"人物注册表与逐集出镜清单不一致:{ep}:{label}"
                issues.append(issue)
                appearance_issues_by_episode.setdefault(ep, []).append(issue)
        if not isinstance(files, list) or not files or len(files) > 5 or len(set(map(str, files))) != len(files):
            issues.append(f"人物图片数量须为1—5且不能重复:{label}")
            files = files if isinstance(files, list) else []
        evidence_by_file = {
            str(item.get("file")): item for item in evidence if isinstance(item, dict) and item.get("file")
        }
        if set(map(str, files)) != set(evidence_by_file):
            issues.append(f"人物图与来源证据未一一对应:{label}")
        for filename in files:
            item = evidence_by_file.get(str(filename))
            if item is None:
                continue
            expected_name = f"{narrative_role}-{label}"
            _, item_issues = validate_asset(output, hashes, item, "person", expected_name)
            issues.extend(item_issues)
            target = safe_file(output, filename)
            if target is not None:
                character_asset_hashes.setdefault(label, set()).add(hashlib.sha256(target.read_bytes()).hexdigest())
        character_asset_issues[label] = issues

    root_issues.extend(validate_lead_roles(output, hashes, registry, character_records))

    scene_assets = registry.get("scene_assets")
    if not isinstance(scene_assets, list):
        scene_assets = []
        root_issues.append("scene_assets 必须是场景证据列表")
    scenes_by_id: dict[str, dict[str, Any]] = {}
    scene_issues: dict[str, list[str]] = {}
    for item in scene_assets:
        if not isinstance(item, dict) or not item.get("scene_id"):
            root_issues.append("场景证据缺少 scene_id")
            continue
        scene_id = str(item["scene_id"])
        _, item_issues = validate_asset(output, hashes, item, "scene")
        if scene_id in scenes_by_id:
            root_issues.append(f"场景编号重复:{scene_id}")
        scenes_by_id[scene_id] = item
        scene_issues.setdefault(scene_id, []).extend(item_issues)

    episode_status_raw = run.get("episode_status")
    if not isinstance(episode_status_raw, dict):
        root_issues.append("run_manifest 缺少逐集 episode_status")
        episode_status_raw = {}
    episode_status = {episode_key(key): str(value) for key, value in episode_status_raw.items()}
    if set(episode_status) != set(hashes):
        root_issues.append("逐集状态必须覆盖输入清单中的每一集，不能漏记或多记")
    if run.get("delivery_status") == "complete" and any(value != "complete" for value in episode_status.values()):
        root_issues.append("delivery_status=complete 与逐集 partial/blocked/unscanned 状态冲突")
    delivered = {episode_key(value) for value in run.get("delivered_episodes", [])}
    expected_packages = {
        f"第{int(ep[1:]):02d}集"
        for ep in delivered
        if ep.lstrip("eE").isdigit()
    }
    root_issues.extend(validate_visible_delivery_root(output, expected_packages))
    derived: dict[str, dict[str, Any]] = {}
    for ep, claimed in episode_status.items():
        if claimed not in {"complete", "partial", "blocked", "unscanned"}:
            root_issues.append(f"集状态无效:{ep}:{claimed}")
            continue
        record = inventory.get(ep) or inventory.get(ep.lstrip("e"))
        issues: list[str] = []
        partial_reasons: list[str] = []
        if claimed in {"complete", "partial", "blocked"} and not isinstance(record, dict):
            issues.append(f"缺少逐集原片盘点:{ep}")
        if isinstance(record, dict):
            if record.get("source_sha256") != hashes.get(ep):
                issues.append(f"逐集盘点未绑定当前源指纹:{ep}")
            if record.get("status") not in {"complete", "partial", "blocked"}:
                issues.append(f"逐集盘点状态无效:{ep}")
            script_file = safe_file(output, record.get("script_file"))
            if script_file is None or script_file.stat().st_size == 0:
                issues.append(f"Word脚本文件缺失或为空:{ep}")
            try:
                episode_number = int(ep.lstrip("eE"))
            except ValueError:
                episode_number = 0
            package_name = f"第{episode_number:02d}集"
            package = output / package_name
            expected_script = f"{package_name}/{package_name}_剧情脚本.docx"
            if str(record.get("script_file") or "") != expected_script:
                issues.append(f"单集脚本路径或命名不符合合同:{ep}:{record.get('script_file')}")
            expected_entries = {Path(expected_script).name}
            script_text = ""
            if script_file is not None:
                try:
                    script_text = read_docx_text(script_file)
                    sections = re.split(r"(?m)^(出场人物|场景描述|本集完整剧情)$", script_text)
                    if sections[1::2] != ["出场人物", "场景描述", "本集完整剧情"] or not all(part.strip() for part in sections[2::2]):
                        issues.append(f"Word缺少出场人物、场景描述或本集完整剧情:{ep}")
                    elif len(sections[-1].strip().splitlines()) != 1:
                        issues.append(f"本集完整剧情必须为一段话:{ep}")
                except (OSError, KeyError, ValueError, zipfile.BadZipFile, ET.ParseError):
                    issues.append(f"Word脚本损坏或无法读取:{ep}")
            text_status = str(record.get("text_status") or "")
            if text_status not in TEXT_STATES:
                issues.append(f"原片文字证据状态无效:{ep}")
            elif text_status not in FULL_TEXT_STATES:
                partial_reasons.append(f"原片文字仅有{text_status}证据")
            visible_characters = record.get("visible_characters") or []
            if not isinstance(visible_characters, list) or not visible_characters:
                issues.append(f"本集人物清单缺失:{ep}")
                visible_characters = []
            for label in visible_characters:
                key = str(label)
                if key not in script_text:
                    issues.append(f"脚本缺少出场人物:{key}")
                character = character_records.get(key)
                if character is None:
                    issues.append(f"出镜人物未登记或缺图:{ep}:{key}")
                    continue
                episode_assets = character.get("episode_assets", {})
                episode_assets = episode_assets.get(ep, episode_assets.get(ep.lstrip("e"), [])) if isinstance(episode_assets, dict) else []
                if not isinstance(episode_assets, list) or not episode_assets:
                    issues.append(f"本集人物图片缺失:{ep}:{key}")
                else:
                    known_hashes = character_asset_hashes.get(key, set())
                    for relative in episode_assets:
                        target = safe_file(output, relative)
                        expected_entries.add(PurePosixPath(relative).name)
                        if PurePosixPath(relative).parent != PurePosixPath(package_name) or PurePosixPath(relative).name not in {PurePosixPath(f).name for f in character["assets"]}:
                            issues.append(f"本集人物图片未放入对应单集目录:{ep}:{relative}")
                        elif target is None or hashlib.sha256(target.read_bytes()).hexdigest() not in known_hashes:
                            issues.append(f"本集复用人物图片不存在或内容不匹配已验收源图:{ep}:{relative}")
                issues.extend(f"{ep}:{key}:{issue}" for issue in character_asset_issues.get(key, []))
                if str(character.get("identity_status") or "") not in CONFIRMED_IDENTITY:
                    partial_reasons.append(f"人物身份待核:{key}")
            visible_scenes = record.get("visible_scenes") or []
            if not isinstance(visible_scenes, list) or not visible_scenes:
                issues.append(f"本集缺少有效场景清单或场景为空:{ep}")
                visible_scenes = []
            for scene_id_value in visible_scenes:
                scene_id = str(scene_id_value)
                if scene_id not in scenes_by_id:
                    issues.append(f"场景缺少正式图片:{ep}:{scene_id}")
                    continue
                scene = scenes_by_id[scene_id]
                scene_file = str(scene.get("file") or "")
                basename = PurePosixPath(scene_file).name
                expected_entries.add(basename)
                original = safe_file(output, scene_file)
                local = safe_file(output, f"{package_name}/{basename}")
                if not local or not original or (local != original and local.read_bytes() != original.read_bytes()):
                    issues.append(f"本集场景图缺失或与已验收原图不符:{scene_id}")
                if basename.split("_")[1:2] and basename.split("_")[1] not in script_text:
                    issues.append(f"脚本缺少场景描述:{scene_id}")
                if scene.get("scene_empty") is False and not all(word in script_text for word in ("仅参考环境", "忽略图中人物")):
                    issues.append(f"有人场景未限定仅参考环境:{scene_id}")
                issues.extend(f"{ep}:{scene_id}:{issue}" for issue in scene_issues.get(scene_id, []))
            issues.extend(flat_package_issues(package, expected_entries))
            if record.get("status") == "blocked":
                issues.append(f"逐集盘点标记阻塞:{ep}")
            if record.get("status") == "partial":
                partial_reasons.append("逐集盘点标记部分完成")
            issues.extend(appearance_issues_by_episode.get(ep, []))
        else:
            text_status = ""
        actual = "blocked" if issues or claimed in {"blocked", "unscanned"} else (
            "partial" if partial_reasons or claimed == "partial" else "complete"
        )
        if claimed == "complete" and actual != "complete":
            issues.append(f"逐集状态虚报为 complete，实际为 {actual}:{ep}")
            actual = "blocked"
        if actual in {"complete", "partial"} and ep not in delivered:
            issues.append(f"有效逐集结果未列入 delivered_episodes:{ep}")
            actual = "blocked"
        if actual in {"blocked", "unscanned"} and ep in delivered:
            issues.append(f"阻塞/未扫描集被列为已交付:{ep}")
            actual = "blocked"
        derived[ep] = {"status": actual, "issues": issues, "partial_reasons": partial_reasons}

    if delivered - set(hashes):
        root_issues.append("delivered_episodes 含输入清单之外的集")
    valid_delivered = [
        ep for ep, result in derived.items()
        if ep in delivered and result["status"] in {"complete", "partial"} and not result["issues"]
    ]
    all_complete = len(hashes) > 0 and len(valid_delivered) == len(hashes) and all(
        derived.get(ep, {}).get("status") == "complete" for ep in hashes
    )
    if all_complete and not root_issues and not timing_warnings and run.get("delivery_status") == "complete":
        status, exit_code = "passed", 0
    elif allow_partial and valid_delivered and not root_issues:
        status, exit_code = "partial_passed", 0
    else:
        status, exit_code = "blocked", 2
    result = {
        "status": status,
        "source_episode_count": len(hashes),
        "delivered_episodes": valid_delivered,
        "blocked_episodes": [ep for ep, item in derived.items() if item["status"] == "blocked"],
        "unscanned_episodes": [ep for ep, item in episode_status.items() if item == "unscanned"],
        "person_image_count": sum(len(item.get("assets") or []) for item in characters),
        "scene_image_count": len(scene_assets),
        "root_issues": root_issues,
        "warnings": timing_warnings,
        "episode_results": derived,
    }
    return result, exit_code


def main() -> int:
    parser = argparse.ArgumentParser(description="验收原片提取的人物图、场景图、分集脚本和源证据")
    parser.add_argument("source", type=Path, help="原始视频文件夹")
    parser.add_argument("--output", type=Path, default=None, help="源目录内的提取结果目录，默认 原片提取/")
    parser.add_argument("--partial", action="store_true", help="允许通过已完整产出的部分集，不把全剧标为完成")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    source = args.source.expanduser().resolve()
    if source.is_file():
        source = source.parent
    try:
        output = resolve_output_path(source, args.output or source / "原片提取")
    except OutputPathError as exc:
        parser.error(str(exc))
    result, exit_code = validate_source_extraction(source, output, args.partial)
    print(json.dumps(result, ensure_ascii=False, indent=2 if args.json else None))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
