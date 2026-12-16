#!/usr/bin/env python3
"""Publish one reviewed episode. The coordinator alone updates shared state."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from datetime import datetime, timedelta
from fractions import Fraction
from pathlib import Path

from build_input_manifest import atomic_write_json
from docx_text import read_docx_text, write_episode_docx
from extract_selected_frames import filename_timecode
from path_guard import resolve_output_path
from validate_delivery import check_image
from validate_source_extraction import (FULL_TEXT_STATES, LEAD_ROLES, TEXT_STATES, VALID_GENDERS,
    VALID_ROLES, episode_key, input_hashes, read_json, safe_file, source_fingerprint, validate_asset)
from workflow_state import flat_package_issues, state_dir


def field(row, key):
    text = row[key].strip()
    if not text or re.search(r'[\x00-\x1f_<>:"/\\|?*]', text):
        raise ValueError(f'无效的文件名字段 {key}')
    return text


def now():
    return datetime.now().astimezone()


def prepare(source: Path, plan: dict) -> Path:
    """Produce review candidates from selected times. Never self-approve a picture."""
    from PIL import Image
    from audit_image_text import normalize_results, run_tesseract, run_vision
    from extract_selected_frames import extract_selected_frames
    import sys
    source = source.expanduser().resolve()
    root = source.parent if source.is_file() else source
    cache = root/'.short-drama-cache'
    if cache.is_symlink():
        raise ValueError('缓存目录不能是符号链接')
    manifest = read_json(cache/'manifest.json')
    ep = episode_key(plan['episode'])
    videos = [v for v in manifest.get('episodes', []) if v.get('episode_key') == ep]
    if len(videos) != 1 or (source.is_file() and Path(videos[0]['path']) != source):
        raise ValueError('未找到对应的唯一原片，请先建索引')
    video = videos[0]
    rows = [row for row in plan['people']+plan['scenes'] if not row.get('reuse')]
    work = Path(tempfile.mkdtemp(prefix=f'{ep}-',dir=cache))
    targets = {float(row['seconds']):work/f'frame-{i}.png' for i,row in enumerate(rows)}
    receipts = extract_selected_frames(Path(video['path']), list(targets.items()), root,
        expected_source_sha256=video['sha256'], expected_source_size=video['size'], expected_source_mtime_ns=video['mtime_ns'])
    frames = {r['requested_clip_seconds']:r for r in receipts}
    images = []
    for i,row in enumerate(rows):
        r = frames[float(row['seconds'])]
        original = Path(r['image_file'])
        out = original
        dimensions = r['image_dimensions']
        if 'crop' in row:
            x,y,right,bottom = row['crop']
            if not (0<=x<right<=dimensions[0] and 0<=y<bottom<=dimensions[1]):
                raise ValueError('裁切范围超出原片尺寸')
            out = work/f'crop-{i}.png'
            with Image.open(original) as image:
                image.crop((x,y,right,bottom)).save(out,compress_level=2)
            dimensions = [right-x,bottom-y]
        row.update(path=str(out), requested_seconds=r['requested_clip_seconds'], actual_pts_ticks=r['actual_source_pts_ticks'],
                   time_base=r['source_time_base'], start_time=r['actual_source_seconds']-r['actual_clip_seconds'],
                   source_sha256=r['source_sha256'], source_dimensions=r['image_dimensions'], image_dimensions=dimensions,
                   image_sha256=hashlib.sha256(out.read_bytes()).hexdigest(),clarity='pending')
        images.append(out)
    try:
        raw = run_vision(images, 60) if sys.platform=='darwin' else run_tesseract(images,60)
    except RuntimeError:
        if sys.platform!='darwin':
            raise
        raw = run_tesseract(images,60)
    for row,ocr in zip(rows,normalize_results(images,raw)):
        row.update(ocr)
    review = work/'review.json'
    atomic_write_json(review,plan)
    return review


def publish(source: Path, review: dict, requested=None) -> Path:
    start = now()
    source = source.expanduser().resolve()
    selected = source if source.is_file() else None
    if selected:
        source = selected.parent
    output = resolve_output_path(source, requested or source/'原片提取')
    state = state_dir(output)
    cache = source/'.short-drama-cache'
    if not state.resolve().is_relative_to(source) or cache.is_symlink() or output.is_relative_to(cache):
        raise ValueError('缓存与交付目录必须分离且在源目录内')
    manifest = read_json(cache/'manifest.json')
    hashes = input_hashes(manifest)
    ep = episode_key(review['episode'])
    fingerprint = source_fingerprint(hashes)
    if ep not in hashes or manifest.get('source_manifest_sha256') != fingerprint:
        raise ValueError('源片索引缺失或已变更')
    video = next(row for row in manifest['episodes'] if row['episode_key'] == ep)
    path = Path(video['path']).resolve()
    if selected and selected != path:
        raise ValueError('单文件选择与本集不符')
    stat = path.stat()
    if not path.is_relative_to(source) or (stat.st_size, stat.st_mtime_ns) != (video['size'], video['mtime_ns']):
        raise ValueError('原片已变更，请更新索引')
    label = f'第{int(ep[1:]):02d}集'
    target = output/label
    if target.exists() or target.is_symlink():
        raise FileExistsError(f'已有同集交付，保留原文件 {target}')
    run = read_json(state/'run_manifest.json')
    registry = read_json(state/'人物角色注册表.json')
    if bool(run) != bool(registry) or (run and run.get('source_manifest_sha256') != fingerprint):
        raise ValueError('原有状态与本批源片不匹配，保留原交付')
    if not run:
        started = datetime.fromisoformat(review['started_at']) if 'started_at' in review else start
        limit = int(review.get('hard_limit_seconds', 3600))
        if not 1 <= limit <= 3600 or started > start:
            raise ValueError('起始时间或时限无效')
        run = dict(source_manifest_sha256=fingerprint, started_at=started.isoformat(),
                   deadline_at=(started+timedelta(seconds=limit)).isoformat(), hard_limit_seconds=limit,
                   script_mode='source_extraction', episode_status={k:'unscanned' for k in hashes},
                   delivered_episodes=[], stage_events=[])
        registry = dict(characters={}, lead_roles={}, scene_assets=[], episode_inventory={})
    deadline = datetime.fromisoformat(run['deadline_at'])
    if start >= deadline:
        raise ValueError('本次提取已到截止时间')
    def record(stage, begin):
        end = now()
        run['stage_events'].append(dict(stage=stage, episode=ep, scope='package_review', started_at=begin.isoformat(),
                                        finished_at=end.isoformat(), wall_seconds=(end-begin).total_seconds()))
        return end
    t = record('input_manifest', start)
    plot = review['plot'].strip()
    if not review['people'] or not review['scenes'] or not plot or len(plot.splitlines()) != 1:
        raise ValueError('需提供出镜人物、实际场景与一段本集剧情')
    if review['text_status'] not in TEXT_STATES or not review['text_evidence'].strip():
        raise ValueError('缺少剧情核对来源')
    complete = review['text_status'] in FULL_TEXT_STATES
    chars = registry['characters']
    cast, locations, scene_ids = {}, [], []
    expected, digests = set(), set()
    state.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=state) as temp:
        stage = Path(temp)
        package = stage/label
        package.mkdir()
        def add(row, kind, identity=''):
            filename = row.get('reuse')
            if filename:
                rel = next((s for c in chars.values() for s in c['assets'] if Path(s).name == filename), None)
                original = safe_file(output, rel)
                if not original or kind != 'person':
                    raise ValueError('复用图未在本剧登记')
            else:
                raw = Path(row['path'])
                raw = raw if raw.is_absolute() else source/raw
                original = raw.resolve()
                if raw.is_symlink() or not original.is_relative_to(source) or original.suffix.lower() != '.png' or not original.is_file():
                    raise ValueError('仅接收本剧源目录下的原片 PNG')
                actual = float(int(row['actual_pts_ticks'])*Fraction(row['time_base'])) - float(row.get('start_time',0))
                if not 0 <= actual < video['duration'] or row.get('ocr_status') != 'complete' or not row.get('ocr_engine'):
                    raise ValueError('无效时间或缺少 OCR 结果')
                prefix = (f"人物_{identity}_{field(row,'action')}_{field(row,'expression')}" if kind == 'person'
                          else f"场景_{field(row,'place')}_{field(row,'state')}")
                filename = f'{prefix}_{label}_{filename_timecode(actual)}.png'
            if filename in expected:
                raise ValueError('同集图片名重复')
            dest = package/filename
            shutil.copyfile(original,dest)
            digest = hashlib.sha256(dest.read_bytes()).hexdigest()
            if row.get('reuse'):
                match = next(a for c in chars.values() for a in c['asset_evidence'] if a['file'] == rel)
                if match.get('image_sha256') != digest:
                    raise ValueError('原有代表图已变更')
            elif row.get('image_sha256') != digest:
                raise ValueError('成图与审核图内容不一致')
            if digest in digests:
                raise ValueError('同图重复或人物与场景混用')
            digests.add(digest)
            expected.add(filename)
            relative = f'{label}/{filename}'
            if row.get('reuse'):
                return relative, None
            asset = dict(row, file=relative, episode_key=ep, image_sha256=digest)
            asset.pop('path')
            _, issues = validate_asset(stage, hashes, asset, kind, identity)
            issues.extend(check_image(dest, {}))
            if issues:
                raise ValueError('、'.join(issues))
            return relative, asset
        t = record('role_scene_coverage', t)
        for person in review['people']:
            if person.get('reuse'):
                relative, _ = add(person, 'person')
                char = next(c for c in chars.values() if any(Path(x).name == person['reuse'] for x in c['assets']))
                name, role = char['name'], char['narrative_role']
                sec = float(person['appearance_seconds'])
            else:
                name, role, gender = field(person,'name'), field(person,'role'), person['gender']
                pending = re.search(r'姓名待核-?(P\d{3,})$', name)
                if (role not in VALID_ROLES or gender not in VALID_GENDERS or not person['evidence'].strip()
                        or ('姓名待核' in name and not pending)
                        or (role.endswith(('女主','男主')) and role[-2] != gender)):
                    raise ValueError('人物姓名、角色或证据不符合要求')
                status = 'pending' if pending else 'confirmed'
                char = chars.setdefault(name, dict(name=name, gender=gender, narrative_role=role,
                    identity_status=status, name_status=status, candidate_id=pending[1] if pending else None,
                    appearances=[], assets=[], episode_assets={}, asset_evidence=[]))
                if (char['narrative_role'],char['gender']) != (role,gender) or len(char['assets']) >= 5:
                    raise ValueError('身份冲突或全剧已达五张，请核对后复用')
                relative, asset = add(person, 'person', f'{role}-{name}')
                char['assets'].append(relative)
                char['asset_evidence'].append(asset)
                sec = float(person['evidence_seconds'])
                if role in LEAD_ROLES:
                    if not person['narrative_evidence'].strip():
                        raise ValueError('缺少主线依据')
                    registry['lead_roles'][name] = dict(name=name,gender=gender,role=role,status=status,
                        narrative_evidence=person['narrative_evidence'], asset_files=char['assets'],
                        evidence=[dict(episode_key=ep, source_sha256=hashes[ep], time_seconds=sec,
                                       source_text=person['evidence'], evidence_type='source_review')])
            if not 0 <= sec < video['duration']:
                raise ValueError('人物依据时间超出原片')
            if name not in cast:
                char['appearances'].append(dict(episode_key=ep,time_seconds=sec))
            char['episode_assets'].setdefault(ep,[]).append(relative)
            cast[name] = f'{name}（{role}）'
            complete &= char['name_status'] == 'confirmed'
        for i, scene in enumerate(review['scenes']):
            _, asset = add(scene, 'scene')
            scene_ids.append(f'{ep}-{i+1}')
            registry['scene_assets'].append(dict(asset,scene_id=scene_ids[-1]))
            description = scene['description'].strip()
            if not description or len(description.splitlines()) != 1:
                raise ValueError('缺少具体场景描述')
            note = '' if scene['scene_empty'] else '（仅参考环境，忽略图中人物，人物以独立人物图为准。）'
            locations.append(f"{scene['place']}（{scene['state']}）　{description}{note}")
        t = record('asset_extract_ocr', t)
        doc = package/f'{label}_剧情脚本.docx'
        write_episode_docx(doc, list(cast.values()), locations, plot)
        t = record('script', t)
        expected.add(doc.name)
        if flat_package_issues(package, expected) or read_docx_text(doc).splitlines() != ['出场人物', *cast.values(), '场景描述', *locations, '本集完整剧情', plot]:
            raise ValueError('单集内容回读失败')
        status = 'complete' if complete else 'partial'
        registry['episode_inventory'][ep] = dict(source_sha256=hashes[ep], status=status,
            visible_characters=list(cast), visible_scenes=scene_ids, script_file=f'{label}/{doc.name}',
            text_status=review['text_status'], text_evidence=review['text_evidence'])
        run['episode_status'][ep] = status
        run['delivered_episodes'].append(ep)
        all_done = manifest['status']=='ready' and set(run['episode_status'].values()) == {'complete'}
        end = record('validation',t)
        if end >= deadline:
            raise ValueError('单集验收超过截止时间')
        run.update(finished_at=end.isoformat(), delivery_status='complete' if all_done else 'partial',
                   actual_elapsed_seconds=(end-datetime.fromisoformat(run['started_at'])).total_seconds())
        output.mkdir(parents=True,exist_ok=True)
        package.rename(target)
        atomic_write_json(state/'人物角色注册表.json',registry)
        atomic_write_json(state/'run_manifest.json',run)
    return target


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='将本剧实测帧和已核对剧情发布为一个平铺单集')
    parser.add_argument('source', type=Path)
    parser.add_argument('review', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--prepare', action='store_true', help='从选定时间提取、按原像素裁切和 OCR，返回待核对记录')
    args = parser.parse_args()
    try:
        data = read_json(args.review)
        print(prepare(args.source, data) if args.prepare else publish(args.source, data, args.output))
    except (KeyError, TypeError, AttributeError, ValueError, OSError, ZeroDivisionError) as exc:
        parser.error(str(exc))
