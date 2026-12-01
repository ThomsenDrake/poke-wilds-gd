#!/usr/bin/env python3
"""Run the portable gameplay suite and windowed explorer into one evidence bundle."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


def run_lane(tool: str, flags: list[str], log: Path, env: dict[str, str]) -> int:
    print(f"Running {tool} (progress: {log})", flush=True)
    with log.open("w", encoding="utf-8") as handle:
        return subprocess.run([sys.executable, "-u", str(TOOLS / tool), *flags],
                              cwd=ROOT, env=env, stdout=handle,
                              stderr=subprocess.STDOUT, check=False).returncode


def load_report(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return doc if isinstance(doc, dict) else {}


def copy_runtime_log(userdata: Path, filename: str, destination: Path) -> None:
    for path in userdata.glob(f"godot/app_userdata/*/logs/{filename}"):
        shutil.copyfile(path, destination)
        break


def scenario_summary(out: Path, code: int, godot: str) -> tuple[list[str], int]:
    report = load_report(out / "scenarios.json")
    results = report.get("scenarios")
    links = "[report](scenarios.json) · [runner log](scenarios.log)"
    if (out / "scenarios-godot.jsonl").is_file():
        links += " · [Godot trace (all attempts)](scenarios-godot.jsonl)"
    if code not in (0, 1) or not results:
        return [f"**Incomplete** (exit {code}) · {links}"], 2
    skipped = sum(r["transport"] == "skipped-headless" for r in results)
    passed = sum(r["ok"] and r["transport"] != "skipped-headless" for r in results)
    failed = [r for r in results if not r["ok"] and not r.get("quarantined")]
    quarantined = [r for r in results if r.get("quarantined")]
    lines = [
        f"{passed} passed, {len(failed)} failed, {len(quarantined)} quarantined, "
        f"{skipped} skipped (windowed-only) · {links}"
    ]
    for result in results:
        retried = result.get("quarantine_attempts", 0) > 1
        if result["ok"] and not retried:
            continue
        name = result["scenario"]
        status = ("Passed on retry" if result["ok"] else
                  "Quarantined" if result.get("quarantined") else "Failed")
        error = result.get("error") or {}
        trace = f"traces/{name}.jsonl"
        trace_label = "Retry trace" if retried else "Trace"
        evidence = f" [{trace_label}]({trace})." if (out / trace).is_file() else ""
        repro = shlex.join(["python3", "tools/run_playtests.py", "--fresh-save",
                            "--godot-bin", godot, "--scenario", name])
        lines.extend(["", f"- **{name}: {status}** ({error.get('code', 'see report')}). "
                      + evidence,
                      f"  Repro: `XDG_DATA_HOME=\"$(mktemp -d)\" PLAYTEST_FORCE_HEADLESS=1 {repro}`"])
    return lines, 1 if code or failed else 0


def candidate_replay(godot: str, pack_path: Path) -> str:
    command = shlex.join(["xvfb-run", "-a", "-s", "-screen 0 1280x800x24",
                          "python3", "tools/play_agent_loop.py", "--report-only",
                          "--godot-bin", godot, "--replay", str(pack_path)])
    return ('replay_dir="$(mktemp -d)" && XDG_DATA_HOME="$replay_dir/user" '
            'PLAYTEST_FORCE_HEADLESS=0 PLAY_AGENT_LIVE_FILE=0 PLAY_AGENT_ANOMALY_VLM=0 '
            f'PLAY_AGENT_RECORD_VIDEO=1 {command} --report "$replay_dir/explorer.json" '
            '--video "$replay_dir/explorer.mp4" --prior-findings "$replay_dir/empty-prior.json"')


def explorer_summary(out: Path, code: int, godot: str) -> tuple[list[str], int]:
    report_path = out / "explorer.json"
    report = load_report(report_path)
    links = "[report/replay](explorer.json) · [runner log](explorer.log)"
    if (out / "explorer-godot.log").is_file():
        links += " · [Godot log](explorer-godot.log)"
    if code not in (0, 1) or not report or report.get("skipped"):
        return [f"**Incomplete** (exit {code}) · {links}"], 2
    video = ("[recording](explorer.mp4)" if report.get("video") else
             f"no video ({report.get('video_reason') or 'not recorded'})")
    findings = report.get("findings") or []
    exceptions = report.get("exceptions") or []
    lines = [
        f"{'Completed' if report['ok'] else 'Failed'} in {report['turns']} turns; "
        f"{len(findings)} candidate findings and {len(exceptions)} engine error lines "
        f"(review before filing) · {links} · {video}",
        "",
    ]
    for key in ("screens", "verbs", "biomes"):
        lines.append(f"- {key.capitalize()}: " +
                     (", ".join(report.get("coverage", {}).get(key, [])) or "none"))
    for index, finding in enumerate(findings, 1):
        path = f"finding-{index:02}.json"
        finding.update(report="explorer.json", video="explorer.mp4" if report.get("video") else "",
                       replay=candidate_replay(godot, out / path))
        (out / path).write_text(json.dumps(finding, indent=2) + "\n", encoding="utf-8")
        lines.append(f"- [Candidate {index}]({path}): {', '.join(finding.get('anomalies', []))}")
    if findings:
        report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return lines, int(bool(code or findings or exceptions or not report["ok"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True, help="new directory for evidence")
    parser.add_argument("--godot-bin", default=os.environ.get("GODOT_BIN", "godot"))
    parser.add_argument("--headless-only", action="store_true", help="explicitly skip the explorer")
    args = parser.parse_args()
    if not sys.platform.startswith("linux"):
        parser.error("this launcher needs Linux to isolate Godot user data via XDG_DATA_HOME")
    binary = shutil.which(os.path.expanduser(args.godot_bin))
    if not binary:
        parser.error(f"Godot executable not found: {args.godot_bin}")
    godot = str(Path(binary).resolve())
    out = args.output.expanduser().resolve()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except OSError as exc:
        parser.error(f"cannot create evidence directory: {exc}")

    with tempfile.TemporaryDirectory(prefix="pokewilds-playtest-") as user_root:
        scenario_userdata = Path(user_root) / "scenario-user"
        env = dict(os.environ, PLAYTEST_FORCE_HEADLESS="1",
                   XDG_DATA_HOME=str(scenario_userdata))
        code = run_lane("run_playtests.py", [
            "--include-smoke", "--fresh-save", "--godot-bin", godot,
            "--report", str(out / "scenarios.json"), "--trace-dir", str(out / "traces"),
        ], out / "scenarios.log", env)
        copy_runtime_log(scenario_userdata, "agent_trace.jsonl", out / "scenarios-godot.jsonl")
        scenarios, status = scenario_summary(out, code, godot)
        if args.headless_only:
            explorer = ["Skipped by request (--headless-only)."]
        else:
            userdata = Path(user_root) / "explorer-user"
            env.update(XDG_DATA_HOME=str(userdata), PLAYTEST_FORCE_HEADLESS="0",
                       PLAY_AGENT_LIVE_FILE="0", PLAY_AGENT_PLANNER_CMD="",
                       PLAY_AGENT_ANOMALY_VLM="0", PLAY_AGENT_RECORD_VIDEO="1")
            env.pop("PLAY_AGENT_COMMIT_SHA", None)
            code = run_lane("play_agent_loop.py", [
                "--godot-bin", godot, "--report", str(out / "explorer.json"),
                "--video", str(out / "explorer.mp4"),
                "--report-only", "--prior-findings", str(out / "empty-prior.json"),
            ], out / "explorer.log", env)
            copy_runtime_log(userdata, "godot.log", out / "explorer-godot.log")
            explorer, window_status = explorer_summary(out, code, godot)
            status = max(status, window_status)

    commit = load_report(out / "scenarios.json").get("head_sha") or "unknown"
    lines = ["# PokeWilds playtest", "", f"Revision: `{commit}`", "",
             "## Headless scenarios", "", *scenarios, "",
             "## Windowed explorer", "", *explorer, ""]
    summary = out / "summary.md"
    summary.write_text("\n".join(lines), encoding="utf-8")
    print(summary)
    return status


if __name__ == "__main__":
    sys.exit(main())
