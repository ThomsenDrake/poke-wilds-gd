Status: current
Last verified: 2026-09-07
Review cadence days: 14
Source paths: scripts/runtime/feedback_bundle.gd, scripts/runtime/feedback_outbox.gd, scripts/core/bounded_jsonl.gd, scripts/core/feedback_redactor.gd, services/feedback-relay/src/errors.ts, services/feedback-relay/src/report_access.ts, services/feedback-relay/src/security.ts, services/feedback-relay/src/types.ts, tools/inspect_feedback_bundle.py, tools/test_feedback_bundle.py

# Feedback Report Schema

Bundle v1 is a ZIP with this exact entry allowlist:

| Entry | Required | Meaning |
| --- | --- | --- |
| `report.json` | yes | Canonical entrypoint and artifact checksums. |
| `trace.jsonl` | yes | Current process only; explicit gap record if truncated. |
| `engine.log` | yes | Sanitized newest 2 MiB of the release log. |
| `save.json` | yes | Read-only in-memory save payload at capture time. |
| `ui-tree.json` | yes | Every visible pre-dialog Control subtree under the common UI parent. |
| `screenshot.png` | no | Pre-dialog root viewport; omitted when unavailable. |
| `README.txt` | yes | One-paragraph agent handoff. |

Storage does not change schema v1. New public issue handoffs include a private
GitHub asset link and a `feedback-bundle` marker with the repository, asset ID,
and full ZIP SHA-256. The fetch tool verifies that digest and the issue's report
ID before extracting the ZIP. Older issue handoffs without this marker use the
legacy authenticated relay download and its `X-Content-SHA256` header.

`report.json` is a JSON object with `schema_version: 1`, `report_id` (UUID text),
`created_at_utc`, `message`, `tester_id`, `install_id`, `build`, `runtime`,
`game`, `capture`, and `artifacts`. `artifacts` excludes `report.json` to avoid a
self-hash and contains `{path, bytes, sha256, truncated}` for every other entry.
`build` contains only version/SHA/build/channel—never endpoint or invite token.
Anonymous alpha reports use `tester_id: "PUBLIC-ALPHA"` with channel `public` or
`playtest`; install IDs keep their existing random 32-hex format. Feedback mode and
endpoint belong only to embedded configuration and the local private route. The
schema version, exact ZIP allowlist, and manifest agreement checks remain v1.

New captures include two additive `game` fields. Older v1 bundles may omit them:

- `recent_actions`: up to 100 entries, oldest first, each with exactly
  `action`, `t_ms` (nondecreasing monotonic milliseconds since engine start), and
  `tile` (integer `[x, y]` sampled before dispatch). Action names are
  `move_up`, `move_down`, `move_left`, `move_right`, `action_a`, `action_b`,
  `run`, `start`, and `build_toggle`. A shared binding can match multiple
  actions; these are mapped presses, not a record of what the game executed.
  Raw keycodes, text, releases, echoes, and feedback-dialog input are excluded.
- `battle`: `null` when `battle_active` is false; otherwise an object with
  `type` (`wild`, `legendary`, or `shadow`), `turn` (starts at zero and
  advances for each move round or item counterattack), and `player` and
  `enemy` objects with `species_id`, `level`, `hp`, `max_hp`, `status`, and
  `moves` (up to four `{move_id, pp, max_pp}` entries). Identifiers are bounded
  catalog IDs, and status is the current battle status code or an empty string.

Both fields are private diagnostics, not public GitHub issue fields.

`POST /v1/reports` metadata repeats the private manifest identity/capture fields, including
`capture.screen` and `capture.screenshot_available`, and adds
`bundle_sha256`/`bundle_bytes`. The relay requires schema, report UUID, message,
tester/install IDs, build, runtime, game, and capture values inside the ZIP to agree with this
envelope. Maximums are 64 KiB metadata,
16 MiB compressed ZIP, 24 MiB total uncompressed entries, and seven entries.
The client reduces engine-log and trace data against both byte caps before committing
the ZIP and fails locally when irreducible entries alone exceed a cap.

Agents must reject duplicate or unexpected paths, nested paths, traversal segments,
symlink-prone entries, compressed input above 16 MiB, unsupported ZIP methods, central/local
or computed CRC mismatch, checksum mismatch, unsupported schema, or envelope/manifest
disagreement. `capture.screenshot_available` must exactly match `screenshot.png` presence
and `capture.screen` must equal `game.current_screen`. Extraction requires a new empty destination and atomically publishes only a
fully written temporary sibling tree.
`python3 tools/inspect_feedback_bundle.py <zip> --extract <dir>` is the canonical
stdlib validator.
