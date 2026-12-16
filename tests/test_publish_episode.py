from __future__ import annotations
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from docx_text import read_docx_text
from publish_source_episode import publish
from build_input_manifest import source_manifest_fingerprint
from validate_source_extraction import validate_source_extraction


class PublishEpisodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / '含 空格的剧'
        self.cache = self.root / '.short-drama-cache'
        self.cache.mkdir(parents=True)
        self.output = self.root / '原片提取'
        episodes = []
        for i in [1, 2]:
            video = self.root / f'第{i}集.mp4'
            video.write_bytes(b'stub')
            episodes.append(dict(episode_key=f'e00{i}', path=str(video), sha256=str(i)*64,
                                 status='ready', duration=80, size=4, mtime_ns=video.stat().st_mtime_ns))
        self.manifest = dict(episodes=episodes, source_manifest_sha256=source_manifest_fingerprint(episodes), status='ready')
        (self.cache / 'manifest.json').write_text(json.dumps(self.manifest))
        self.review = dict(episode=1, text_status='plot_verified', text_evidence='0.5秒、65秒画面与字幕对照，核对终场段落',
                           plot='小南接过房契才发现房子已经过户，她当着全家人的面把钥匙放在餐桌上，决定搬出去。',
                           people=[dict(name='小南', role='主角', gender='未知', action='接房契', expression='惊讶',
                                        evidence='姓名字卡', evidence_seconds=0.5, narrative_evidence='她决定搬走并交还钥匙。', single_person=True)],
                           scenes=[dict(place='客厅', state='开灯', description='餐桌在窗下，左侧是玄关。', scene_empty=False, environment_clear=True)])
        for item, file, t in zip(self.review['people']+self.review['scenes'], ['人','景'], [1,65]):
            path = self.cache / (file+'.png')
            Image.effect_noise((640, 640), 74).save(path)
            item.update(path=str(path), image_sha256=hashlib.sha256(path.read_bytes()).hexdigest(), source_sha256='1'*64, actual_pts_ticks=t*30, time_base='1/30',
                        requested_seconds=t, image_dimensions=[640,640], manual_review='pass', clarity='pass',
                        ocr_engine='fixture', ocr_status='complete', ocr_languages=['zh-Hans'], ocr_text=[])

    def test_immediate_delivery_then_reuse_and_full_validation(self):
        publish(self.root, self.review)
        package = self.output / '第01集'
        self.assertEqual(len(list(package.iterdir())), 3)
        self.assertTrue(all(p.is_file() for p in package.iterdir()))
        self.assertIn('忽略图中人物', read_docx_text(package/'第01集_剧情脚本.docx'))
        self.assertEqual(validate_source_extraction(self.root,self.output,True)[0]['status'], 'partial_passed')
        self.review['episode'] = 2
        self.review['people'] = [dict(reuse=next(package.glob('人物*')).name, appearance_seconds=5)]
        self.review['scenes'][0]['source_sha256'] = '2'*64
        publish(self.root, self.review)
        result, code = validate_source_extraction(self.root,self.output)
        self.assertEqual(code, 0, result)
        self.assertEqual(result['person_image_count'], 1)
        with self.assertRaises(FileExistsError):
            publish(self.root,self.review)

    def test_failed_review_never_exposes_package(self):
        for field, value in [('environment_clear',False), ('ocr_text',['字幕']), ('manual_review','pending'), ('path','../other.png')]:
            with self.subTest(field=field), patch.dict(self.review['scenes'][0], {field:value}):
                with self.assertRaises(ValueError):
                    publish(self.root,self.review)
                self.assertFalse((self.output/'第01集').exists())

    def test_unknown_lead_name_is_labeled_and_delivered_as_partial(self):
        person = self.review['people'][0]
        person.update(name='姓名待核-P001', role='主角', gender='未知')
        self.review['text_status'] = 'caption_text_only'
        for row in self.review['people'] + self.review['scenes']:
            row['manual_review'] = row['clarity'] = 'pass'
            row['single_person' if row in self.review['people'] else 'environment_clear'] = True
        publish(self.root,self.review)
        result, code = validate_source_extraction(self.root,self.output,allow_partial=True)
        self.assertEqual(code,0,result)
        self.assertEqual(result['status'],'partial_passed')
        self.assertIn('姓名待核-P001',next((self.output/'第01集').glob('人物*.png')).name)
