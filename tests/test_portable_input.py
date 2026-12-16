from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import build_input_manifest as manifest


class PortableInputTests(unittest.TestCase):
    def test_episode_number_ignores_title_and_resolution(self):
        cases = {
            'Case2 第11集 1080p.mp4': 'e011', '剧名EP_009-720p.mov': 'e009',
            '剧集 e02.webm': 'e002', '03.m4v': 'e003', '剧名-4.mkv': 'e004',
            '第3次机会 - 第12集.mp4': 'e012', '第一场 第十三集.mp4': 'e013',
            '剧名 720 EP8.mp4': 'e008', '剧名 720p.mp4': None,
            'Season2.mov': None, 'Case2.mp4': None, '凌晨3点买房.mp4': None,
            '剧名-1920x1080.mp4': None, '第3次机会.mp4': None, '都市 5 720.mp4': 'e005', '剧名-720.mp4': None,
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(manifest.episode_key_for(Path(name)), expected)

    def test_explicit_single_file_never_indexes_neighbors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / '其他剧第4集.mov').touch()
            selected = root / '独立短片 720p.mp4'
            selected.touch()
            with patch.object(sys, 'argv', ['build_input_manifest.py', str(selected)]), \
                    patch.object(manifest, 'ffprobe', return_value=({'width': 640, 'height': 360, 'duration': 2}, None)), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(manifest.main(), 0)
            data = json.loads((root / '.short-drama-cache' / 'manifest.json').read_text(encoding='utf-8'))
            self.assertEqual(data['source'], str(root))
            self.assertEqual([(row['relative_path'], row['episode_key']) for row in data['episodes']],
                             [(selected.name, 'e001')])

    def test_recursive_scan_skips_staging_hidden_and_output_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('.short-drama-cache/stage', '.history', '原片提取', '二次创作发行', '正片'):
                folder = root / name
                folder.mkdir(parents=True)
                (folder / '第5集.mp4').touch()
            (root / '._第5集.mp4').touch()
            self.assertEqual(manifest.discover_videos(root, True)[0], [root / '正片' / '第5集.mp4'])

    def test_stalled_probe_is_a_local_error(self):
        with patch.object(subprocess, 'check_output', side_effect=subprocess.TimeoutExpired('ffprobe', 30)) as probe:
            _, error = manifest.ffprobe(Path('第1集.mp4'))
            self.assertIn('TimeoutExpired', error)
            self.assertLessEqual(probe.call_args.kwargs['timeout'], 30)

    def test_self_check_is_read_only_and_reports_missing_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = io.StringIO()
            with patch.object(sys, 'argv', ['build_input_manifest.py', '--check', tmp]), \
                    patch.dict('os.environ', {'PATH': ''}), contextlib.redirect_stdout(output):
                self.assertEqual(manifest.main(), 2)
            data = json.loads(output.getvalue())
            self.assertIn('ffmpeg', data['missing'])
            self.assertIn('ffprobe', data['missing'])
            self.assertIn('ocr', data['missing'])
            self.assertNotIn('asr', data['missing'])
            self.assertTrue(data['checks']['docx'])
            self.assertEqual(list(Path(tmp).iterdir()), [])
