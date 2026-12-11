from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from path_guard import OutputPathError, resolve_output_path  # noqa: E402
from plan_run import DEFAULTS, build_plan  # noqa: E402
from delivery_fingerprint import compute  # noqa: E402
from build_input_manifest import source_manifest_fingerprint  # noqa: E402
from workflow_state import state_dir, state_file  # noqa: E402


class FastPlanTests(unittest.TestCase):
    def test_source_manifest_fingerprint_is_order_independent(self) -> None:
        episodes = [
            {"episode_key": "e002", "sha256": "b" * 64},
            {"episode_key": "e001", "sha256": "a" * 64},
        ]
        reversed_episodes = list(reversed(episodes))
        self.assertEqual(
            source_manifest_fingerprint(episodes),
            source_manifest_fingerprint(reversed_episodes),
        )

    def test_formal_output_must_stay_under_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "source"
            source.mkdir()
            self.assertEqual(resolve_output_path(source), (source / "二次创作发行").resolve())
            custom = source / "用户指定交付" / "版本A"
            self.assertEqual(resolve_output_path(source, custom), custom.resolve())
            with self.assertRaises(OutputPathError):
                resolve_output_path(source, Path(temp) / "outside")

    def write_state(self, root: Path, hashes: dict[str, str], output_status: str = "current") -> None:
        cache = root / ".short-drama-cache"
        output = root / "二次创作发行"
        cache.mkdir(parents=True)
        output.mkdir(parents=True)
        state_dir(output).mkdir(parents=True)
        manifest = {
            "schema": 2,
            "status": "ready",
            "episodes": [
                {"episode_key": key, "sha256": value}
                for key, value in sorted(hashes.items())
            ],
        }
        (cache / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        state_file(output, "source_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        state_file(output, "生成清单.json").write_text(
            json.dumps(
                {
                    "status": output_status,
                    "skill_version": DEFAULTS["skill_version"],
                    "image_rule_version": DEFAULTS["image_rule_version"],
                    "script_template_version": DEFAULTS["script_template_version"],
                    "analysis_model_version": DEFAULTS["analysis_model_version"],
                    "delivery_fingerprint": "test-fingerprint",
                }
            ),
            encoding="utf-8",
        )
        state_file(output, "run_manifest.json").write_text(
            json.dumps({"status": output_status}),
            encoding="utf-8",
        )

    def test_unchanged_output_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.write_state(root, {"e001": "a", "e002": "b"})
            plan = build_plan(root, root / ".short-drama-cache", root / "二次创作发行", DEFAULTS)
            self.assertEqual(plan["mode"], "noop")
            self.assertEqual(plan["changed_episodes"], [])
            self.assertFalse(plan["model_calls_allowed"])

    def test_legacy_visible_workflow_state_moves_to_hidden_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "二次创作发行"
            self.write_state(root, {"e001": "a"})
            (output / "01_输出款_第01集").mkdir()
            state = state_dir(output)
            for name in ("source_manifest.json", "生成清单.json", "run_manifest.json"):
                shutil.move(str(state / name), str(output / name))
            state.rmdir()
            plan = build_plan(root, root / ".short-drama-cache", output, DEFAULTS)
            self.assertEqual(plan["mode"], "noop")
            self.assertTrue(state_file(output, "run_manifest.json").is_file())
            self.assertTrue(state_file(output, "生成清单.json").is_file())
            self.assertEqual(
                {p.name for p in output.iterdir() if not p.name.startswith(".")},
                {"01_输出款_第01集"},
            )

    def test_legacy_state_conflict_blocks_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            output = root / "二次创作发行"
            self.write_state(root, {"e001": "a"})
            legacy = output / "run_manifest.json"
            legacy.write_text('{"status":"legacy"}', encoding="utf-8")
            plan = build_plan(root, root / ".short-drama-cache", output, DEFAULTS)
            self.assertEqual(plan["mode"], "blocked")
            self.assertEqual(plan["reason"], "legacy_state_conflict")
            self.assertEqual(json.loads(legacy.read_text(encoding="utf-8")), {"status": "legacy"})

    def test_changed_episode_is_incremental(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.write_state(root, {"e001": "a", "e002": "b"})
            manifest = json.loads(
                (root / ".short-drama-cache" / "manifest.json").read_text()
            )
            manifest["episodes"][1]["sha256"] = "changed"
            (root / ".short-drama-cache" / "manifest.json").write_text(
                json.dumps(manifest), encoding="utf-8"
            )
            plan = build_plan(root, root / ".short-drama-cache", root / "二次创作发行", DEFAULTS)
            self.assertEqual(plan["mode"], "incremental")
            self.assertEqual(plan["changed_episodes"], ["e002"])
            self.assertTrue(plan["model_calls_allowed"])
            self.assertNotIn("asr", plan["stages"])

    def test_full_plan_skips_optional_asr_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.write_state(root, {"e001": "a"}, output_status="stale")
            plan = build_plan(root, root / ".short-drama-cache", root / "二次创作发行", DEFAULTS)
            self.assertEqual(plan["mode"], "full")
            self.assertNotIn("asr", plan["stages"])
            self.assertFalse(plan["asr_requested"])

    def test_asr_is_added_only_when_explicitly_requested(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.write_state(root, {"e001": "a"}, output_status="stale")
            plan = build_plan(
                root,
                root / ".short-drama-cache",
                root / "二次创作发行",
                DEFAULTS,
                include_asr=True,
            )
            self.assertEqual(plan["stages"][0], "asr")
            self.assertTrue(plan["asr_requested"])

    def test_missing_delivery_fingerprint_requires_verify(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.write_state(root, {"e001": "a", "e002": "b"})
            generation = json.loads(
                state_file(root / "二次创作发行", "生成清单.json").read_text()
            )
            generation.pop("delivery_fingerprint")
            state_file(root / "二次创作发行", "生成清单.json").write_text(
                json.dumps(generation), encoding="utf-8"
            )
            plan = build_plan(root, root / ".short-drama-cache", root / "二次创作发行", DEFAULTS)
            self.assertEqual(plan["mode"], "verify_required")
            self.assertFalse(plan["model_calls_allowed"])

    def test_delivery_fingerprint_ignores_macos_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "release"
            package = root / "01_输出款_第01集"
            (package / "01_人物图片").mkdir(parents=True)
            (package / "02_场景图片").mkdir()
            (package / "03_第01集剧集脚本.docx").write_text("script", encoding="utf-8")
            first = compute(root)["fingerprint"]
            (package / ".DS_Store").write_bytes(b"finder noise")
            second = compute(root)["fingerprint"]
            self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()

