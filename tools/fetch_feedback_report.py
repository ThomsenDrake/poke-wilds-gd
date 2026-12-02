#!/usr/bin/env python3
"""Download, verify, and extract a private playtest feedback report."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

from feedback_endpoint import open_no_redirect, validated_endpoint
from inspect_feedback_bundle import MAX_COMPRESSED, extract_bundle

REPORT_ID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
ISSUE_URL = re.compile(
    r"https://github\.com/(?P<owner>[A-Za-z0-9][A-Za-z0-9-]*)/"
    r"(?P<repo>[A-Za-z0-9_.-]+)/issues/(?P<number>[1-9][0-9]*)/?"
)
REPORT_MARKER = re.compile(r"<!--\s*feedback-report-id:(%s)\s*-->" % REPORT_ID.pattern, re.IGNORECASE)
SHA256 = re.compile(r"[0-9a-f]{64}")
USER_AGENT = "poke-wilds-feedback-fetch/1.0"
REPOSITORY = r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9][A-Za-z0-9_.-]*"
BUNDLE_MARKER = re.compile(r"^<!-- feedback-bundle:(%s):([1-9][0-9]*):([0-9a-f]{64}) -->$" % REPOSITORY, re.MULTILINE)


@dataclass(frozen=True)
class GitHubBundle:
    repo: str
    asset_id: str
    sha256: str


def _github_token() -> str:
    return (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()


def _gh_http_error(stderr: bytes | str | None) -> str:
    if not stderr:
        return ""
    text = stderr.decode("utf-8", errors="replace") if isinstance(stderr, bytes) else stderr
    match = re.search(r"\bHTTP\s+(\d{3})\b", text)
    return f"HTTP {match.group(1)}" if match else ""


def _fetch_issue_http(
    owner: str,
    repo: str,
    number: str,
    *,
    urlopen=open_no_redirect,
    token: str | None = None,
) -> object:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    auth_token = _github_token() if token is None else token.strip()
    if auth_token:
        headers["Authorization"] = f"Bearer {auth_token}"
    request = urllib.request.Request(
        "https://api.github.com/repos/%s/%s/issues/%s" % (owner, repo, number),
        headers=headers,
    )
    try:
        with urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise ValueError("GitHub issue lookup failed: HTTP %d" % exc.code) from exc
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("GitHub issue lookup failed") from exc


def _fetch_issue_payload(
    owner: str,
    repo: str,
    number: str,
    *,
    run=subprocess.run,
    urlopen=None,
    token: str | None = None,
) -> object:
    if urlopen is not None:
        return _fetch_issue_http(owner, repo, number, urlopen=urlopen, token=token)
    if token is not None and token.strip():
        return _fetch_issue_http(owner, repo, number, urlopen=open_no_redirect, token=token)
    command = [
        "gh",
        "api",
        "--hostname",
        "github.com",
        f"repos/{owner}/{repo}/issues/{number}",
    ]
    try:
        output = run(
            command,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
        ).stdout
    except FileNotFoundError:
        return _fetch_issue_http(owner, repo, number, urlopen=open_no_redirect, token=token)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 4:
            return _fetch_issue_http(owner, repo, number, urlopen=open_no_redirect, token=token)
        detail = _gh_http_error(exc.stderr)
        message = f"GitHub issue lookup failed: {detail}" if detail else "GitHub issue lookup failed"
        raise ValueError(message) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError("GitHub issue lookup failed") from exc
    try:
        return json.loads(output.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("GitHub issue lookup failed") from exc


def resolve_report_id(
    report: str,
    *,
    urlopen=None,
    run=subprocess.run,
    token: str | None = None,
) -> str:
    """Return a report UUID directly or resolve it from a public GitHub issue."""
    return resolve_report(report, urlopen=urlopen, run=run, token=token)[0]


def resolve_report(
    report: str,
    repository: str | None = None,
    *,
    urlopen=None,
    run=subprocess.run,
    token: str | None = None,
) -> tuple[str, GitHubBundle | None]:
    if REPORT_ID.fullmatch(report):
        return report.lower(), None
    issue = ISSUE_URL.fullmatch(report)
    if not issue:
        raise ValueError("report must be a feedback report UUID or public GitHub issue URL")
    payload = _fetch_issue_payload(
        issue["owner"],
        issue["repo"],
        issue["number"],
        run=run,
        urlopen=urlopen,
        token=token,
    )
    body = payload.get("body") if isinstance(payload, dict) else None
    markers = REPORT_MARKER.findall(body) if isinstance(body, str) else []
    if len(markers) != 1:
        raise ValueError("GitHub issue is missing a unique feedback report marker")
    assets = BUNDLE_MARKER.findall(body)
    if not assets:
        return markers[0].lower(), None
    if len(assets) != 1:
        raise ValueError("GitHub issue does not identify a unique asset")
    asset_repo = assets[0][0].lower()
    if repository is not None and asset_repo != repository.lower():
        raise ValueError("GitHub issue does not identify a unique asset in the configured private feedback repository")
    if asset_repo.split("/")[0] != issue["owner"].lower() or asset_repo == f'{issue["owner"]}/{issue["repo"]}'.lower():
        raise ValueError("GitHub issue must point to a separate feedback repository with the same owner")
    return markers[0].lower(), GitHubBundle(*assets[0])


def download_github_bundle(bundle: GitHubBundle, *, run=subprocess.run) -> bytes:
    command = ["gh", "api", "--hostname", "github.com"]
    private = run([*command, f"repos/{bundle.repo}", "--jq", ".private"],
                  check=True, stdout=subprocess.PIPE, timeout=30).stdout
    if private.strip() != b"true":
        raise ValueError("GitHub feedback repository is not private")
    command.append(f"repos/{bundle.repo}/releases/assets/{bundle.asset_id}")
    size = run([*command, "--jq", ".size"], check=True, stdout=subprocess.PIPE, timeout=30).stdout
    if not size.strip().isdigit() or not 0 < int(size) <= MAX_COMPRESSED:
        raise ValueError("GitHub asset exceeds the compressed size limit or has unknown size")
    with tempfile.TemporaryFile() as downloaded:
        run([*command, "-H", "Accept: application/octet-stream"], check=True, stdout=downloaded, timeout=60)
        downloaded.seek(0)
        return downloaded.read(MAX_COMPRESSED + 1)


def transport_hash_matches(payload: bytes, expected: str) -> bool:
    return bool(SHA256.fullmatch(expected)) and hashlib.sha256(payload).hexdigest() == expected


def bundle_request(endpoint: str, report_id: str, token: str) -> urllib.request.Request:
    endpoint = validated_endpoint(endpoint)
    return urllib.request.Request(
        f"{endpoint.rstrip('/')}/v1/admin/reports/{report_id}/bundle",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/zip",
            "User-Agent": USER_AGENT,
        },
    )


def download_bundle(request: urllib.request.Request, *, urlopen=open_no_redirect) -> tuple[bytes, str]:
    with urlopen(request, timeout=30) as response:
        return response.read(17 * 1024 * 1024), response.headers.get("X-Content-SHA256", "")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", help="Public feedback issue URL (or legacy R2 report UUID)")
    parser.add_argument("--repo", help="Require this repository instead of accepting the issue's repository marker")
    parser.add_argument("--endpoint", default=os.environ.get("PLAYTEST_FEEDBACK_ENDPOINT", ""), help="Legacy R2 reports only")
    parser.add_argument("--output", type=Path, default=Path(".feedback-reports"))
    args = parser.parse_args()
    try:
        report_id, bundle = resolve_report(args.report, args.repo)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if bundle:
            payload, expected = download_github_bundle(bundle), bundle.sha256
        else:
            token = os.environ.get("PLAYTEST_FEEDBACK_ADMIN_TOKEN", "")
            if not args.endpoint or not token:
                parser.error("use the issue URL for GitHub assets; legacy R2 reports require PLAYTEST_FEEDBACK_ENDPOINT and PLAYTEST_FEEDBACK_ADMIN_TOKEN")
            payload, expected = download_bundle(bundle_request(args.endpoint, report_id, token))
        if not transport_hash_matches(payload, expected):
            raise ValueError("transport checksum mismatch")
        destination = args.output / report_id
        with tempfile.NamedTemporaryFile(suffix=".zip") as temporary:
            temporary.write(payload)
            temporary.flush()
            report = extract_bundle(Path(temporary.name), destination, expected_report_id=report_id)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"feedback download failed: {exc}", file=sys.stderr)
        return 1
    print(f"verified report {report['report_id']} -> {destination.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
