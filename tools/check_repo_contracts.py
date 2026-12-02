from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import tomllib

from legibility_lib import (
    METADATA_FIELDS,
    REQUIRED_DOC_DIRS,
    REQUIRED_DOC_FILES,
    code_and_scene_files,
    derive_layer,
    docs_markdown,
    format_issues,
    internal_links,
    load_registry,
    metadata_due,
    parse_metadata,
    relative_path,
    registry_paths,
    resolve_link,
    source_paths_from_metadata,
    trace_event_docs,
    trace_literals,
)


# Build-phased spec exemption: a FROZEN multi-build spec (docs/product-specs/world-depth.md)
# lists its whole-phase source set in the "Source paths" metadata up front, but the later
# builds' files legitimately do not exist yet. An entry explicitly marked "(Build N)" (N >= 2)
# is exempt from the missing-path rule until its build lands; the stale-marker backstop below
# forces the marker OFF the moment the path exists, so the exemption can never outlive the gap.
BUILD_STAGED_SOURCE_MARKER = re.compile(r"^(.+?)\s*\(Build ([2-9]|\d{2,})\)$")


def report_stamp_issues(root: Path) -> list[str]:
    """Validate the playtest-report stamp schema (freshness-refusal hook).

    Presence-only: when .godot-smoke/playtest-report.json exists it must carry
    the head_sha, godot_version, window, and renderer keys. Null values are
    allowed for fields only windowed runs can supply; an absent report is not
    an issue.
    """
    report_path = root / ".godot-smoke" / "playtest-report.json"
    if not report_path.exists():
        return []
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [f"playtest-report.json is unreadable: {exc}"]
    if not isinstance(report, dict):
        return ["playtest-report.json is missing required stamp keys: head_sha, godot_version, window, renderer"]
    missing = [key for key in ("head_sha", "godot_version", "window", "renderer") if key not in report]
    if missing:
        return [f"playtest-report.json is missing required stamp keys: {', '.join(missing)}"]
    return []


BASELINE_DIR = "docs/generated/visual-baselines"
SIDECAR_SUFFIX = ".sidecar.json"
CORE_TOOLS_DIR = "tools"
# Third-party modules permitted in core tools. Deliberately EMPTY: the optional
# vision extra stays a SEPARATE non-core tool (see OPTIONAL_TOOL_EXEMPTIONS
# below) so the core verification tooling never needs a pip install. Keeping
# this set empty is a PINNED INVARIANT — a module-level third-party allowlist
# would defeat the leak guard in _check_import.
THIRD_PARTY_EXEMPTIONS: set[str] = set()

# Optional non-core tools exempt from the stdlib-only rule — the documented
# registry of exempt optional tools. vision_metrics.py is the ONE entry: the
# pyproject [project.optional-dependencies] vision = ["scikit-image"] extra.
# It degrades gracefully when scikit-image is absent (SKIMAGE_AVAILABLE guard)
# and NEVER gates CI. Core tools remain stdlib-only; add no other names here.
OPTIONAL_TOOL_EXEMPTIONS: set[str] = {"vision_metrics.py"}

POKEAPI_CI_WORKFLOWS = (
    ".github/workflows/repo-contracts.yml",
    ".github/workflows/playtests-headless.yml",
)
POKEAPI_CACHE_KEY = "key: pokeapi-api-data-v2-${{ hashFiles('tools/api_data_pin.json') }}"
POKEAPI_FETCH_COMMAND = "run: python3 tools/import_pokeapi.py --fetch-pinned"
POKEAPI_CI_CONSUMERS = {
    ".github/workflows/repo-contracts.yml": "python3 tools/import_pokeapi.py --check",
    ".github/workflows/playtests-headless.yml": "python3 tools/verify_all.py --skip-windowed",
}

FEEDBACK_RELAY_DEPLOY_WORKFLOW = ".github/workflows/feedback-relay-deploy.yml"
PLAYTEST_RELEASE_WORKFLOW = ".github/workflows/playtest-release.yml"
PUBLIC_RELEASE_WORKFLOW = ".github/workflows/public-release.yml"
PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW = ".github/workflows/enqueue-playtest-feedback.yml"


def _workflow_step_blocks(text: str) -> list[list[str]]:
    """Return active lines for actual six-space GitHub Actions step blocks."""
    starts = [match.start() for match in re.finditer(r"(?m)^      - ", text)]
    blocks: list[list[str]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(text)
        lines = []
        for line in text[start:end].splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            lines.append(line.strip())
        blocks.append(lines)
    return blocks


def _active_yaml_text(text: str) -> str:
    """Remove YAML comments without treating hashes inside quotes as comments."""
    active_lines: list[str] = []
    for original_line in text.splitlines():
        line = original_line
        quote = ""
        escaped = False
        index = 0
        while index < len(line):
            char = line[index]
            if quote == '"':
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    quote = ""
            elif quote == "'":
                if char == "'" and index + 1 < len(line) and line[index + 1] == "'":
                    index += 1
                elif char == "'":
                    quote = ""
            elif char in ('"', "'"):
                quote = char
            elif char == "#" and (index == 0 or line[index - 1].isspace()):
                line = line[:index]
                break
            index += 1
        active_lines.append(line.rstrip())
    return "\n".join(active_lines)


def _yaml_mapping_block(text: str, header: str) -> list[str]:
    """Return one indentation-scoped YAML mapping block without blank lines."""
    lines = text.splitlines()
    matches = [index for index, line in enumerate(lines) if line == header]
    if len(matches) != 1:
        return []
    header_indent = len(header) - len(header.lstrip())
    block = [header]
    for line in lines[matches[0] + 1:]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= header_indent:
            break
        block.append(line)
    return block


def _active_jsonc_text(text: str) -> str:
    """Remove JSONC line/block comments while preserving quoted strings."""
    active: list[str] = []
    in_string = False
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        following = text[index + 1] if index + 1 < len(text) else ""
        if in_string:
            active.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            active.append(char)
            index += 1
            continue
        if char == "/" and following == "/":
            index += 2
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and following == "*":
            index += 2
            closed = False
            while index + 1 < len(text) and text[index:index + 2] != "*/":
                if text[index] in "\r\n":
                    active.append(text[index])
                index += 1
            if index + 1 < len(text):
                closed = True
                index += 2
            if not closed:
                active.append("/*")
                index = len(text)
            continue
        active.append(char)
        index += 1
    return "".join(active)


def _workflow_job_blocks(text: str) -> dict[str, list[str]]:
    """Return top-level job blocks keyed by job name, retaining duplicates."""
    jobs_at = text.find("\njobs:\n")
    if jobs_at < 0:
        return {}
    jobs_text = text[jobs_at + len("\njobs:\n"):]
    starts = list(re.finditer(r"(?m)^  ([A-Za-z0-9_-]+):(?:\n|$)", jobs_text))
    blocks: dict[str, list[str]] = {}
    for index, match in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(jobs_text)
        blocks.setdefault(match.group(1), []).append(jobs_text[match.start():end])
    return blocks


PR_ALWAYS_REPORT_GATES = {
    ".github/workflows/repo-contracts.yml": ("static-contracts", "legibility"),
    ".github/workflows/playtests-headless.yml": ("headless-gate",),
}


def pr_gate_always_reports_issues(root: Path) -> list[str]:
    """Keep the PR gates reporting on every PR so they can be required checks.

    A PR-level ``paths:`` filter leaves a required check pending forever on a
    PR outside those paths. The PR trigger stays unfiltered; a ``changes`` job
    matches the diff against the push paths and each gate skips (reports
    success) only when that job explicitly says nothing matched.
    """
    issues: list[str] = []
    for rel, gates in PR_ALWAYS_REPORT_GATES.items():
        path = root / rel
        if not path.exists():
            issues.append(f"Missing PR gate workflow: {rel}")
            continue
        text = _active_yaml_text(path.read_text(encoding="utf-8"))
        if _yaml_mapping_block(text, "  pull_request:") != ["  pull_request:"]:
            issues.append(f"{rel} pull_request trigger must not filter paths or branches")
        if "    paths:" not in _yaml_mapping_block(text, "  push:"):
            issues.append(f"{rel} push trigger must list the gated paths")
        if f"WORKFLOW_FILE: {rel}" not in text:
            issues.append(f"{rel} changes job must read its own push paths")
        jobs = _yaml_mapping_block(text, "jobs:")
        for gate in gates:
            block = _yaml_mapping_block("\n".join(jobs), f"  {gate}:")
            if "    needs: changes" not in block or not any(
                line.startswith("    if: ${{ !cancelled() && !github.event.repository.private"
                                " && needs.changes.outputs.gated != 'false'")
                for line in block
            ):
                issues.append(
                    f"{rel} job {gate} must need changes and run unless it reports gated=false"
                )
    return issues


def pokeapi_ci_cache_issues(root: Path) -> list[str]:
    """Keep CI freshness checks tied to the committed PokeAPI pin.

    Actions caches are immutable.  The v2 key invalidates the one cache that
    the former ``--refresh`` step populated from a newer upstream revision,
    while the unconditional ``--fetch-pinned`` step repairs any restored
    directory before ``--check`` consumes it.
    """
    issues: list[str] = []
    for rel in POKEAPI_CI_WORKFLOWS:
        path = root / rel
        if not path.exists():
            issues.append(f"Missing PokeAPI CI workflow: {rel}")
            continue
        steps = _workflow_step_blocks(path.read_text(encoding="utf-8"))
        cache_steps = [
            index for index, lines in enumerate(steps)
            if "uses: actions/cache@v4" in lines and "path: tools/.cache" in lines
        ]
        fetch_steps = [
            index for index, lines in enumerate(steps) if POKEAPI_FETCH_COMMAND in lines
        ]
        consumer_command = POKEAPI_CI_CONSUMERS[rel]
        consumer_steps = [
            index for index, lines in enumerate(steps)
            if any(consumer_command in line for line in lines)
        ]

        if len(cache_steps) != 1:
            issues.append(f"{rel} must contain exactly one tools/.cache restore step")
        elif POKEAPI_CACHE_KEY not in steps[cache_steps[0]]:
            issues.append(f"{rel} must use the versioned pinned PokeAPI cache key")
        if len(fetch_steps) != 1:
            issues.append(f"{rel} must run --fetch-pinned before catalog freshness")
        elif any(line.startswith("if:") for line in steps[fetch_steps[0]]):
            issues.append(f"{rel} must run --fetch-pinned unconditionally after cache restore")
        if len(consumer_steps) != 1:
            issues.append(f"{rel} must contain exactly one pinned-cache consumer step")
        if len(cache_steps) == len(fetch_steps) == len(consumer_steps) == 1:
            if not cache_steps[0] < fetch_steps[0] < consumer_steps[0]:
                issues.append(
                    f"{rel} must order pinned cache restore -> --fetch-pinned -> consumer")
        if any("--refresh" in line for lines in steps for line in lines):
            issues.append(f"{rel} must never run --refresh in CI")
    return issues


def feedback_relay_deploy_issues(root: Path) -> list[str]:
    """Pin the relay's validate -> staging -> production deployment contract."""
    path = root / FEEDBACK_RELAY_DEPLOY_WORKFLOW
    if not path.exists():
        return [f"Missing feedback relay deployment workflow: {FEEDBACK_RELAY_DEPLOY_WORKFLOW}"]
    text = _active_yaml_text(path.read_text(encoding="utf-8"))
    issues: list[str] = []
    wrangler_path = root / "services/feedback-relay/wrangler.jsonc"
    worker_path = root / "services/feedback-relay/src/index.ts"
    if not wrangler_path.exists() or not worker_path.exists():
        issues.append("feedback relay deployment requires Wrangler config and Worker source")
    else:
        wrangler_text = wrangler_path.read_text(encoding="utf-8")
        worker_text = worker_path.read_text(encoding="utf-8")
        try:
            wrangler = json.loads(_active_jsonc_text(wrangler_text))
        except (TypeError, ValueError) as exc:
            issues.append(f"feedback relay Wrangler config is unreadable: {exc}")
            wrangler = {}
        environments = wrangler.get("env", {}) if isinstance(wrangler, dict) else {}
        staging = environments.get("staging", {}) if isinstance(environments, dict) else {}
        production_binding = wrangler.get("version_metadata") if isinstance(wrangler, dict) else None
        staging_binding = staging.get("version_metadata") if isinstance(staging, dict) else None
        if (
            production_binding != {"binding": "WORKER_VERSION"}
            or staging_binding != {"binding": "WORKER_VERSION"}
        ):
            issues.append(
                "feedback relay must bind Worker version metadata in production and staging"
            )
        if (
            "version_id: env.WORKER_VERSION.id" not in worker_text
            or "version_tag: env.WORKER_VERSION.tag" not in worker_text
        ):
            issues.append("feedback relay health must report the executing Worker version")
    required = (
        "branches:\n      - main",
        '      - "services/feedback-relay/**"',
        (
            "group: feedback-relay-${{ github.event_name == 'pull_request' && "
            "format('pr-{0}', github.event.pull_request.number) || github.ref }}"
        ),
        "cancel-in-progress: false",
        "run: npm ci",
        "run: npm run check",
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        "actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020",
        "npx wrangler deploy --dry-run --strict --keep-vars --env staging",
        'npx wrangler deploy --dry-run --strict --keep-vars --env=""',
        "environment: feedback-staging",
        "environment: feedback-production",
        "CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}",
        "CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}",
        "npx wrangler d1 migrations apply DB --remote --env staging",
        'npx wrangler d1 migrations apply DB --remote --env=""',
        '--tag "${GITHUB_SHA}"',
        "WRANGLER_OUTPUT_FILE_PATH: ${{ runner.temp }}/feedback-staging-deploy.jsonl",
        "WRANGLER_OUTPUT_FILE_PATH: ${{ runner.temp }}/feedback-production-deploy.jsonl",
        'h.version_id !== d.version_id',
        'h.version_tag !== process.env.GITHUB_SHA',
    )
    for fragment in required:
        if fragment not in text:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} is missing deployment contract: {fragment}"
            )
    if _yaml_mapping_block(text, "permissions:") != [
        "permissions:",
        "  contents: read",
    ]:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} workflow permissions must be exactly contents: read"
        )
    for action_ref in (
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        "actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020",
    ):
        if text.count(action_ref) != 3:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must pin {action_ref} in all three jobs"
            )

    expected_push_trigger = [
        "  push:",
        "    branches:",
        "      - main",
        "    paths:",
        '      - ".github/workflows/feedback-relay-deploy.yml"',
        '      - "services/feedback-relay/**"',
    ]
    expected_pull_request_trigger = [
        "  pull_request:",
        "    paths:",
        '      - ".github/workflows/feedback-relay-deploy.yml"',
        '      - "services/feedback-relay/**"',
    ]
    expected_on = [
        "on:",
        *expected_push_trigger,
        *expected_pull_request_trigger,
        "  workflow_dispatch:",
    ]
    if _yaml_mapping_block(text, "on:") != expected_on:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must use only its exact push, pull-request, and manual triggers"
        )
    if _yaml_mapping_block(text, "  push:") != expected_push_trigger:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must use the exact main-push relay trigger"
        )
    if _yaml_mapping_block(text, "  pull_request:") != expected_pull_request_trigger:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must validate every relay pull-request update"
        )
    if _yaml_mapping_block(text, "concurrency:") != [
        "concurrency:",
        "  group: feedback-relay-${{ github.event_name == 'pull_request' && format('pr-{0}', github.event.pull_request.number) || github.ref }}",
        "  cancel-in-progress: false",
    ]:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must use the exact non-cancelling deployment concurrency contract"
        )
    if _yaml_mapping_block(text, "defaults:") != [
        "defaults:",
        "  run:",
        "    working-directory: services/feedback-relay",
    ]:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must use only the contracted run working directory"
        )
    workflow_keys = [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line and not line[0].isspace() and re.match(r"^[A-Za-z0-9_-]+:", line)
    ]
    if workflow_keys != ["name", "on", "permissions", "concurrency", "defaults", "jobs"]:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must contain only its contracted workflow keys"
        )
    deploy_if = (
        "if: github.event_name == 'push' || (github.event_name == 'workflow_dispatch' "
        "&& github.ref == 'refs/heads/main')"
    )
    if text.count(deploy_if) != 2:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must deploy only a push or manual dispatch of main"
        )
    credential_step_names = {
        "Apply staging D1 migrations",
        "Deploy staging Worker",
        "Apply production D1 migrations",
        "Deploy production Worker",
    }
    deployment_record_line = (
        'deployment="$(OUTPUT_FILE="${RUNNER_TEMP}/%s" node -e \'const fs=require("node:fs"); '
        'const rows=fs.readFileSync(process.env.OUTPUT_FILE,"utf8").split(/\\r?\\n/).filter(Boolean).map(JSON.parse); '
        'const deploys=rows.filter((row)=>row.type==="deploy"); const d=deploys[0]; '
        'if (deploys.length !== 1 || typeof d.version_id !== "string" || d.version_id.length === 0 || '
        '!Array.isArray(d.targets)) process.exit(1); '
        'process.stdout.write(JSON.stringify(d))\')"'
    )
    health_url_line = (
        'health_url="$(DEPLOYMENT="$deployment" node -e \'const d=JSON.parse(process.env.DEPLOYMENT); '
        'const urls=d.targets.flatMap((target)=>{if(typeof target!=="string")return[];'
        'try{const u=new URL(target);return u.protocol==="https:"?[u]:[]}catch{return[]}}); '
        'if(urls.length!==1)process.exit(1); const u=urls[0]; u.pathname="/healthz"; '
        'u.search=""; u.hash=""; process.stdout.write(u.href)\')"'
    )
    health_request_prefix = (
        'if response="$(curl --fail-with-body --silent --show-error --max-time 10 '
        '"$health_url")" && '
    )

    def health_step_contract(environment: str, output_file: str) -> tuple[str, ...]:
        assertion = (
            health_request_prefix
            + 'DEPLOYMENT="$deployment" RESPONSE="$response" node -e \'const d=JSON.parse(process.env.DEPLOYMENT); '
            'const h=JSON.parse(process.env.RESPONSE); if (h.ok !== true || '
            f'h.environment !== "{environment}" || h.report_schema !== 1 || '
            'h.version_id !== d.version_id || h.version_tag !== process.env.GITHUB_SHA) '
            "process.exit(1)\'; then"
        )
        return (
            "run: |",
            deployment_record_line % output_file,
            health_url_line,
            "for attempt in 1 2 3 4 5 6; do",
            assertion,
            "exit 0",
            "fi",
            'if [ "$attempt" -lt 6 ]; then sleep 2; fi',
            "done",
            "exit 1",
        )

    credential_env = (
        "env:",
        "CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}",
        "CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}",
    )
    job_step_contracts = {
        "validate": {
            "Install from the lockfile": ("run: npm ci",),
            "Validate repository deployment contracts": (
                "run: python3 ../../tools/check_repo_contracts.py",
            ),
            "Type-check and test the Worker": ("run: npm run check",),
            "Validate the staging deployment bundle": (
                "run: npx wrangler deploy --dry-run --strict --keep-vars --env staging",
            ),
            "Validate the production deployment bundle": (
                'run: npx wrangler deploy --dry-run --strict --keep-vars --env=""',
            ),
        },
        "deploy-staging": {
            "Install from the lockfile": ("run: npm ci",),
            "Apply staging D1 migrations": (
                "run: npx wrangler d1 migrations apply DB --remote --env staging",
                *credential_env,
            ),
            "Deploy staging Worker": (
                'run: npx wrangler deploy --strict --keep-vars --env staging --tag "${GITHUB_SHA}" --message "GitHub Actions ${GITHUB_SHA}"',
                "env:",
                "WRANGLER_OUTPUT_FILE_PATH: ${{ runner.temp }}/feedback-staging-deploy.jsonl",
                *credential_env[1:],
            ),
            "Verify staging health": health_step_contract(
                "staging", "feedback-staging-deploy.jsonl"
            ),
        },
        "deploy-production": {
            "Install from the lockfile": ("run: npm ci",),
            "Apply production D1 migrations": (
                'run: npx wrangler d1 migrations apply DB --remote --env=""',
                *credential_env,
            ),
            "Deploy production Worker": (
                'run: npx wrangler deploy --strict --keep-vars --env="" --tag "${GITHUB_SHA}" --message "GitHub Actions ${GITHUB_SHA}"',
                "env:",
                "WRANGLER_OUTPUT_FILE_PATH: ${{ runner.temp }}/feedback-production-deploy.jsonl",
                *credential_env[1:],
            ),
            "Verify production health": health_step_contract(
                "production", "feedback-production-deploy.jsonl"
            ),
        },
    }
    job_blocks = _workflow_job_blocks(text)
    if set(job_blocks) != set(job_step_contracts):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must contain only validate, deploy-staging, and deploy-production jobs"
        )
    job_metadata = {
        "validate": ("runs-on: ubuntu-latest", "timeout-minutes: 15"),
        "deploy-staging": (
            deploy_if,
            "needs: validate",
            "runs-on: ubuntu-latest",
            "timeout-minutes: 15",
            "environment: feedback-staging",
        ),
        "deploy-production": (
            deploy_if,
            "needs: deploy-staging",
            "runs-on: ubuntu-latest",
            "timeout-minutes: 15",
            "environment: feedback-production",
        ),
    }
    job_keys = {
        "validate": ["runs-on", "timeout-minutes", "steps"],
        "deploy-staging": [
            "if", "needs", "runs-on", "timeout-minutes", "environment", "steps"
        ],
        "deploy-production": [
            "if", "needs", "runs-on", "timeout-minutes", "environment", "steps"
        ],
    }
    for job_name, step_contracts in job_step_contracts.items():
        blocks = job_blocks.get(job_name, [])
        if len(blocks) != 1:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must contain exactly one {job_name!r} job"
            )
            continue
        job = blocks[0]
        raw_job_lines = [line.rstrip() for line in job.splitlines() if line.strip()]
        actual_job_keys = [
            line.strip().split(":", 1)[0]
            for line in job.splitlines()
            if re.match(r"^    [A-Za-z0-9_-]+:", line)
        ]
        if actual_job_keys != job_keys[job_name]:
            issues.append(
                f"feedback relay job {job_name!r} must contain only its contracted job keys"
            )
        job_if_lines = [
            line.strip() for line in job.splitlines() if re.match(r"^    if:", line)
        ]
        expected_job_if = [] if job_name == "validate" else [deploy_if]
        if job_if_lines != expected_job_if:
            issues.append(
                f"feedback relay job {job_name!r} must use only its contracted if guard"
            )
        if any(re.match(r"^    continue-on-error:", line) for line in job.splitlines()):
            issues.append(
                f"feedback relay job {job_name!r} must not continue on error"
            )
        if any(re.match(r"^    permissions:", line) for line in job.splitlines()):
            issues.append(
                f"feedback relay job {job_name!r} must not override workflow permissions"
            )
        for metadata_line in job_metadata[job_name]:
            if raw_job_lines.count(f"    {metadata_line}") != 1:
                issues.append(
                    f"feedback relay job {job_name!r} is missing {metadata_line!r}"
                )
        step_blocks = _workflow_step_blocks(job)
        expected_action_steps = [
            ["- uses: actions/checkout@11d5960a326750d5838078e36cf38b85af677262"],
            [
                "- uses: actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020",
                "with:",
                'node-version: "22"',
                "cache: npm",
                "cache-dependency-path: services/feedback-relay/package-lock.json",
            ],
        ]
        action_steps = [
            lines for lines in step_blocks
            if lines and not lines[0].startswith("- name: ")
        ]
        if action_steps != expected_action_steps:
            issues.append(
                f"feedback relay job {job_name!r} must use only the exact pinned action steps"
            )
        named_steps: dict[str, list[list[str]]] = {}
        for lines in step_blocks:
            first_line = lines[0] if lines else ""
            step_name = (
                first_line.removeprefix("- name: ")
                if first_line.startswith("- name: ")
                else ""
            )
            if any(
                line.startswith("if:") or line.startswith("continue-on-error:")
                for line in lines
            ):
                label = step_name or first_line or "unnamed step"
                issues.append(
                    f"feedback relay step {label!r} must not use if or continue-on-error"
                )
            run_count = sum(line.startswith("run:") for line in lines)
            uses_count = sum(
                line.startswith("uses:") or line.startswith("- uses:") for line in lines
            )
            env_count = sum(line == "env:" or line.startswith("env: ") for line in lines)
            expected_env_count = 1 if step_name in credential_step_names else 0
            if (
                (step_name and (run_count != 1 or uses_count != 0))
                or (not step_name and (run_count != 0 or uses_count != 1))
                or env_count != expected_env_count
                or any(line.startswith("name:") for line in lines[1:])
            ):
                label = step_name or first_line or "unnamed step"
                issues.append(
                    f"feedback relay step {label!r} must use only its contracted structure"
                )
            if first_line.startswith("- name: "):
                named_steps.setdefault(step_name, []).append(lines)
        if len(step_blocks) != len(step_contracts) + 2 or set(named_steps) != set(step_contracts):
            issues.append(
                f"feedback relay job {job_name!r} must contain only its contracted steps"
            )
        for step_name, required_lines in step_contracts.items():
            matches = named_steps.get(step_name, [])
            if len(matches) != 1:
                issues.append(
                    f"feedback relay job {job_name!r} must contain exactly one {step_name!r} step"
                )
                continue
            expected_lines = [f"- name: {step_name}", *required_lines]
            if matches[0] != expected_lines:
                issues.append(
                    f"feedback relay step {step_name!r} must match its complete contracted structure"
                )
    if re.search(r"(?m)^    env:\n      CLOUDFLARE_", text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must scope Cloudflare credentials to individual steps"
        )
    credential_names = ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID")
    secrets_context = re.compile(r"\bsecrets\b")
    credential_references = {}
    credential_assignments = {}
    for secret_name in credential_names:
        escaped_name = re.escape(secret_name)
        secret_access = (
            rf"secrets\s*(?:\.\s*{escaped_name}|"
            rf"\[\s*['\"]{escaped_name}['\"]\s*\])"
        )
        credential_references[secret_name] = re.compile(
            rf"\$\{{\{{\s*{secret_access}\s*\}}\}}"
        )
        credential_assignments[secret_name] = re.compile(
            rf"^{escaped_name}\s*:\s*['\"]?\$\{{\{{\s*{secret_access}\s*\}}\}}['\"]?$"
        )
    credential_step_counts = {name: 0 for name in credential_step_names}
    for lines in _workflow_step_blocks(text):
        first_line = lines[0] if lines else ""
        step_name = (
            first_line.removeprefix("- name: ")
            if first_line.startswith("- name: ")
            else ""
        )
        present = {
            secret_name
            for secret_name, pattern in credential_references.items()
            if any(pattern.search(line) for line in lines)
        }
        uses_secrets_context = any(secrets_context.search(line) for line in lines)
        assigned = {
            secret_name
            for secret_name, pattern in credential_assignments.items()
            if any(pattern.fullmatch(line) for line in lines)
        }
        if step_name in credential_step_names:
            credential_step_counts[step_name] += 1
            missing = sorted(set(credential_names) - assigned)
            if missing:
                issues.append(
                    f"feedback relay step {step_name!r} must receive both Cloudflare credentials; "
                    f"missing {', '.join(missing)}"
                )
        elif uses_secrets_context:
            label = step_name or first_line or "unnamed step"
            details = f": {', '.join(sorted(present))}" if present else ""
            issues.append(
                f"feedback relay step {label!r} must not receive GitHub secrets{details}"
            )
    for step_name, count in sorted(credential_step_counts.items()):
        if count != 1:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must contain exactly one {step_name!r} step"
            )
    for secret_name, pattern in credential_references.items():
        if len(pattern.findall(text)) != 4:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must expose {secret_name} only to four migration/deploy steps"
            )
    active_text = text
    quoted_mapping_key = re.compile(
        r'''(?m)^\s*(?:-\s*)?(?:"[^"\r\n]+"|'[^'\r\n]+')\s*:'''
    )
    if quoted_mapping_key.search(active_text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not use quoted YAML mapping keys"
        )
    explicit_mapping_key = re.compile(
        r"(?m)^\s*(?:-\s*)?\?(?:[ \t]|$)"
    )
    if explicit_mapping_key.search(active_text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not use explicit YAML mapping keys"
        )
    spaced_mapping_colon = re.compile(
        r"(?m)^\s*(?:-\s*)?[A-Za-z0-9_-]+[ \t]+:"
    )
    if spaced_mapping_colon.search(active_text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not use whitespace before YAML mapping colons"
        )
    yaml_anchor_or_alias = re.compile(
        r"(?m)(?:^|[\s:\-\[\{,])[&*](?![&*])[^ \t\r\n\[\]\{\},]+"
    )
    if yaml_anchor_or_alias.search(active_text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not use YAML anchors or aliases"
        )
    for pattern in credential_references.values():
        active_text = pattern.sub("", active_text)
    if secrets_context.search(active_text):
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not expose any other GitHub secrets context"
        )

    staging_at = text.find("  deploy-staging:")
    production_at = text.find("  deploy-production:")
    if staging_at < 0 or production_at < 0 or staging_at >= production_at:
        issues.append(
            f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must declare staging before production"
        )
    else:
        staging = text[staging_at:production_at]
        production = text[production_at:]
        if "needs: validate" not in staging:
            issues.append("feedback relay staging deployment must need validate")
        if "needs: deploy-staging" not in production:
            issues.append("feedback relay production deployment must need deploy-staging")
        for label, block in (("staging", staging), ("production", production)):
            migrate_at = block.find("wrangler d1 migrations apply")
            deploy_at = block.find("wrangler deploy --strict")
            health_at = block.find("/healthz")
            if not (0 <= migrate_at < deploy_at < health_at):
                issues.append(
                    f"feedback relay {label} must order migration -> deploy -> health check"
                )

    forbidden = ("GITHUB_PRIVATE_KEY", "ADMIN_TOKEN", "invite_token")
    for secret_name in forbidden:
        if secret_name in text:
            issues.append(
                f"{FEEDBACK_RELAY_DEPLOY_WORKFLOW} must not receive Worker runtime secret {secret_name}"
            )
    return issues


def playtest_release_workflow_issues(root: Path) -> list[str]:
    """Pin the shared three-OS alpha release and invitation-free feedback contract."""
    path = root / PLAYTEST_RELEASE_WORKFLOW
    if not path.exists():
        return [f"Missing playtest release workflow: {PLAYTEST_RELEASE_WORKFLOW}"]
    text = _active_yaml_text(path.read_text(encoding="utf-8"))
    issues: list[str] = []
    required = (
        "name: playtest-release",
        "  workflow_dispatch:",
        '      - "playtest-*"',
        "  workflow_run:",
        "      - playtests-headless",
        "      - feedback-relay-deploy",
        "      - completed",
        "      - main",
        "  GODOT_VERSION: 4.6.1-stable",
        "    environment: playtest-release",
        'python3 tools/publish_update.py --channel "${CHANNEL}" --feedback-endpoint "${ALPHA_FEEDBACK_ENDPOINT}"',
        "ALPHA_FEEDBACK_ENDPOINT: ${{ vars.ALPHA_FEEDBACK_ENDPOINT || 'https://poke-wilds-feedback-relay.drake-t.workers.dev' }}",
        "PLAYTEST_FEEDBACK_ADMIN_TOKEN: ${{ secrets.PLAYTEST_FEEDBACK_ADMIN_TOKEN }}",
        "PLAYTEST_FEEDBACK_ENDPOINT: ${{ secrets.PLAYTEST_FEEDBACK_ENDPOINT }}",
        "CLOUDFLARE_API_TOKEN: ${{ secrets.CLOUDFLARE_API_TOKEN }}",
        "CLOUDFLARE_ACCOUNT_ID: ${{ secrets.CLOUDFLARE_ACCOUNT_ID }}",
        "Godot_v${GODOT_VERSION}_export_templates.tpz",
        "export_templates/4.6.1.stable",
        "GODOT_BIN=\"$HOME/godot-bin/godot\"",
        "github.event.workflow_run.conclusion == 'success'",
        "github.event.workflow_run.event == 'push'",
        "github.event.workflow_run.head_repository.full_name == github.repository",
        "ref: ${{ github.event.workflow_run.head_sha || github.ref }}",
        "group: playtest-release-playtest",
        "  CHANNEL: playtest",
        "refusing stale playtest publish",
        "Recheck origin/main before publish",
        "refusing unvalidated playtest publish",
        "gh run list --workflow playtests-headless",
        'select(.event != "pull_request")',
        "wanted=\"$(git rev-parse HEAD)\"",
        "git rev-parse origin/main",
        "  cancel-in-progress: false",
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
        "actions/setup-node@49933ea5288caeca8642d1e84afbd3f7d6820020",
        "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830",
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
        "run: npm ci",
        "gh release create",
        "gh release upload",
        "gh release view",
        "gh release edit",
        "Resolve a playtest-* tag on this SHA",
        "--prerelease",
        "waiting for playtests-headless",
        "steps.release.outputs.tag",
        "RELEASE_TAG",
        "steps.gate.outputs.skip_publish != 'true'",
        "assert_latest_matches_commit",
        "--clobber",
        "stage_github_release_assets",
        "stage_github_release_from_latest",
        "--already-published",
        "already_published",
        "github.event_name != 'workflow_dispatch'",
        "github.event.workflow_run.name != 'playtests-headless'",
        "Require the production relay for this SHA",
        "--require-production-relay",
        "gh run list --workflow feedback-relay-deploy",
        "refusing stale production relay",
        "production_relay=",
        "run_count \"$tag\" success",
        "set -o pipefail",
        "skip_publish",
        "in_progress",
        "waiting",
        "PokeWilds-linux.x86_64",
        "Linux, Windows, and macOS",
        "receipt must not mention invite tokens",
    )
    for fragment in required:
        if fragment not in text:
            issues.append(
                f"{PLAYTEST_RELEASE_WORKFLOW} is missing release contract: {fragment}"
            )
    if '      - "v*"' in text:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must not trigger on v*; public-release owns that namespace"
        )
    if "package_playtest.py" in text or "--friend" in text:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must publish shared updates, not per-friend packages"
        )
    for fragment in ("PLAYTEST_COHORT_INVITE_TOKEN", "PLAYTEST_COHORT_NICKNAME", "--require-cohort"):
        if fragment in text:
            issues.append(
                f"{PLAYTEST_RELEASE_WORKFLOW} must not require or embed cohort credentials: {fragment}"
            )
    if "description: Shared update channel" in text:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must not take a dispatch channel; the runtime queries playtest"
        )
    if "wrangler_env:" in text or "github.event.inputs.wrangler_env" in text:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must infer wrangler env from PLAYTEST_FEEDBACK_ENDPOINT"
        )
    headless_path = root / ".github/workflows/playtests-headless.yml"
    if not headless_path.exists():
        issues.append("Missing playtests-headless workflow")
    else:
        headless = _active_yaml_text(headless_path.read_text(encoding="utf-8"))
        push_paths = _yaml_mapping_block(headless, "  push:")
        if '      - "export_presets.cfg"' not in push_paths:
            issues.append(
                "playtests-headless.yml must include export_presets.cfg in push paths"
            )
        if '      - "services/feedback-relay/**"' not in push_paths:
            issues.append(
                "playtests-headless.yml must include services/feedback-relay/** in push paths"
            )
    if "GITHUB_PRIVATE_KEY" in text:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must not receive the GitHub App private key"
        )
    for leaked in (
        "echo \"$PLAYTEST_FEEDBACK_ADMIN_TOKEN\"",
        "echo $PLAYTEST_FEEDBACK_ADMIN_TOKEN",
    ):
        if leaked in text:
            issues.append(
                f"{PLAYTEST_RELEASE_WORKFLOW} must not print credential {leaked}"
            )
    if _yaml_mapping_block(text, "permissions:") != [
        "permissions:",
        "  contents: write",
        "  actions: read",
    ]:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} workflow permissions must be contents: write and actions: read"
        )
    workflow_keys = [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line and not line[0].isspace() and re.match(r"^[A-Za-z0-9_-]+:", line)
    ]
    if workflow_keys != ["name", "on", "permissions", "concurrency", "env", "jobs"]:
        issues.append(
            f"{PLAYTEST_RELEASE_WORKFLOW} must contain only its contracted workflow keys"
        )
    return issues


def public_release_workflow_issues(root: Path) -> list[str]:
    """Pin the tokenless public Latest Release: v* tags, no playtest secrets."""
    path = root / PUBLIC_RELEASE_WORKFLOW
    if not path.exists():
        return [f"Missing public release workflow: {PUBLIC_RELEASE_WORKFLOW}"]
    raw = path.read_text(encoding="utf-8")
    text = _active_yaml_text(raw)
    issues: list[str] = []
    required = (
        "name: public-release",
        "  workflow_dispatch:",
        '      - "v*"',
        "  GODOT_VERSION: 4.6.1-stable",
        "  CHANNEL: public",
        'python3 tools/publish_update.py --channel "${CHANNEL}" --embed-public --feedback-endpoint "${ALPHA_FEEDBACK_ENDPOINT}"',
        "ALPHA_FEEDBACK_ENDPOINT: ${{ vars.ALPHA_FEEDBACK_ENDPOINT || 'https://poke-wilds-feedback-relay.drake-t.workers.dev' }}",
        "Resolve a v* tag on this SHA",
        "gh run list --workflow playtests-headless",
        'select(.event != "pull_request")',
        "waiting for playtests-headless",
        "refusing unvalidated public publish",
        "gh release create",
        "gh release upload",
        "gh release view",
        "--clobber",
        "stage_github_release_assets",
        "PokeWilds-linux.x86_64",
        "PokeWilds-windows.exe",
        "PokeWilds-macos.zip",
        "Godot_v${GODOT_VERSION}_export_templates.tpz",
        "export_templates/4.6.1.stable",
        "GODOT_BIN=\"$HOME/godot-bin/godot\"",
        "actions/checkout@11d5960a326750d5838078e36cf38b85af677262",
        "actions/setup-python@a26af69be951a213d495a4c3e4e4022e16d87065",
        "actions/cache@0057852bfaa89a56745cba8c7296529d2fc39830",
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
        "receipt must not mention invite tokens",
        "missing local receipt; public attach refuses a latest lookup",
        "public-release requires a v* tag on this SHA",
    )
    for fragment in required:
        if fragment not in text:
            issues.append(
                f"{PUBLIC_RELEASE_WORKFLOW} is missing release contract: {fragment}"
            )
    forbidden = (
        "environment: playtest-release",
        "PLAYTEST_COHORT_INVITE_TOKEN",
        "PLAYTEST_FEEDBACK_ADMIN_TOKEN",
        "PLAYTEST_FEEDBACK_ENDPOINT",
        "CLOUDFLARE_API_TOKEN",
        "CLOUDFLARE_ACCOUNT_ID",
        "secrets.",
        "fetch_latest",
        "stage_github_release_from_latest",
        "--require-cohort",
        "--prerelease",
        "feedback-relay-deploy",
    )
    for fragment in forbidden:
        if fragment in raw:
            issues.append(
                f"{PUBLIC_RELEASE_WORKFLOW} must not mention {fragment}"
            )
    if _yaml_mapping_block(text, "permissions:") != [
        "permissions:",
        "  contents: write",
        "  actions: read",
    ]:
        issues.append(
            f"{PUBLIC_RELEASE_WORKFLOW} workflow permissions must be contents: write and actions: read"
        )
    workflow_keys = [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line and not line[0].isspace() and re.match(r"^[A-Za-z0-9_-]+:", line)
    ]
    if workflow_keys != ["name", "on", "permissions", "concurrency", "env", "jobs"]:
        issues.append(
            f"{PUBLIC_RELEASE_WORKFLOW} must contain only its contracted workflow keys"
        )
    return issues


def playtest_feedback_enqueue_workflow_issues(root: Path) -> list[str]:
    """Pin the playtest-feedback -> Cursor Automation enqueue path."""
    path = root / PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW
    if not path.exists():
        return [f"Missing playtest feedback enqueue workflow: {PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW}"]
    raw = path.read_text(encoding="utf-8")
    text = _active_yaml_text(raw)
    issues: list[str] = []
    required = (
        "name: enqueue-playtest-feedback",
        "    types: [labeled]",
        "github.event.label.name == 'playtest-feedback'",
        "github.event.issue.pull_request == null",
        "CURSOR_AUTOMATION_API_KEY",
        "https://api2.cursor.sh/automations/webhook/",
        '"issue_url"',
        '"context"',
        "webhook failed",
        "Authorization",
        "Bearer ",
        "missing CURSOR_AUTOMATION_API_KEY",
        "cancel-in-progress: false",
    )
    for fragment in required:
        if fragment not in text:
            issues.append(
                f"{PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW} is missing enqueue contract: {fragment}"
            )
    forbidden = (
        "PLAYTEST_FEEDBACK_ADMIN_TOKEN",
        "PLAYTEST_COHORT_INVITE_TOKEN",
        "github.event.issue.body",
        "echo \"$WEBHOOK_KEY\"",
        "echo $WEBHOOK_KEY",
    )
    for fragment in forbidden:
        if fragment in raw:
            issues.append(
                f"{PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW} must not mention {fragment}"
            )
    if _yaml_mapping_block(text, "permissions:") != [
        "permissions:",
        "  contents: read",
    ]:
        issues.append(
            f"{PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW} workflow permissions must be exactly contents: read"
        )
    workflow_keys = [
        line.split(":", 1)[0]
        for line in text.splitlines()
        if line and not line[0].isspace() and re.match(r"^[A-Za-z0-9_-]+:", line)
    ]
    if workflow_keys != ["name", "on", "permissions", "concurrency", "jobs"]:
        issues.append(
            f"{PLAYTEST_FEEDBACK_ENQUEUE_WORKFLOW} must contain only its contracted workflow keys"
        )
    return issues


def licensing_posture_issues(root: Path) -> list[str]:
    """Pin the owner licensing decision: AGPL only on original work."""
    issues: list[str] = []
    licensing_path = root / "LICENSING.md"
    third_party_path = root / "THIRD_PARTY.md"
    license_path = root / "LICENSE"
    if not licensing_path.exists():
        return ["Missing LICENSING.md"]
    text = licensing_path.read_text(encoding="utf-8")
    required = (
        "AGPL-3.0-or-later",
        "does **not** purport to relicense",
        "https://github.com/SheerSt/pokewilds",
        "unofficial, fan-made project",
        "Nintendo, Game Freak, Creatures Inc., and The Pokémon Company",
        "The GNU AGPL applies only to material this project's copyright holders have the legal authority to license",
        "[`THIRD_PARTY.md`](THIRD_PARTY.md)",
        "[`LICENSE`](LICENSE)",
    )
    for fragment in required:
        if fragment not in text:
            issues.append(f"LICENSING.md is missing posture contract: {fragment}")
    if not third_party_path.exists():
        issues.append("Missing THIRD_PARTY.md")
    else:
        third_party = third_party_path.read_text(encoding="utf-8")
        if "LICENSING.md" not in third_party:
            issues.append("THIRD_PARTY.md must point at LICENSING.md")
        if "2e1ad7126e57bd293b5610def7d9dd04e0c555f1" not in third_party:
            issues.append("THIRD_PARTY.md must keep the vendored upstream commit pin")
    if not license_path.exists():
        issues.append("Missing LICENSE")
    else:
        license_head = license_path.read_text(encoding="utf-8")[:240]
        if "GNU AFFERO GENERAL PUBLIC LICENSE" not in license_head:
            issues.append("LICENSE must remain the GNU AGPL text")
    return issues


def player_readme_issues(root: Path) -> list[str]:
    """Pin the player storefront README and the agent-map rewire."""
    readme_path = root / "README.md"
    if not readme_path.exists():
        return ["Missing README.md"]
    text = readme_path.read_text(encoding="utf-8")
    issues: list[str] = []
    required = (
        "https://github.com/ThomsenDrake/poke-wilds-gd/releases/latest",
        "PokeWilds-windows.exe",
        "PokeWilds-macos.zip",
        "PokeWilds-linux.x86_64",
        "chmod +x PokeWilds-linux.x86_64",
        "Control-click",
        "Source code",
        "no gyms",
        "WASD",
        "`Z`",
        "`X`",
        "`Enter`",
        "`C`",
        "SheerSt",
        "unofficial",
        "Nintendo",
        "Game Freak",
        "many bugs",
        "Heart Tower",
        "docs/generated/showcase/08_biome_vista.png",
        "docs/generated/showcase/03_ruins_exterior.png",
        "docs/generated/showcase/07_pen_eggs.png",
        "Explore",
        "harvest",
        "build",
        "camp",
        "craft",
        "rest",
        "fish",
        "breed",
    )
    for fragment in required:
        if fragment not in text:
            issues.append(f"README.md is missing player-page contract: {fragment}")
    forbidden = (
        "`F`",
        "playtest",
        "invite",
        "reporting",
        "verify_all",
        "Start Here",
        "CONTROLS.md",
        "scripts/app",
        "playtest-",
        "05_heart_tower",
    )
    lowered = text.lower()
    for fragment in forbidden:
        if fragment.lower() in lowered:
            issues.append(f"README.md must not mention {fragment}")
    if re.search(r"github.com/ThomsenDrake/poke-wilds-gd/releases(?!/latest)", text):
        issues.append("README.md must not link /releases; Latest only")
    if not re.search(r"!\[[^\]]+\]\(", text):
        issues.append("README.md showcase images must have nonempty alt text")
    agents_path = root / "AGENTS.md"
    if not agents_path.exists():
        issues.append("Missing AGENTS.md")
        return issues
    agents_text = agents_path.read_text(encoding="utf-8")
    if "Repo overview: [README.md](README.md)" in agents_text:
        issues.append("AGENTS.md must not list README.md as repo overview")
    if "STRATEGY.md" not in agents_text:
        issues.append("AGENTS.md must point at STRATEGY.md")
    if "docs/product-specs/" not in agents_text:
        issues.append("AGENTS.md must point at docs/product-specs/")
    if "docs/plans/" not in agents_text:
        issues.append("AGENTS.md must point at docs/plans/")
    if "docs/exec-plans/" not in agents_text:
        issues.append("AGENTS.md must point at docs/exec-plans/")
    return issues


CE_UNIFIED_PLAN_CONTRACT = "ce-unified-plan/v1"
CE_UNIFIED_PLAN_FIELDS = ("artifact_contract", "artifact_readiness", "execution")


def _yaml_frontmatter(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        return {}
    fields: dict[str, str] = {}
    for line in text.splitlines()[1:]:
        if line.strip() == "---":
            break
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip()
    return fields


def _is_ce_unified_plan(path: Path, rel: str) -> bool:
    return rel.startswith("docs/plans/") and (
        _yaml_frontmatter(path).get("artifact_contract") == CE_UNIFIED_PLAN_CONTRACT
    )


def ce_unified_plan_issues(root: Path) -> list[str]:
    """Validate CE unified plans. docs/plans/ is not a metadata-free dump."""
    plans_root = root / "docs" / "plans"
    if not plans_root.is_dir():
        return []
    issues: list[str] = []
    for path in sorted(plans_root.rglob("*.md")):
        rel = relative_path(path, root)
        fields = _yaml_frontmatter(path)
        if fields.get("artifact_contract") != CE_UNIFIED_PLAN_CONTRACT:
            issues.append(
                f"{rel} must declare artifact_contract: {CE_UNIFIED_PLAN_CONTRACT}; "
                "repo Status metadata belongs in docs/exec-plans/"
            )
            continue
        missing = [field for field in CE_UNIFIED_PLAN_FIELDS if not fields.get(field)]
        if missing:
            issues.append(f"{rel} is missing CE plan fields: {', '.join(missing)}")
        for target in internal_links(path):
            if not resolve_link(path, target, root).exists():
                issues.append(f"Broken internal link in {rel}: {target}")
    return issues


def _is_battle_shot(stem: str) -> bool:
    """Shot naming convention is NN_name; battle shots are pinned to 09-12."""
    digits = ""
    for ch in stem:
        if ch.isdigit():
            digits += ch
        else:
            break
    return bool(digits) and 9 <= int(digits) <= 12


def region_coverage_issues(root: Path) -> list[str]:
    """Every committed baseline PNG must have a well-formed sibling sidecar with
    region entries (incl. canary_rect); battle shots (09-12) need a non-empty
    canary_rect and non-empty labels.

    Enforcement is progressive: the full "every baseline has a sidecar" rule only
    arms once the baseline dir contains at least one sidecar. That keeps the
    pre-feature tree (baselines committed before the sidecar writer +
    visual_sweep_update regeneration landed) from being a false red, while a
    PARTIAL sidecar set -- the real desync this guard exists to catch -- fails
    immediately.
    """
    baseline_dir = root / BASELINE_DIR
    if not baseline_dir.is_dir():
        return []
    baselines = sorted(baseline_dir.glob("*.png"))
    if not baselines:
        return []
    have_any_sidecar = any(baseline_dir.glob("*.png" + SIDECAR_SUFFIX))
    issues: list[str] = []
    for png in baselines:
        sidecar_name = png.name + SIDECAR_SUFFIX
        sidecar_path = baseline_dir / sidecar_name
        if not sidecar_path.exists():
            if have_any_sidecar:
                issues.append(
                    f"Baseline {png.name} has no sibling {sidecar_name} (sidecars are "
                    "partially committed — run visual_sweep_update to regenerate)")
            continue
        try:
            data = json.loads(sidecar_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(f"Baseline sidecar {sidecar_name} is unreadable: {exc}")
            continue
        if not isinstance(data, dict):
            issues.append(f"Baseline sidecar {sidecar_name} is not a JSON object")
            continue
        for key in ("expected_regions", "canary_rect"):
            if key not in data:
                issues.append(f"Baseline sidecar {sidecar_name} is missing region key `{key}`")
        if _is_battle_shot(png.stem):
            canary = data.get("canary_rect")
            if not (isinstance(canary, list) and len(canary) == 4 and any(canary)):
                issues.append(f"Battle baseline sidecar {sidecar_name} must have a non-empty canary_rect")
            labels = data.get("labels")
            if not (isinstance(labels, list) and labels):
                issues.append(f"Battle baseline sidecar {sidecar_name} must have non-empty labels")
    return issues


def _check_import(tool_name: str, top: str, local_modules: set[str], issues: list[str]) -> None:
    if top in THIRD_PARTY_EXEMPTIONS:
        return
    if top in local_modules:
        # HARDENING: the local-sibling whitelist above would otherwise let a
        # core tool write `import vision_metrics` and smuggle the scikit-image
        # extra into the core path. A non-exempt core tool importing an exempt
        # optional tool's stem is therefore an issue, making the file-scoped
        # exemption auditable and leak-proof.
        if top + ".py" in OPTIONAL_TOOL_EXEMPTIONS and tool_name not in OPTIONAL_TOOL_EXEMPTIONS:
            issues.append(
                f"Core tool {tool_name} imports optional extra tool `{top}` (extras must not leak into core tools)")
        return
    if top not in sys.stdlib_module_names:
        issues.append(
            f"Core tool {tool_name} imports third-party module `{top}` (core tools are stdlib-only)")


def core_tools_stdlib_issues(root: Path) -> list[str]:
    """Core tools must be stdlib-only (no third-party imports). Local sibling
    tools (imported via importlib or a bare `from x import`) are whitelisted by
    filename; every other top-level module must be in sys.stdlib_module_names.
    Tools named in OPTIONAL_TOOL_EXEMPTIONS are the documented optional extras
    and are skipped entirely — their third-party imports are their own."""
    tools_dir = root / CORE_TOOLS_DIR
    if not tools_dir.is_dir():
        return []
    local_modules = {path.stem for path in tools_dir.glob("*.py")}
    issues: list[str] = []
    for tool in sorted(tools_dir.glob("*.py")):
        if tool.name in OPTIONAL_TOOL_EXEMPTIONS:
            continue  # documented optional extra (pyproject vision = [scikit-image])
        try:
            tree = ast.parse(tool.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            issues.append(f"Core tool {tool.name} is unparseable: {exc}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    _check_import(tool.name, alias.name.split(".")[0], local_modules, issues)
            elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
                _check_import(tool.name, node.module.split(".")[0], local_modules, issues)
    return issues


def _load_tool(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {name} from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Fixed 4-pixel RGBA fixture: p0 red +100, p1 red +5, p2 red+blue +200 (two
# channels on ONE pixel, so the index SET must count it once), p3 unchanged.
_SYNC_BUF_A = bytes([10, 10, 10, 255, 50, 50, 50, 255, 20, 20, 20, 255, 5, 5, 5, 255])
_SYNC_BUF_B = bytes([110, 10, 10, 255, 55, 50, 50, 255, 220, 20, 220, 255, 5, 5, 5, 255])
# Tolerance -> expected changed-pixel count for the fixture above.
_SYNC_EXPECTED = {0: 3, 1: 3, 8: 2, 255: 0}


def region_diff_backstop_sync_issues(root: Path) -> list[str]:
    """Pin the region diff's verbatim changed-pixel builder to visual_diff's
    untouched original. `visual_region_diff.changed_pixel_set` is a line-for-line
    copy of `visual_diff.changed_pixel_count` (returning the index SET instead of
    its length); nothing else ties the two together, so a future change to
    visual_diff's per-channel/tolerance semantics would make the recomputed
    global backstop silently disagree with the in-engine number. Run both on a
    fixed fixture and assert len(set) == count at every tolerance the gate uses.
    """
    tools_dir = root / CORE_TOOLS_DIR
    visual_diff_path = tools_dir / "visual_diff.py"
    region_diff_path = tools_dir / "visual_region_diff.py"
    if not visual_diff_path.exists() or not region_diff_path.exists():
        return []
    try:
        visual_diff = _load_tool("visual_diff", visual_diff_path)
        region_diff = _load_tool("visual_region_diff", region_diff_path)
    except Exception as exc:  # a load failure is a contract failure, not a skip
        return [f"cannot load the diff tools for the backstop sync check: {exc}"]
    issues: list[str] = []
    for tolerance, expected in _SYNC_EXPECTED.items():
        count = visual_diff.changed_pixel_count(_SYNC_BUF_A, _SYNC_BUF_B, tolerance)
        set_size = len(region_diff.changed_pixel_set(_SYNC_BUF_A, _SYNC_BUF_B, tolerance))
        if count != expected:
            issues.append(
                f"visual_diff.changed_pixel_count fixture drift at tolerance {tolerance}: "
                f"got {count}, expected {expected} (fixture no longer exercises the builder)")
        if set_size != count:
            issues.append(
                f"region diff backstop desync at tolerance {tolerance}: "
                f"len(changed_pixel_set) == {set_size} but changed_pixel_count == {count}")
    return issues


def documentation_findings(root: Path) -> tuple[list[str], list[str]]:
    """Return blocking documentation issues and overdue-review advisories separately."""
    issues: list[str] = []
    overdue_reviews: list[str] = []
    for path in docs_markdown(root):
        rel = relative_path(path, root)
        if _is_ce_unified_plan(path, rel):
            continue
        metadata = parse_metadata(path)
        missing_fields = [field for field in METADATA_FIELDS if field not in metadata]
        if missing_fields:
            issues.append(f"Doc metadata missing for {rel}: {', '.join(missing_fields)}")
            continue
        try:
            if metadata_due(metadata):
                overdue_reviews.append(f"Doc review overdue: {rel}")
        except (ValueError, OverflowError) as exc:
            issues.append(f"Doc metadata is invalid for {rel}: {exc}")
        for source in source_paths_from_metadata(metadata):
            staged = BUILD_STAGED_SOURCE_MARKER.match(source)
            if staged:
                staged_path = staged.group(1).strip()
                if (root / staged_path).exists():
                    issues.append(f"Doc {rel} carries a stale build-phase marker for an existing source path: {staged_path}")
                continue
            # Runtime and gitignored run output paths are not present in fresh CI.
            if source.startswith("user://") or source.startswith(".godot-smoke/"):
                continue
            if not (root / source).exists():
                issues.append(f"Doc {rel} references a missing source path: {source}")
        for target in internal_links(path):
            if not resolve_link(path, target, root).exists():
                issues.append(f"Broken internal link in {rel}: {target}")
    return issues, overdue_reviews


def run(root: Path | None = None, *, overdue_reviews: list[str] | None = None) -> list[str]:
    root = root or Path(__file__).resolve().parents[1]
    issues: list[str] = []

    for rel in REQUIRED_DOC_DIRS:
        if not (root / rel).is_dir():
            issues.append(f"Missing required docs directory: {rel}")

    for rel in REQUIRED_DOC_FILES:
        if not (root / rel).exists():
            issues.append(f"Missing required repo artifact: {rel}")

    agents_path = root / "AGENTS.md"
    if agents_path.exists():
        line_count = len(agents_path.read_text(encoding="utf-8").splitlines())
        if line_count > 120:
            issues.append(f"AGENTS.md is too long ({line_count} lines); keep it under 120 lines.")

    registry = load_registry(root)
    covered_paths = registry_paths(registry)
    documented_events = trace_event_docs(root)
    code_text = trace_literals(root)

    for subsystem in registry:
        name = subsystem.get("name", "<unnamed>")
        for key in (
            "layer",
            "code_paths",
            "scene_paths",
            "spec_doc",
            "validation_commands",
            "required_trace_events",
            "quality_bucket",
        ):
            if key not in subsystem:
                issues.append(f"Subsystem `{name}` is missing required key `{key}`.")
        layer = str(subsystem.get("layer", ""))
        if layer and layer not in {"app", "runtime", "domain", "data", "ui", "core"}:
            issues.append(f"Subsystem `{name}` declares unknown layer `{layer}`.")
        for rel in list(subsystem.get("code_paths", [])) + list(subsystem.get("scene_paths", [])):
            if not (root / rel).exists():
                issues.append(f"Subsystem `{name}` references a missing path: {rel}")
        spec_doc = subsystem.get("spec_doc")
        if spec_doc and not (root / str(spec_doc)).exists():
            issues.append(f"Subsystem `{name}` references a missing spec doc: {spec_doc}")
        if not subsystem.get("validation_commands"):
            issues.append(f"Subsystem `{name}` must declare at least one validation command.")
        for event_name in subsystem.get("required_trace_events", []):
            if event_name not in documented_events:
                issues.append(f"Required trace event `{event_name}` for `{name}` is missing from docs/references/trace-events.md.")
            if f'"{event_name}"' not in code_text and f"'{event_name}'" not in code_text:
                issues.append(f"Required trace event `{event_name}` for `{name}` does not appear in runtime code.")

    for path in code_and_scene_files(root):
        rel = relative_path(path, root)
        if derive_layer(rel) is None:
            issues.append(f"File is outside the allowed layer layout: {rel}")
        if rel not in covered_paths:
            issues.append(f"Registry coverage is missing for: {rel}")

    doc_issues, doc_overdue = documentation_findings(root)
    issues.extend(doc_issues)
    if overdue_reviews is not None:
        overdue_reviews.extend(doc_overdue)

    issues.extend(report_stamp_issues(root))
    issues.extend(region_coverage_issues(root))
    issues.extend(core_tools_stdlib_issues(root))
    issues.extend(pokeapi_ci_cache_issues(root))
    issues.extend(pr_gate_always_reports_issues(root))
    issues.extend(feedback_relay_deploy_issues(root))
    issues.extend(playtest_release_workflow_issues(root))
    issues.extend(public_release_workflow_issues(root))
    issues.extend(playtest_feedback_enqueue_workflow_issues(root))
    issues.extend(player_readme_issues(root))
    issues.extend(licensing_posture_issues(root))
    issues.extend(ce_unified_plan_issues(root))
    issues.extend(region_diff_backstop_sync_issues(root))
    issues.extend(art_anchor_issues(root))
    issues.extend(rubric_question_inventory_issues(root))
    issues.extend(miss_postmortem_issues(root))
    issues.extend(sim_rng_setup_issues(root))
    issues.extend(world_depth_rng_issues(root))
    issues.extend(craft_state_pin_issues(root))
    issues.extend(input_gate_world_pin_issues(root))
    issues.extend(world_consistency_audit_pin_issues(root))
    issues.extend(godot_script_uid_issues(root))
    issues.extend(shot_numbering_issues(root))
    issues.extend(agent_surface_issues(root))
    issues.extend(adapter_authority_gate_issues(root))
    issues.extend(command_code_reviewer_issues(root))
    issues.extend(reviewer_cmd_error_detail_issues(root))
    issues.extend(cloud_env_display_issues(root))
    issues.extend(install_cmd_path_issues(root))

    return issues


AGENT_SURFACE_REL = "docs/registry/agent-surface.toml"
# Key-name convention coupling the manifest to the gate: a string value under a
# key ending in _path/_dir/_doc (plus the DAP `scene`) is a repo reference that
# must exist — EXCEPT user:// (the runtime user dir) and .godot-smoke/
# (gitignored run output), which are documented non-repo locations. res:// maps
# to the repo root. Any key named `port` must be an integer in 1..65535.
AGENT_SURFACE_PATH_SUFFIXES = ("_path", "_dir", "_doc")
AGENT_SURFACE_REQUIRED_SECTIONS = (
    "protocols", "scenario_cli", "traces", "visual_baselines",
    "determinism", "golden_save", "preflight", "errors",
)


def _agent_surface_leaves(node: object, prefix: str = "") -> list[tuple[str, object]]:
    """Flatten a parsed TOML table into (dotted_key, leaf_value) pairs."""
    leaves: list[tuple[str, object]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            leaves.extend(_agent_surface_leaves(value, f"{prefix}{key}."))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            leaves.extend(_agent_surface_leaves(value, f"{prefix}{index}."))
    else:
        leaves.append((prefix.rstrip("."), node))
    return leaves


def agent_surface_issues(root: Path) -> list[str]:
    """Validate the agent-surface manifest (docs/registry/agent-surface.toml):
    schema_version is an int, the required sections are present, every `port`
    is a valid integer port, and every repo reference resolves to an existing
    path. An ABSENT manifest returns [] (progressive arming, mirrors
    art_anchor_issues); a present-but-unparseable one is RED
    (refuse-on-unreadable, mirrors _load_miss_ledger)."""
    path = root / AGENT_SURFACE_REL
    if not path.exists():
        return []
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        return [f"{AGENT_SURFACE_REL} is present but unreadable "
                f"(refuse-on-unreadable): {exc}"]
    if not isinstance(data, dict):
        return [f"{AGENT_SURFACE_REL} is not a TOML table"]
    issues: list[str] = []
    if not isinstance(data.get("schema_version"), int) or isinstance(data.get("schema_version"), bool):
        issues.append(f"{AGENT_SURFACE_REL}: schema_version must be an integer")
    for section in AGENT_SURFACE_REQUIRED_SECTIONS:
        if section not in data:
            issues.append(f"{AGENT_SURFACE_REL}: missing required section [{section}]")
    for key, value in _agent_surface_leaves(data):
        leaf = key.rsplit(".", 1)[-1]
        if leaf == "port":
            if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 65535:
                issues.append(f"{AGENT_SURFACE_REL}: `{key}` must be an integer port "
                              f"in 1..65535 (got {value!r})")
            continue
        if not isinstance(value, str):
            continue
        if leaf != "scene" and not leaf.endswith(AGENT_SURFACE_PATH_SUFFIXES):
            continue
        if value.startswith("user://") or value.startswith(".godot-smoke/"):
            continue  # runtime user dir / gitignored run output: never repo-local
        rel = value.removeprefix("res://")
        if not (root / rel).exists():
            issues.append(f"{AGENT_SURFACE_REL}: `{key}` references a missing repo "
                          f"path: {value}")
    return issues


def art_anchor_issues(root: Path) -> list[str]:
    """Source-art anchor RED gate (docs/registry/art-anchors.toml): schema
    violations + art_sha256 pin + recompute==stage_rect. Loaded from
    tools/check_art_anchors.py via the sanctioned importlib pattern so the
    geometry/derivation stays single-sourced in tools/art_geometry.py. An absent
    registry returns [] (the rule arms once the file exists, mirroring
    region_coverage_issues' progressive arming)."""
    tool_path = Path(__file__).resolve().with_name("check_art_anchors.py")
    if not tool_path.exists():
        return []
    checker = _load_tool("check_art_anchors", tool_path)
    return checker.art_anchor_issues(root)


def rubric_question_inventory_issues(root: Path) -> list[str]:
    """RED backstop pinning the rubric question inventory (docs/references/
    vision-review-rubric.md) that the Lane-4 rubric-coverage ledger is built on:
    a rubric edit cannot silently empty a shot-group's question list or rotate a
    question id out of its answerer mapping. Delegates to the domain logic in
    tools/vision_review.py (the sanctioned importlib pattern; the parser +
    EXPECTED_QUESTION_COUNTS pin + QUESTION_ANSWERERS fingerprints stay single-
    sourced there). Distinct from the coverage GAP (unanswered questions), which is
    advisory and never red."""
    tool_path = Path(__file__).resolve().with_name("vision_review.py")
    rubric_path = root / "docs" / "references" / "vision-review-rubric.md"
    if not tool_path.exists() or not rubric_path.exists():
        return []
    try:
        vision_review = _load_tool("vision_review", tool_path)
        rubric_text = rubric_path.read_text(encoding="utf-8")
    except (OSError, RuntimeError):
        return []
    return vision_review.rubric_inventory_issues(rubric_text)


MISS_LEDGER_REL = "docs/generated/miss-postmortems.json"
ART_ANCHORS_REL = "docs/registry/art-anchors.toml"


def _load_miss_ledger(root: Path) -> tuple[list | None, list[str]]:
    """Parse the miss-postmortem ledger with REFUSE-ON-UNREADABLE semantics
    (mirrors graduation_ledger's LedgerUnreadable): a present-but-corrupt
    ledger is a HARD error, never reset to empty — tracked evidence survives.
    An ABSENT ledger returns (None, []) so the rule arms progressively once the
    file lands (mirrors region_coverage_issues' have_any_sidecar)."""
    ledger_path = root / MISS_LEDGER_REL
    if not ledger_path.exists():
        return None, []
    try:
        data = json.loads(ledger_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, [f"{MISS_LEDGER_REL} is present but unreadable "
                      f"(refuse-on-unreadable; never reset to empty): {exc}"]
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return None, [f"{MISS_LEDGER_REL} is corrupt: expected a JSON object with an "
                      "`entries` list (refuse-on-unreadable; never reset to empty)"]
    return data["entries"], []


def _mechanism_targets(text: str) -> tuple[list[str], list[str]]:
    """Resolution targets named by a mechanism_added string: repo-relative file
    paths (contain '/', final segment has an extension) and art-anchor ids
    (bare lowercase `scene/name` slugs, no extension). res:// URLs name
    vendored source ART bytes (policed by the art_sha256 pin), not repo artifacts."""
    paths: list[str] = []
    anchor_ids: list[str] = []
    for token in re.findall(r"[A-Za-z0-9_./-]+", text):
        if "/" not in token or token.startswith("//"):
            continue  # "//…" is the tail of a res:// URL, not a repo path
        if "." in token.rsplit("/", 1)[-1]:
            if ("res://" + token) not in text and ("res://" + token.lstrip("/")) not in text:
                paths.append(token)
        elif re.fullmatch(r"[a-z][a-z0-9_]*/[a-z][a-z0-9_]*", token):
            anchor_ids.append(token)
    return paths, anchor_ids


def miss_postmortem_issues(root: Path) -> list[str]:
    """The BOTH-DIRECTIONS backstop claimed by docs/references/miss-postmortem-
    protocol.md § Enforcement and RELIABILITY.md § Miss-postmortem protocol:

      - every recorded mechanism_added MUST resolve to a landed check — each
        named repo path exists and each named art-anchor id is in the registry;
        a claimed-but-missing mechanism is RED;
      - every EXECUTED plant's revert_proof MUST hold — the plant scope's
        recorded revert sha256 pins still match the tree; an un-reverted (or
        later re-perturbed) plant scope is RED, like a broken internal link.
        The pins are recorded at the byte-identical revert, so the check is
        position-independent: it holds mid-slice (uncommitted) exactly as
        post-commit, where a live `git status` would false-red on unrelated
        in-flight edits to the scope files.

    Refuse-on-unreadable applies (a corrupt ledger is RED, never emptied).
    Incomplete entries are ADVISORY (miss_postmortem_advisories), never a wave
    of false reds — the house progressive-arming style."""
    entries, hard = _load_miss_ledger(root)
    if entries is None:
        return hard
    issues: list[str] = []
    # Art-anchor ids for the registry half of mechanism resolution; the rule
    # arms once the registry exists (a mechanism that names ids without the
    # registry is caught by the missing-path rule on the registry file itself).
    registry_ids: set[str] | None = None
    if (root / ART_ANCHORS_REL).exists():
        try:
            geometry = _load_tool("art_geometry",
                                  Path(__file__).resolve().with_name("art_geometry.py"))
            registry_ids = {str(a.get("id")) for a in geometry.load_registry(root)
                            if isinstance(a, dict)}
        except Exception as exc:  # a load failure is a contract failure, not a skip
            issues.append(f"miss-postmortem backstop cannot load {ART_ANCHORS_REL}: {exc}")
    for entry in entries:
        if not isinstance(entry, dict):
            issues.append(f"{MISS_LEDGER_REL}: an entry is not a JSON object")
            continue
        mid = entry.get("id") or "<no-id>"
        mechanism = entry.get("mechanism_added")
        if isinstance(mechanism, str) and mechanism.strip():
            paths, anchor_ids = _mechanism_targets(mechanism)
            for rel in paths:
                if not (root / rel).exists():
                    issues.append(
                        f"miss-postmortem `{mid}`: mechanism_added names a missing artifact "
                        f"`{rel}` (claimed-but-missing mechanism is RED; land it or correct the entry)")
            if registry_ids is not None:
                for aid in anchor_ids:
                    if aid not in registry_ids:
                        issues.append(
                            f"miss-postmortem `{mid}`: mechanism_added names art-anchor `{aid}` "
                            f"absent from {ART_ANCHORS_REL} (claimed-but-missing mechanism is RED)")
        plant = entry.get("plant")
        if isinstance(plant, dict) and plant.get("executed") is True:
            scope = plant.get("revert_scope")
            if not (isinstance(scope, dict) and scope):
                continue  # advisory: executed without a verifiable scope
            for rel, pin in scope.items():
                target = root / str(rel)
                if not target.exists():
                    issues.append(
                        f"miss-postmortem `{mid}`: executed plant revert_proof broken — scope "
                        f"file `{rel}` is missing (un-reverted plant is RED; re-run the plant "
                        "and re-stamp the ledger)")
                    continue
                actual = hashlib.sha256(target.read_bytes()).hexdigest()
                if str(pin) != actual:
                    issues.append(
                        f"miss-postmortem `{mid}`: executed plant revert_proof broken — `{rel}` "
                        f"drifted from the byte-identical revert (pin {str(pin)[:12]}… vs tree "
                        f"{actual[:12]}…); the plant scope was re-perturbed (RED; re-run the "
                        "plant and re-stamp the ledger)")
    return issues


def miss_postmortem_advisories(root: Path | None = None) -> list[str]:
    """Counted incompleteness for the miss-postmortem ledger (never fails the
    gate; surfaced on stderr like the art-anchor advisories): an entry missing
    its silence enumeration or its mechanism, an executed plant without a
    verifiable revert_scope, or a plant never executed (the entry counts as
    open/incomplete). Advisory, matching the protocol's progressive arming."""
    root = root or Path(__file__).resolve().parents[1]
    entries, hard = _load_miss_ledger(root)
    if entries is None or hard:
        return []
    advisories: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        mid = entry.get("id") or "<no-id>"
        missing = [key for key in ("classes_silent", "mechanism_added") if not entry.get(key)]
        if missing:
            advisories.append(
                f"miss-postmortem `{mid}` is incomplete (advisory): missing {', '.join(missing)}")
        plant = entry.get("plant")
        if not isinstance(plant, dict):
            advisories.append(f"miss-postmortem `{mid}` is incomplete (advisory): no plant block")
        elif plant.get("executed") is True:
            if not (isinstance(plant.get("revert_scope"), dict) and plant.get("revert_scope")):
                advisories.append(
                    f"miss-postmortem `{mid}`: executed plant records no verifiable revert_scope "
                    "(advisory; record path→sha256 pins at the byte-identical revert so the "
                    "backstop can hold it)")
        else:
            advisories.append(
                f"miss-postmortem `{mid}`: plant not executed (advisory; the entry counts as "
                "open/incomplete, not closed)")
    return advisories


# House seeding convention (miss-postmortem miss-002): the determinism half is
# ADOPTED per scenario (seed_for_smoke pins the runtime RNG streams and resets
# Pokemon creation order), so a loud advisory holds the convention.
SEED_DRIVE_MARKERS = ("generate_wild_encounter(", "start_wild_battle(")
SEED_PIN_MARKERS = ("seed_for_smoke(", "_rng.seed")
_PASSED_EMIT_RE = re.compile(r'emit_trace\(\s*"([A-Za-z0-9_]+)_passed"')


def seed_convention_advisories(root: Path | None = None) -> list[str]:
    """Advisory scenario-authoring checklist (stderr, NEVER red — the house
    progressive-arming style): any scenario file that drives wild/battle inputs
    (generate_wild_encounter / start_wild_battle) and emits a <scenario>_passed
    trace must pin deterministic inputs first (seed_for_smoke, or direct _rng.seed
    assignment as visual_sweep.gd's BATTLE_RNG_SEED). A file that skips the pin
    gates its pass event on the per-process wall-clock randomize() — the exact
    nav_audit false-red class (miss-002). A violation can still flake, but never
    silently (the honest-reporting half makes every red reason-carrying); the
    advisory names the remaining seeding debt on every gate run until it is
    closed. Per-file granularity by design: the pin must sit in the file that
    drives the inputs (nav_audit.gd passes its check by delegation to the seeded
    nav_audit_battle.gd, which carries the pin itself)."""
    root = root or Path(__file__).resolve().parents[1]
    scripts_dir = root / "scripts"
    if not scripts_dir.is_dir():
        return []
    advisories: list[str] = []
    for path in sorted(scripts_dir.rglob("*.gd")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        passed = sorted({match.group(1) + "_passed" for match in _PASSED_EMIT_RE.finditer(text)})
        if not passed:
            continue  # not a pass-gating scenario file
        driven = sorted({marker.rstrip("(") for marker in SEED_DRIVE_MARKERS if marker in text})
        if not driven:
            continue  # draws no wild/battle inputs into this file
        if any(marker in text for marker in SEED_PIN_MARKERS):
            continue  # rng pinned (the seam or a direct assignment)
        advisories.append(
            f"{path.relative_to(root)} drives {', '.join(driven)} and emits "
            f"{', '.join(passed)} without pinning the runtime rng (seed_for_smoke "
            "or _rng.seed) before the pass-gating work — the nav_audit false-red "
            "class (miss-002): the pass event rides the per-process wall-clock "
            "seed (advisory, never red)")
    return advisories


def _sim_gd_files(root: Path) -> list[Path]:
    return sorted(root.glob("scripts/**/*_sim.gd"))


def sim_rng_setup_issues(root: Path) -> list[str]:
    """Static determinism rule codifying overworld_mons_sim.gd's NO-rng contract
    (overworld-pokemon.md § Determinism): a *_sim.gd step engine is a pure function
    of derived SplitMix hashes of (world_seed, cell, slot, step), so its setup
    signature must never receive a RandomNumberGenerator and the file must never
    construct one. A sim that takes/owns an rng can silently consume the shared
    wild-encounter stream and break the pinned scenarios + canary."""
    issues: list[str] = []
    for path in _sim_gd_files(root):
        rel = relative_path(path, root)
        text = path.read_text(encoding="utf-8")
        # (1) the setup signature must not take a RandomNumberGenerator parameter
        # ([^)]* spans multi-line signatures; a character class, not '.', so it
        # crosses newlines without DOTALL).
        for match in re.finditer(r"(?:static\s+)?func\s+setup\s*\(([^)]*)\)", text):
            params = match.group(1)
            if "RandomNumberGenerator" in params:
                issues.append(
                    f"{rel}: setup() takes a RandomNumberGenerator ({params.strip()}); "
                    "*_sim.gd step engines must be rng-free (derived hashes only)")
        # (2) the file must never construct its own rng.
        if re.search(r"RandomNumberGenerator\s*\.\s*new\s*\(", text):
            issues.append(
                f"{rel}: constructs RandomNumberGenerator.new(); *_sim.gd step "
                "engines must be rng-free (derived SplitMix hashes only)")
    return issues


def _world_depth_determinism_files(root: Path) -> list[Path]:
    """world-depth.md § Determinism scope: every domain module plus the
    world-depth runtime (landmark_runtime). The *_sim.gd glob above does not reach
    these files, so this list is the extension's coverage. (Infinite-world slice 1
    RETIRED world chaining — the former second runtime world_chain_runtime.gd is
    deleted with the chain predicates; the seamless plane derives everything from
    the ONE world seed.)"""
    files = list(root.glob("scripts/domain/**/*.gd"))
    # dungeon_runtime.gd joins the scope with the legendary-dungeon slice (the world-depth
    # runtime core: warps/resolver/seal/chamber — rng-free, the draws ride the shared _rng).
    for rel in ("scripts/runtime/landmark_runtime.gd", "scripts/runtime/dungeon_runtime.gd"):
        path = root / rel
        if path.exists():
            files.append(path)
    return sorted(set(files))


def world_depth_rng_issues(root: Path) -> list[str]:
    """Static determinism rule codifying world-depth.md § Determinism's NO-new-rng
    contract: the world seed + landmark/legendary anchors + chunk-hash scattering
    are PURE SplitMix hashes of (world_seed, coords), so scripts/domain/** + the
    world-depth runtime must never CONSTRUCT a RandomNumberGenerator (a
    construction — not a threaded parameter: pick_species_for/level_for_scope
    legitimately receive the shared _rng to consume it in the pinned order). The
    three legitimate owners (game_runtime, battle_runtime, player_avatar) live
    outside this scope, so the ban needs no allowlist. Extends
    sim_rng_setup_issues."""
    issues: list[str] = []
    for path in _world_depth_determinism_files(root):
        text = path.read_text(encoding="utf-8")
        if re.search(r"RandomNumberGenerator\s*\.\s*new\s*\(", text):
            issues.append(
                f"{relative_path(path, root)}: constructs RandomNumberGenerator.new(); "
                "world-depth domain + runtime are rng-free (pure SplitMix hashes of "
                "(world_seed, coords) — world-depth.md § Determinism)")
    return issues


CRAFT_STATE_REL = Path("scripts") / "app" / "visual_sweep_baselines.gd"
PIN_HELPER_REL = Path("scripts") / "app" / "visual_sweep_registry_support.gd"


def _gd_func_body(text: str, name: str) -> str | None:
    """Return the source of `func name(...)` through the next top-level func, or None."""
    match = re.search(rf"(?:static\s+)?func\s+{re.escape(name)}\s*\(", text)
    if match is None:
        return None
    rest = text[match.start():]
    nxt = re.search(r"\n(?:static\s+)?func\s+", rest[1:])
    return rest if nxt is None else rest[: nxt.start() + 1]


def craft_state_pin_issues(root: Path) -> list[str]:
    """S6b craft-path pin: craft_state must call pin_craft_world BEFORE
    find_walkable_spawn, and the helper must write session.world_seed. A boot
    leftover seed previously flaked encounter_config double-run cmp on
    biome_entered tiles while both scenario passes stayed green."""
    issues: list[str] = []
    craft = root / CRAFT_STATE_REL
    helper = root / PIN_HELPER_REL
    if not craft.exists():
        return [f"{CRAFT_STATE_REL} is missing"]
    if not helper.exists():
        return [f"{PIN_HELPER_REL} is missing"]
    craft_body = _gd_func_body(craft.read_text(encoding="utf-8"), "craft_state")
    if craft_body is None:
        return [f"{CRAFT_STATE_REL}: craft_state() is missing"]
    pin_at = craft_body.find("pin_craft_world")
    spawn_at = craft_body.find("find_walkable_spawn")
    if pin_at < 0:
        issues.append(
            f"{CRAFT_STATE_REL}: craft_state must call pin_craft_world before "
            "find_walkable_spawn (S6b craft-path pin)"
        )
    elif spawn_at < 0:
        issues.append(
            f"{CRAFT_STATE_REL}: craft_state must call find_walkable_spawn after "
            "pin_craft_world (S6b craft-path pin)"
        )
    elif pin_at > spawn_at:
        issues.append(
            f"{CRAFT_STATE_REL}: pin_craft_world must precede find_walkable_spawn "
            "in craft_state (S6b craft-path pin)"
        )
    helper_text = helper.read_text(encoding="utf-8")
    helper_body = _gd_func_body(helper_text, "pin_craft_world")
    if helper_body is None:
        issues.append(f"{PIN_HELPER_REL}: pin_craft_world() is missing")
    elif "session.world_seed" not in helper_body:
        issues.append(
            f"{PIN_HELPER_REL}: pin_craft_world must write session.world_seed "
            "(landmark resolver reads the session, not generator setup)"
        )
    return issues


INPUT_GATE_SCENARIO_REL = Path("scripts") / "app" / "input_gate_scenario.gd"
INPUT_GATE_MENU_REL = Path("scripts") / "app" / "input_gate_menu_checks.gd"


def input_gate_world_pin_issues(root: Path) -> list[str]:
    """input_gate part E site scan must pin a world, then search it.

    seed_for_smoke alone left the boot wall-clock world in place, so
    `_find_cut_tile` sometimes found no cut-gated tile within its rings
    (2026-08-24 main red on fe09a973). new_game + view rebuild + avatar
    resync make the scan a function of SEED. MAX is the not-found sentinel
    because (0,0) is a real tile.
    """
    issues: list[str] = []
    scenario = root / INPUT_GATE_SCENARIO_REL
    menu = root / INPUT_GATE_MENU_REL
    if not scenario.exists():
        return [f"{INPUT_GATE_SCENARIO_REL} is missing"]
    if not menu.exists():
        return [f"{INPUT_GATE_MENU_REL} is missing"]
    run_body = _gd_func_body(scenario.read_text(encoding="utf-8"), "run")
    if run_body is None:
        return [f"{INPUT_GATE_SCENARIO_REL}: run() is missing"]
    seed_at = run_body.find("seed_for_smoke")
    new_at = run_body.find("new_game")
    rebuild_at = run_body.find("rebuild")
    resync_at = run_body.find("resync_player_tile")
    if seed_at < 0:
        issues.append(
            f"{INPUT_GATE_SCENARIO_REL}: run must call seed_for_smoke "
            "(input_gate world pin)"
        )
    elif new_at < 0 or new_at < seed_at:
        issues.append(
            f"{INPUT_GATE_SCENARIO_REL}: run must call new_game after "
            "seed_for_smoke (input_gate world pin)"
        )
    elif rebuild_at < 0 or rebuild_at < new_at:
        issues.append(
            f"{INPUT_GATE_SCENARIO_REL}: run must rebuild the view after "
            "new_game (input_gate world pin)"
        )
    elif resync_at < 0 or resync_at < rebuild_at:
        issues.append(
            f"{INPUT_GATE_SCENARIO_REL}: run must resync_player_tile after "
            "rebuild (input_gate world pin)"
        )
    find_body = _gd_func_body(menu.read_text(encoding="utf-8"), "_find_cut_tile")
    if find_body is None:
        issues.append(f"{INPUT_GATE_MENU_REL}: _find_cut_tile() is missing")
    elif "Vector2i.MAX" not in find_body:
        issues.append(
            f"{INPUT_GATE_MENU_REL}: _find_cut_tile must return Vector2i.MAX "
            "on not-found ((0,0) is a real tile)"
        )
    return issues


WORLD_CONSISTENCY_AUDIT_REL = Path("scripts") / "app" / "world_consistency_audit.gd"
WORLD_SPATIAL_AUDIT_REL = Path("scripts") / "app" / "world_spatial_audit.gd"


def world_consistency_audit_pin_issues(root: Path) -> list[str]:
    """world_consistency_audit must pin its world seed and re-center before the
    entity z-order scan.

    Without the world pin the audit rode the wall-clock boot seed, and without
    re-centering at `center` after the tall-prop loop in `audit_z_order`,
    `EntityLayer._live_entities()` culled north-edge sprites relative to the
    displaced `_player_tile()`, causing false-positive `entity_z_order_vacuous`
    failures on seeds like 526080324.
    """
    issues: list[str] = []
    audit = root / WORLD_CONSISTENCY_AUDIT_REL
    spatial = root / WORLD_SPATIAL_AUDIT_REL
    if not audit.exists():
        return [f"{WORLD_CONSISTENCY_AUDIT_REL} is missing"]
    if not spatial.exists():
        return [f"{WORLD_SPATIAL_AUDIT_REL} is missing"]

    run_body = _gd_func_body(audit.read_text(encoding="utf-8"), "run")
    if run_body is None:
        issues.append(f"{WORLD_CONSISTENCY_AUDIT_REL}: run() is missing")
    else:
        seed_at = run_body.find("seed_for_smoke")
        new_at = run_body.find("new_game")
        rebuild_at = run_body.find("rebuild")
        resync_at = run_body.find("resync_player_tile")
        if seed_at < 0:
            issues.append(
                f"{WORLD_CONSISTENCY_AUDIT_REL}: run must call seed_for_smoke "
                "(world_consistency_audit world pin)"
            )
        elif new_at < 0 or new_at < seed_at:
            issues.append(
                f"{WORLD_CONSISTENCY_AUDIT_REL}: run must call new_game after "
                "seed_for_smoke (world_consistency_audit world pin)"
            )
        elif rebuild_at < 0 or rebuild_at < new_at:
            issues.append(
                f"{WORLD_CONSISTENCY_AUDIT_REL}: run must rebuild the view after "
                "new_game (world_consistency_audit world pin)"
            )
        elif resync_at < 0 or resync_at < rebuild_at:
            issues.append(
                f"{WORLD_CONSISTENCY_AUDIT_REL}: run must resync_player_tile after "
                "rebuild (world_consistency_audit world pin)"
            )

    z_body = _gd_func_body(spatial.read_text(encoding="utf-8"), "audit_z_order")
    if z_body is None:
        issues.append(f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order() is missing")
    else:
        layer_at = z_body.find("_entity_layer(")
        recenter_at = (
            z_body.find("teleport_player(world, player, runtime, center)", layer_at)
            if layer_at >= 0 else -1
        )
        settle_at = z_body.find("process_frame", layer_at) if layer_at >= 0 else -1
        scan_at = z_body.find('call("get_entity_sprite"', layer_at) if layer_at >= 0 else -1
        if layer_at < 0:
            issues.append(
                f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order must resolve _entity_layer"
            )
        elif recenter_at < 0:
            issues.append(
                f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order must re-center player at "
                "`center` via runner.teleport_player(world, player, runtime, center) "
                "before the entity scan"
            )
        elif settle_at < 0 or recenter_at > settle_at:
            issues.append(
                f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order must re-center player at "
                "`center` before awaiting process_frame settle"
            )
        elif scan_at < 0 or settle_at > scan_at:
            issues.append(
                f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order must settle frames before "
                "scanning get_entity_sprite"
            )
        if "entity_z_order_vacuous" not in z_body:
            issues.append(
                f"{WORLD_SPATIAL_AUDIT_REL}: audit_z_order must retain the "
                "`entity_z_order_vacuous` loud-fail guard"
            )
    return issues


def godot_script_uid_issues(root: Path) -> list[str]:
    """Every committed .gd must have its Godot 4 uid sidecar.

    `--import` writes a missing `.gd.uid`, and `publish_update` then refuses
    the dirty tree (2026-08-24 playtest-release on 64dc879e).
    """
    issues: list[str] = []
    for folder in ("scripts", "addons"):
        base = root / folder
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.gd")):
            uid = Path(str(path) + ".uid")
            rel = uid.relative_to(root).as_posix()
            if not uid.is_file():
                issues.append(f"Missing committed Godot uid sidecar: {rel}")
                continue
            text = uid.read_text(encoding="utf-8").strip()
            if not text.startswith("uid://"):
                issues.append(f"Godot uid sidecar is malformed: {rel}")
    return issues


# Single-sourced shot-range registry parsed by shot_numbering_issues. The visuals
# builder owns the const (scripts/app/visual_sweep_baselines.gd); its value is a
# GDScript dict literal that is ALSO valid Python, so ast.literal_eval parses it
# directly. Format contract (see SHOT_REGISTRY):
#   {"<sweep>": {"range": [lo, hi], "extra": [..], "seed": <int>}, ..., "retired": [..]}
SHOT_REGISTRY_REL = Path("scripts") / "app" / "visual_sweep_baselines.gd"
RETIRED_WHITELIST = {17, 33, 35, 36, 43}  # 17 (original gap) + 33/35/36 retired with world chaining (infinite-world slice) + 43 (the farfield lair shot) retired with the legendary-dungeon slice
BIOME_SHOT_FLOOR = 3      # committed 03_biome_* shots; loud-fail below this


def _parse_shot_registry(root: Path) -> tuple[dict | None, str | None]:
    """(registry, error). (None, None) = file/const absent (progressive arming,
    mirrors art_anchor_issues); (None, msg) = present but unparseable (LOUD)."""
    path = root / SHOT_REGISTRY_REL
    if not path.exists():
        return None, None
    text = path.read_text(encoding="utf-8")
    marker = text.find("const SHOT_REGISTRY")
    if marker < 0:
        return None, None  # not defined yet -- arms once the visuals builder lands it
    open_brace = text.find("{", marker)
    if open_brace < 0:
        return None, "SHOT_REGISTRY has no opening brace"
    depth = 0
    literal = None
    for i in range(open_brace, len(text)):
        char = text[i]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                literal = text[open_brace:i + 1]
                break
    if literal is None:
        return None, "SHOT_REGISTRY braces are unbalanced"
    try:
        registry = ast.literal_eval(literal)
    except (ValueError, SyntaxError) as exc:
        return None, f"SHOT_REGISTRY is not a parseable dict literal: {exc}"
    if not isinstance(registry, dict):
        return None, "SHOT_REGISTRY is not a dictionary"
    return registry, None


def shot_numbering_issues(root: Path) -> list[str]:
    """Shot-numbering completeness against the single-sourced SHOT_REGISTRY.

    Every registered shot number (a sweep's range + extra) must be a committed
    baseline (NN_*.png) or formally retired; the ONLY retired numbers allowed are the
    RETIRED_WHITELIST (17 + 33/35/36 retired with world chaining + 43 retired with the
    lairs); committed shots must
    themselves be registered; and the biome group (03_biome_*) must hold >= BIOME_SHOT_FLOOR
    shots (loud-fail). Arms progressively until SHOT_REGISTRY exists (cross-builder
    dependency on the visuals builder)."""
    registry, error = _parse_shot_registry(root)
    if error:
        return [f"SHOT_REGISTRY parse failure in {SHOT_REGISTRY_REL}: {error}"]
    if registry is None:
        return []  # progressive arming

    issues: list[str] = []
    registered: dict[int, str] = {}
    retired: set[int] = set()
    for sweep, entry in registry.items():
        if sweep == "retired":
            if isinstance(entry, list):
                retired = {int(n) for n in entry}
            continue
        if not isinstance(entry, dict):
            continue
        span = entry.get("range")
        if isinstance(span, (list, tuple)) and len(span) == 2:
            for number in range(int(span[0]), int(span[1]) + 1):
                registered.setdefault(number, sweep)
        for number in entry.get("extra") or []:
            registered.setdefault(int(number), sweep)

    # (1) retired whitelist: only the RETIRED_WHITELIST numbers may be retired.
    for number in sorted(retired):
        if number not in RETIRED_WHITELIST:
            issues.append(f"SHOT_REGISTRY retires shot {number}, but only "
                          f"{sorted(RETIRED_WHITELIST)} are the whitelisted numbering gaps")

    # Committed baseline shot numbers + biome count.
    baseline_dir = root / "docs" / "generated" / "visual-baselines"
    committed: set[int] = set()
    biome_count = 0
    if baseline_dir.is_dir():
        for png in baseline_dir.glob("*.png"):
            match = re.match(r"^(\d+)_(.*)$", png.stem)
            if not match:
                continue
            committed.add(int(match.group(1)))
            if match.group(2).startswith("biome"):
                biome_count += 1

    # (2) completeness: every registered number is committed or retired.
    for number in sorted(registered):
        if number in committed or number in retired:
            continue
        issues.append(f"SHOT_REGISTRY registers shot {number} ({registered[number]}) "
                      f"but no committed baseline {number:02d}_*.png exists and it is not retired")

    # (3) no orphan committed shots (every committed number is registered or retired).
    for number in sorted(committed):
        if number not in registered and number not in retired:
            issues.append(f"committed baseline shot {number:02d} is not in SHOT_REGISTRY "
                          "(register its sweep range/extra or retire it)")

    # (4) biome floor (loud-fail).
    if biome_count < BIOME_SHOT_FLOOR:
        issues.append(f"biome shot floor violated: {biome_count} committed 03_biome_* "
                      f"shot(s) < required {BIOME_SHOT_FLOOR}")

    return issues


def install_cmd_path_issues(root: Path) -> list[str]:
    """Warm install.sh must see ~/.local/bin/cmd without a login PATH."""
    path = root / ".cursor" / "install.sh"
    if not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return [f".cursor/install.sh is unreadable: {exc}"]
    if 'export PATH="${HOME}/.local/bin:${PATH}"' not in text:
        return [
            ".cursor/install.sh must prepend $HOME/.local/bin to PATH before "
            "the Command Code presence check"
        ]
    cmd_check = text.find("command -v cmd")
    prepend = text.find('export PATH="${HOME}/.local/bin:${PATH}"')
    if cmd_check == -1 or prepend == -1 or prepend > cmd_check:
        return [
            ".cursor/install.sh must export PATH=$HOME/.local/bin:$PATH before "
            "command -v cmd so a warm non-login re-run does not npm-install again"
        ]
    return []


def cloud_env_display_issues(root: Path) -> list[str]:
    """Lock DISPLAY replace-if-dead so a stale Cloud desktop cannot block Xvfb."""
    del root
    tool_path = Path(__file__).resolve().with_name("cloud_env.py")
    if not tool_path.exists():
        return []
    try:
        cloud = _load_tool("cloud_env", tool_path)
    except (OSError, RuntimeError) as exc:
        return [f"cloud env display: cannot load cloud_env.py: {exc}"]

    issues: list[str] = []
    if cloud._display_num(":99") != "99" or cloud._display_num(":1.0") != "1":
        issues.append("cloud_env._display_num must parse :99 and :1.0")

    with tempfile.TemporaryDirectory() as tmp:
        x11 = Path(tmp) / "X11-unix"
        x11.mkdir()
        sock = x11 / "X99"
        which = cloud.shutil.which
        cloud.shutil.which = lambda _name: None
        try:
            if hasattr(socket, "AF_UNIX"):
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    listener.bind(str(sock))
                    if not cloud.display_alive(":99", x11_dir=x11):
                        issues.append("display_alive socket fallback missed a live X99 socket")
                finally:
                    listener.close()
            if cloud.display_alive(":1", x11_dir=x11):
                issues.append("display_alive socket fallback must not treat a missing X1 as live")
            (x11 / "X1").write_text("", encoding="utf-8")
            if cloud.display_alive(":1", x11_dir=x11):
                issues.append("display_alive must require an X11 unix socket, not a regular file")
        finally:
            cloud.shutil.which = which

        env_file = Path(tmp) / "cloud.env"
        env_file.write_text(
            "export DISPLAY=:99\nexport GODOT_BIN=/persisted/godot\n",
            encoding="utf-8",
        )
        dead = {"DISPLAY": ":1", "GODOT_BIN": "/inherited/godot"}
        applied = cloud.load_cloud_env(
            dead, path=env_file, display_probe=lambda _d: False)
        if dead.get("DISPLAY") != ":99" or "DISPLAY" not in applied:
            issues.append(
                "load_cloud_env must replace a dead inherited DISPLAY with the persisted value"
            )
        if dead.get("GODOT_BIN") != "/inherited/godot":
            issues.append("load_cloud_env must not overwrite a set non-DISPLAY key")
        live = {"DISPLAY": ":1"}
        applied_live = cloud.load_cloud_env(
            live, path=env_file, display_probe=lambda d: d == ":1")
        if live.get("DISPLAY") != ":1" or "DISPLAY" in applied_live:
            issues.append("load_cloud_env must keep a live inherited DISPLAY")
        unset: dict[str, str] = {}
        applied_unset = cloud.load_cloud_env(
            unset, path=env_file, display_probe=lambda _d: False)
        if unset.get("DISPLAY") != ":99" or "DISPLAY" not in applied_unset:
            issues.append("load_cloud_env must still fill an unset DISPLAY")
    return issues


def command_code_reviewer_issues(root: Path) -> list[str]:
    """Lock Command Code reviewer to plan-only argv and ordered SoM+crop paths."""
    del root
    tool_path = Path(__file__).resolve().with_name("vlm_reviewer.py")
    if not tool_path.exists():
        return []
    try:
        reviewer = _load_tool("vlm_reviewer", tool_path)
    except (OSError, RuntimeError) as exc:
        return [f"command code reviewer: cannot load vlm_reviewer.py: {exc}"]

    issues: list[str] = []
    if reviewer.COMMAND_CODE_EFFORT != "low":
        issues.append(
            "vlm_reviewer COMMAND_CODE_EFFORT default must stay low "
            f"(got {reviewer.COMMAND_CODE_EFFORT})"
        )
    saved_env = {
        key: os.environ.pop(key)
        for key in ("COMMAND_CODE_EFFORT", "COMMAND_CODE_MODEL")
        if key in os.environ
    }
    try:
        cfg = reviewer.Config(reviewer._parse_args([]))
        argv = reviewer.command_code_argv("/bin/cmd", "prompt", cfg)
    finally:
        os.environ.update(saved_env)
    if "--auto-accept" in argv:
        issues.append("vlm_reviewer Command Code argv must not use --auto-accept")
    if reviewer.FALLBACK_MODEL != "mistral-medium-3-5":
        issues.append(
            "vlm_reviewer fallback model must stay mistral-medium-3-5 "
            f"(got {reviewer.FALLBACK_MODEL})"
        )
    if reviewer.FALLBACK_EFFORT != "high":
        issues.append(
            "vlm_reviewer fallback reasoning effort must stay high "
            f"(got {reviewer.FALLBACK_EFFORT})"
        )
    if reviewer.FALLBACK_SEED_FIELD != "random_seed":
        issues.append(
            "vlm_reviewer fallback seed field must stay random_seed "
            f"(got {reviewer.FALLBACK_SEED_FIELD})"
        )
    if reviewer.DEFAULT_OUTER_BUDGET != 300:
        issues.append(
            "vlm_reviewer DEFAULT_OUTER_BUDGET must stay 300 "
            f"(got {reviewer.DEFAULT_OUTER_BUDGET})"
        )
    try:
        vision = _load_tool("vision_review", Path(__file__).resolve().with_name("vision_review.py"))
    except (OSError, RuntimeError) as exc:
        issues.append(f"command code reviewer: cannot load vision_review.py: {exc}")
        vision = None
    if vision is not None and reviewer.DEFAULT_OUTER_BUDGET != vision.REVIEWER_TIMEOUT:
        issues.append(
            "vlm_reviewer DEFAULT_OUTER_BUDGET must equal vision_review.REVIEWER_TIMEOUT "
            f"({reviewer.DEFAULT_OUTER_BUDGET} != {vision.REVIEWER_TIMEOUT})"
        )
    if reviewer.AUTO_BACKEND_ORDER != (
        "command_code", "openai_compatible", "dashscope", "ollama"
    ):
        issues.append(
            "vlm_reviewer AUTO_BACKEND_ORDER must stay command_code, "
            f"openai_compatible, dashscope, ollama (got {reviewer.AUTO_BACKEND_ORDER})"
        )
    src = tool_path.read_text(encoding="utf-8")
    if "candidates, skipped = probe_backends(cfg)" in src:
        issues.append("run_review must not eagerly probe every backend before the first call")
    if "remaining_call_timeout(cfg, started)" not in src:
        issues.append("run_review must cap each backend call by remaining_call_timeout")
    if "cfg.timeout = call_timeout" in src:
        issues.append(
            "run_review must not freeze remaining timeout onto cfg.timeout for the whole backend"
        )
    if "timeout=live_call_timeout(cfg)" not in src:
        issues.append(
            "Command Code subprocess must recompute live_call_timeout before each invocation"
        )
    if src.count("live_call_timeout(cfg)") < 3:
        issues.append(
            "HTTP and cmd model calls must recompute live_call_timeout before each invocation"
        )
    if "_probe_backend(cfg, backend, timeout=" not in src:
        issues.append(
            "run_review must cap readiness probes by remaining budget before probing"
        )
    if "ok, probe_reason = _probe_backend(cfg, backend)\n" in src:
        issues.append("run_review must not probe a backend before checking remaining budget")
    if reviewer.PARENT_VISIBLE_REASON_BUDGET > 320:
        issues.append(
            "PARENT_VISIBLE_REASON_BUDGET must stay <= 320 so four backend "
            "failures survive reviewer_cmd_error_detail"
        )
    four_backend_reason = reviewer._model_pass_error_reason([
        {"backend": name, "error": "RuntimeError: " + ("x" * 240)}
        for name in ("command_code", "openai_compatible", "dashscope", "ollama")
    ])
    wrapped = (
        "vlm_reviewer: internal error: RuntimeError: required vision model "
        f"failed: {four_backend_reason}"
    )
    if vision is not None:
        detail = vision.reviewer_cmd_error_detail(wrapped)
        for name in ("command_code", "openai_compatible", "dashscope", "ollama"):
            if name not in detail:
                issues.append(
                    "required-failure parent detail must still name "
                    f"{name} after reviewer_cmd_error_detail truncate"
                )
    vision_src = Path(__file__).resolve().with_name("vision_review.py").read_text(encoding="utf-8")
    if 'env["VLM_OUTER_BUDGET"] = str(child_outer_budget(env))' not in vision_src:
        issues.append("vision_review must clamp VLM_OUTER_BUDGET to REVIEWER_TIMEOUT for the child")
    if 'setdefault("VLM_OUTER_BUDGET"' in vision_src:
        issues.append("vision_review must not preserve a VLM_OUTER_BUDGET larger than REVIEWER_TIMEOUT")
    if vision is not None:
        if vision.child_outer_budget({"VLM_OUTER_BUDGET": "600"}) != vision.REVIEWER_TIMEOUT:
            issues.append("child_outer_budget must clamp 600s to REVIEWER_TIMEOUT")
        if vision.child_outer_budget({"VLM_OUTER_BUDGET": "120"}) != 120:
            issues.append("child_outer_budget must keep a shorter inherited budget")
        if vision.child_outer_budget({}) != vision.REVIEWER_TIMEOUT:
            issues.append("child_outer_budget must default to REVIEWER_TIMEOUT")
    if "for backend in _candidate_order(cfg):" not in src:
        issues.append("run_review must walk _candidate_order and probe the next backend only as needed")
    if 'cfg.runtime != "auto"' not in src or "prior_backends" not in src:
        issues.append(
            "auto runtime must record prior_backends and walk after a live call failure"
        )
    if "_prior_backend_rows(skipped, tried)" not in src:
        issues.append(
            "prior_backends must merge probe-skipped rows with live-call failures"
        )
    if "_fallback_reasoning_effort(cfg)" not in src:
        issues.append(
            "openai-compatible fallback must choose reasoning_effort from the fallback host"
        )
    mistral_effort_cfg = reviewer.Config(reviewer._parse_args([]))
    mistral_effort_cfg.fallback_base = reviewer.DEFAULT_FALLBACK_BASE
    mistral_effort_cfg.fallback_effort = ""
    if reviewer._fallback_reasoning_effort(mistral_effort_cfg) != "high":
        issues.append(
            "default Mistral fallback must send reasoning_effort high "
            f"(got {reviewer._fallback_reasoning_effort(mistral_effort_cfg)})"
        )
    custom_effort = reviewer.Config(reviewer._parse_args([]))
    custom_effort.fallback_base = "https://example.test/v1"
    custom_effort.fallback_effort = ""
    if reviewer._fallback_reasoning_effort(custom_effort) is not None:
        issues.append(
            "non-Mistral fallback URL must omit reasoning_effort unless explicitly set "
            f"(got {reviewer._fallback_reasoning_effort(custom_effort)})"
        )
    if '"mistral.ai" in ' in src:
        issues.append(
            "fallback host detection must parse the URL hostname, not substring-match mistral.ai"
        )
    if not reviewer._fallback_host_is_mistral(reviewer.DEFAULT_FALLBACK_BASE):
        issues.append("DEFAULT_FALLBACK_BASE must classify as a Mistral hostname")
    if reviewer._fallback_host_is_mistral("https://mistral.ai.proxy.example/v1"):
        issues.append("a mistral.ai substring in a proxy hostname must not count as Mistral")
    proxy_effort = reviewer.Config(reviewer._parse_args([]))
    proxy_effort.fallback_base = "https://mistral.ai.proxy.example/v1"
    proxy_effort.fallback_effort = ""
    proxy_effort.fallback_seed_field = ""
    if reviewer._fallback_reasoning_effort(proxy_effort) is not None:
        issues.append("proxy hostname containing mistral.ai must omit reasoning_effort")
    if reviewer._fallback_seed_key(proxy_effort) != "seed":
        issues.append("proxy hostname containing mistral.ai must use OpenAI seed")
    if 'return None, f"{list_key} not a list"' in src:
        issues.append(
            "_parse_with_repair must repair invalid JSON shapes, not return immediately"
        )
    omit_effort = reviewer.Config(reviewer._parse_args([]))
    omit_effort.fallback_base = reviewer.DEFAULT_FALLBACK_BASE
    omit_effort.fallback_effort = "off"
    if reviewer._fallback_reasoning_effort(omit_effort) is not None:
        issues.append("VLM_FALLBACK_EFFORT=off must omit reasoning_effort")
    if "seed_key=_fallback_seed_key(cfg)" not in src:
        issues.append(
            "openai-compatible fallback must choose seed vs random_seed from the fallback host"
        )
    default_seed_cfg = reviewer.Config(reviewer._parse_args([]))
    default_seed_cfg.fallback_base = reviewer.DEFAULT_FALLBACK_BASE
    default_seed_cfg.fallback_seed_field = ""
    if reviewer._fallback_seed_key(default_seed_cfg) != "random_seed":
        issues.append(
            "default Mistral fallback base must resolve seed field to random_seed "
            f"(got {reviewer._fallback_seed_key(default_seed_cfg)})"
        )
    custom = reviewer.Config(reviewer._parse_args([]))
    custom.fallback_base = "https://example.test/v1"
    custom.fallback_seed_field = ""
    if reviewer._fallback_seed_key(custom) != "seed":
        issues.append(
            "non-Mistral fallback URL must resolve seed field to seed "
            f"(got {reviewer._fallback_seed_key(custom)})"
        )
    if 'required vision model failed: {reason}' not in src:
        issues.append(
            "required auto exhaustion must raise the aggregate secret-free reason"
        )
    if "required vision model failed: {last_error}" in src:
        issues.append("required-mode failure must not drop earlier backend errors")
    try:
        effort_at = argv.index("--effort")
    except ValueError:
        issues.append("vlm_reviewer Command Code argv must set --effort")
        effort_at = -1
    if effort_at >= 0 and (effort_at + 1 >= len(argv) or argv[effort_at + 1] != "low"):
        issues.append("vlm_reviewer default Command Code argv must set --effort low")
    try:
        mode_at = argv.index("--permission-mode")
    except ValueError:
        issues.append("vlm_reviewer Command Code argv must use --permission-mode plan")
        mode_at = -1
    if mode_at >= 0 and (mode_at + 1 >= len(argv) or argv[mode_at + 1] != "plan"):
        issues.append("vlm_reviewer Command Code argv must set --permission-mode plan")

    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        for name in ("som_before.png", "som_after.png", "before.png", "after.png",
                     "crop_a.png", "crop_b.png"):
            (base / name).write_bytes(b"png")
        cfg.base_dir = base
        ctx = {"paths": {
            "som_before": "som_before.png",
            "som_after": "som_after.png",
            "before": "before.png",
            "after": "after.png",
            "crops": ["crop_a.png", "crop_b.png"],
        }}
        rels = [rel for rel, _kind in reviewer.ordered_review_entries(
            cfg, ctx, ["after", "before"])]
        if rels != ["som_after.png", "som_before.png", "crop_a.png", "crop_b.png"]:
            issues.append(
                "ordered_review_entries must follow the shuffled SoM order and "
                f"include crops; got {rels}"
            )
        prompt = reviewer._command_code_prompt(
            cfg, ctx, "SYS", "USER", ["after", "before"])
        after_at = prompt.find("som_after.png")
        before_at = prompt.find("som_before.png")
        crop_a_at = prompt.find("crop_a.png")
        crop_b_at = prompt.find("crop_b.png")
        if min(after_at, before_at, crop_a_at, crop_b_at) < 0:
            issues.append("_command_code_prompt omitted shuffled SoM or crop paths")
        elif not (after_at < before_at < crop_a_at < crop_b_at):
            issues.append(
                "_command_code_prompt path order must match shuffled SoM then crops"
            )

    have = [{"question_id": "q1-aaa"}, {"question_id": "q1-ccc"}]
    omitted = reviewer.omitted_question_ids(have, {"q1-aaa", "q1-bbb", "q1-ccc"})
    if omitted != ["q1-bbb"]:
        issues.append(
            f"omitted_question_ids must report the unanswered rubric id; got {omitted}"
        )
    repair = reviewer.incomplete_answers_repair_system("SYS", ["q1-bbb"])
    if "q1-bbb" not in repair or "EVERY rubric question" not in repair:
        issues.append(
            "incomplete_answers_repair_system must name omitted ids and demand a "
            "complete answers[]"
        )
    src = tool_path.read_text(encoding="utf-8")
    if "incomplete_answers_repair_system(system, missing)" not in src:
        issues.append(
            "run_model must call incomplete_answers_repair_system on a short pass"
        )
    merged, added, remaining = reviewer.merge_incomplete_repair_answers(
        [{"question_id": "q1-aaa", "verdict": "yes"}],
        [
            {"question_id": "q1-aaa", "verdict": "no"},
            {"question_id": "q1-bbb", "verdict": "yes"},
        ],
        {"q1-aaa", "q1-bbb"},
    )
    identities = [(answer.get("question_id"), answer.get("verdict")) for answer in merged]
    if identities != [("q1-aaa", "yes"), ("q1-bbb", "yes")]:
        issues.append(
            "incomplete repair must add omitted answers without overwriting original verdicts; "
            f"got {identities}"
        )
    if added != ["q1-bbb"] or remaining:
        issues.append(
            "incomplete repair must report newly added and still-missing ids; "
            f"added={added}, remaining={remaining}"
        )
    return issues


def reviewer_cmd_error_detail_issues(root: Path) -> list[str]:
    """Lock reviewer-cmd failures to the last internal-error line.

    Art-anchor live-unverified notes print first and used to occupy stderr[:400],
    hiding ``required vision review incomplete: answers 6/7`` on Cloud.
    """
    del root
    tool_path = Path(__file__).resolve().with_name("vision_review.py")
    if not tool_path.exists():
        return []
    try:
        vision_review = _load_tool("vision_review", tool_path)
    except (OSError, RuntimeError) as exc:
        return [f"reviewer-cmd error detail: cannot load vision_review.py: {exc}"]

    issues: list[str] = []
    noise = (
        "vlm_reviewer: art-anchor live-unverified (counted, never a finding): "
        + "; ".join(
            f"menu/{name} (node absent from draw_order: {node})"
            for name, node in (
                ("party_list", "ListPlate"),
                ("party_summary_plate", "SummaryPlate"),
                ("bag_list_plate", "BackgroundList"),
                ("bag_item_row", "PickerPlate"),
                ("storage_box_plate", "BoxPlate"),
                ("storage_party_plate", "PartyPlate"),
            )
        )
    )
    real = ("vlm_reviewer: internal error: RuntimeError: required vision model "
            "failed: RuntimeError: required vision review incomplete: "
            "passes 1/1, answers 6/7")
    detail = vision_review.reviewer_cmd_error_detail(noise + "\n" + real)
    if "answers 6/7" not in detail:
        issues.append(
            "reviewer_cmd_error_detail must surface the incomplete-answers line, "
            f"not the leading art-anchor note; got {detail!r}"
        )
    if "art-anchor live-unverified" in detail:
        issues.append(
            "reviewer_cmd_error_detail must not prefer the art-anchor note when "
            "an internal error line is present"
        )
    if vision_review.reviewer_cmd_error_detail("") != "no stderr":
        issues.append("reviewer_cmd_error_detail must say 'no stderr' when empty")
    return issues


def adapter_authority_gate_issues(root: Path) -> list[str]:
    """Lock Cloud adapter authority: satellite ``*_update`` names are snapshotted,
    and a farfield-style silent copy (no ``auto_update``) still refuses/restores.
    """
    del root  # runner path is sibling-absolute; root is unused
    tool_path = Path(__file__).resolve().with_name("run_playtests.py")
    if not tool_path.exists():
        return []
    try:
        runner = _load_tool("run_playtests", tool_path)
    except (OSError, RuntimeError) as exc:
        return [f"adapter authority gate: cannot load run_playtests.py: {exc}"]

    issues: list[str] = []
    gate = tuple(runner.SWEEP_GATE_SCENARIOS)
    vision = tuple(runner.VISION_REVIEW_SCENARIOS)
    if gate != vision:
        issues.append(
            "SWEEP_GATE_SCENARIOS must equal VISION_REVIEW_SCENARIOS so every "
            f"satellite *_update name is snapshotted; gate={gate} vision={vision}"
        )
    satellite_updates = [
        name for name in runner.SATELLITE_SWEEP_SCENARIOS
        if str(name).endswith("_update")
    ]
    if satellite_updates:
        issues.append(
            "SATELLITE_SWEEP_SCENARIOS must stay compare-only (verify_all S9); "
            f"found update names {satellite_updates}"
        )

    apple = b'{"capture_env":{"adapter_name":"Apple M4"}}'
    lava = b'{"capture_env":{"adapter_name":"llvmpipe"}}'
    shot = "42_far_landmark.png"

    def write_pair(directory: Path, adapter: bytes) -> None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / shot).write_bytes(b"png")
        (directory / f"{shot}.sidecar.json").write_bytes(adapter)

    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp)
        baseline_dir = project / "docs" / "generated" / "visual-baselines"
        shots_dir = project / ".godot-smoke" / "shots"
        write_pair(baseline_dir, apple)
        snapshot = {
            path.name: path.read_bytes()
            for path in baseline_dir.iterdir() if path.is_file()
        }
        write_pair(shots_dir, lava)
        write_pair(baseline_dir, lava)
        sink = io.StringIO()
        farfield = {
            "scenario": "visual_sweep_farfield",
            "ok": True,
            "error": None,
            "transport": "windowed-subprocess",
            "passed_payload": {"mode": "compare", "shots": [shot]},
        }
        with contextlib.redirect_stdout(sink):
            runner.apply_adapter_authority_gate(project, farfield, snapshot)
        if farfield.get("ok") is not False:
            issues.append(
                "adapter authority gate did not refuse a silent farfield baseline copy"
            )
        err = farfield.get("error") or {}
        if not isinstance(err, dict) or err.get("code") != "adapter_baseline_refused":
            issues.append(
                f"silent farfield copy must set adapter_baseline_refused, got {err!r}"
            )
        if (baseline_dir / f"{shot}.sidecar.json").read_bytes() != apple:
            issues.append("silent farfield copy did not restore the Apple M4 sidecar")

        write_pair(baseline_dir, lava)
        fishing = {
            "scenario": "visual_sweep_fishing_update",
            "ok": True,
            "error": None,
            "transport": "windowed-subprocess",
            "passed_payload": {"mode": "update"},
        }
        with contextlib.redirect_stdout(sink):
            runner.apply_adapter_authority_gate(project, fishing, snapshot)
        if fishing.get("ok") is not False:
            issues.append(
                "adapter authority gate did not refuse visual_sweep_fishing_update"
            )
        ferr = fishing.get("error") or {}
        if not isinstance(ferr, dict) or ferr.get("code") != "adapter_baseline_refused":
            issues.append(
                f"fishing_update must set adapter_baseline_refused, got {ferr!r}"
            )
        if (baseline_dir / f"{shot}.sidecar.json").read_bytes() != apple:
            issues.append("fishing_update did not restore the Apple M4 sidecar")

        write_pair(baseline_dir, apple)
        compare = {
            "scenario": "visual_sweep_farfield",
            "ok": True,
            "error": None,
            "transport": "windowed-subprocess",
            "passed_payload": {"mode": "compare"},
        }
        with contextlib.redirect_stdout(sink):
            runner.apply_adapter_authority_gate(project, compare, snapshot)
        if compare.get("ok") is not True or compare.get("error") is not None:
            issues.append("unmutated farfield compare must remain a no-op")

    return issues


def main() -> int:
    overdue_reviews: list[str] = []
    issues = run(overdue_reviews=overdue_reviews)
    for advisory in overdue_reviews:
        print(f"advisory: {advisory}", file=sys.stderr)
    for advisory in miss_postmortem_advisories():
        print(f"advisory: {advisory}", file=sys.stderr)
    for advisory in seed_convention_advisories():
        print(f"advisory: {advisory}", file=sys.stderr)
    if issues:
        print("Repo contract check failed:")
        print(format_issues(issues))
        return 1
    print("Repo contract check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
