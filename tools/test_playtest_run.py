#!/usr/bin/env python3
"""Evidence bundle tests (no Godot binary, X11, or network required)."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import playtest_run as runner


class PlaytestRunTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write_report(self, path, report):
        path.write_text(json.dumps(report), encoding="utf-8")

    def test_counts_and_trace_links_show_retries_but_do_not_count_skips(self):
        (self.root / "traces").mkdir()
        (self.root / "traces/boot.jsonl").touch()
        self.write_report(self.root / "scenarios.json", {"scenarios": [
            {"scenario": "boot", "transport": "headless", "ok": True,
             "quarantine_attempts": 2},
            {"scenario": "visual_sweep", "transport": "skipped-headless", "ok": True},
            {"scenario": "menu_save", "transport": "headless", "ok": False},
        ]})
        lines, status = runner.scenario_summary(self.root, 1, "/opt/Godot Bin")
        text = "\n".join(lines)
        self.assertEqual(status, 1)
        self.assertIn("1 passed, 1 failed, 0 quarantined, 1 skipped", text)
        self.assertIn("Passed on retry", text)
        self.assertIn("[Retry trace](traces/boot.jsonl)", text)
        self.assertIn("--godot-bin '/opt/Godot Bin' --scenario menu_save", text)
        self.assertNotIn("(traces/menu_save.jsonl)", text)

    def test_explorer_findings_are_standalone_replay_packs(self):
        self.write_report(self.root / "explorer.json", {
            "ok": True, "turns": 2, "coverage": {"screens": ["battle"]},
            "video_reason": "ffmpeg_missing", "findings": [{
                "anomalies": ["battle_stuck"], "commands": [{"action": "press"}],
                "video": "out-of-bundle.mp4", "replay": "stale-project-pack.json",
            }],
        })
        lines, status = runner.explorer_summary(self.root, 0, "/bin/godot")
        self.assertEqual(status, 1)
        self.assertIn("ffmpeg_missing", lines[0])
        self.assertIn("battle_stuck", lines[-1])
        pack = runner.load_report(self.root / "finding-01.json")
        self.assertEqual(pack["video"], "")
        self.assertEqual(pack["report"], "explorer.json")
        self.assertEqual(pack["commands"], [{"action": "press"}])
        self.assertEqual(runner.load_report(self.root / "explorer.json")["findings"], [pack])
        self.assertIn("PLAY_AGENT_LIVE_FILE=0", pack["replay"])
        self.assertIn(f'--replay {self.root / "finding-01.json"}', pack["replay"])
        self.assertIn('replay_dir="$(mktemp -d)" &&', pack["replay"])
        self.assertIn('--report "$replay_dir/explorer.json"', pack["replay"])
        self.assertIn('--video "$replay_dir/explorer.mp4"', pack["replay"])

    def test_missing_scenario_report_and_skipped_explorer_are_incomplete(self):
        self.assertEqual(runner.scenario_summary(self.root, 0, "godot")[1], 2)
        self.write_report(self.root / "explorer.json", {"ok": True, "skipped": True})
        self.assertEqual(runner.explorer_summary(self.root, 0, "godot")[1], 2)

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux launcher")
    def test_explorer_runs_after_scenario_failure_and_disables_external_actions(self):
        out = self.root / "bundle"
        calls = []

        def fake_lane(tool, flags, log, env):
            calls.append((tool, flags, env.copy()))
            if tool == "run_playtests.py":
                trace = Path(env["XDG_DATA_HOME"]) / "godot/app_userdata/game/logs/agent_trace.jsonl"
                trace.parent.mkdir(parents=True)
                trace.write_text('{"event":"storage_flow_failed"}\n'
                                 '{"event":"storage_flow_passed"}\n', encoding="utf-8")
                self.write_report(out / "scenarios.json", {"head_sha": "123abcd", "scenarios": [
                    {"scenario": "boot", "transport": "headless", "ok": False},
                ]})
                return 1
            self.write_report(out / "explorer.json", {"ok": True, "turns": 3})
            return 0

        with patch.object(runner, "run_lane", side_effect=fake_lane), \
             patch.dict(os.environ, {"PLAY_AGENT_LIVE_FILE": "1", "PLAY_AGENT_PLANNER_CMD": "external"}), \
             patch.object(sys, "argv", ["playtest_run.py", "--output", str(out), "--godot-bin", sys.executable]):
            self.assertEqual(runner.main(), 1)
        self.assertEqual([call[0] for call in calls], ["run_playtests.py", "play_agent_loop.py"])
        suite_env, explorer_env = (call[2] for call in calls)
        self.assertNotEqual(suite_env["XDG_DATA_HOME"], explorer_env["XDG_DATA_HOME"])
        self.assertEqual(suite_env["PLAYTEST_FORCE_HEADLESS"], "1")
        self.assertEqual(explorer_env["PLAYTEST_FORCE_HEADLESS"], "0")
        self.assertEqual(explorer_env["PLAY_AGENT_LIVE_FILE"], "0")
        self.assertEqual(explorer_env["PLAY_AGENT_PLANNER_CMD"], "")
        self.assertEqual(explorer_env["PLAY_AGENT_ANOMALY_VLM"], "0")
        self.assertIn("--report-only", calls[1][1])
        summary = (out / "summary.md").read_text(encoding="utf-8")
        self.assertIn("123abcd", summary)
        self.assertIn("[Godot trace (all attempts)](scenarios-godot.jsonl)", summary)
        self.assertEqual((out / "scenarios-godot.jsonl").read_text(encoding="utf-8"),
                         '{"event":"storage_flow_failed"}\n{"event":"storage_flow_passed"}\n')


if __name__ == "__main__":
    unittest.main()
