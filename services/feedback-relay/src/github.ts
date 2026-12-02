import type { Env, ReportMetadata } from "./types";
import { issueTitle, sanitizePublicText } from "./security";
import { RelayError, upstreamUnavailable } from "./errors";

const tokens = new Map<string, { token: string; until: number }>();
const MARKDOWN_DELIMITERS = new Set(Array.from("\\`*_{}[]()#+-.!|~"));

export interface BundleLink {
  repo: string;
  id: number;
  url: string;
}

type GitHubStep = "installation_token_contents" | "installation_token_issues" | "verify_private_repo" |
  "release_lookup" | "release_create" | "asset_list" | "asset_upload" | "asset_delete" |
  "issue_lookup" | "issue_create";

export interface GitHubRequest {
  step: GitHubStep;
  upload?: boolean;
  allowMissing?: boolean;
}

function logGitHubFailure(step: GitHubStep, failure: "http" | "transport" | "validation", status?: number): void {
  console.warn(JSON.stringify({ event: "feedback_github_failure", github_step: step, failure, github_status: status }));
}

export class GitHubAccessError extends RelayError {
  constructor() {
    super("github_unavailable", 502);
  }
}

export function githubAccessDenied(response: Response): boolean {
  return response.status === 404 || (response.status === 403 &&
    response.headers.get("X-RateLimit-Remaining") !== "0" && !response.headers.has("Retry-After"));
}

export async function findOrCreateIssue(env: Env, metadata: ReportMetadata, expiresAt: string, bundle?: BundleLink): Promise<{ number: number; html_url: string }> {
  const token = await installationToken(env, env.GITHUB_REPOSITORY, "issues");
  const existing = await findIssue(env, token, metadata.report_id);
  if (existing) return existing;
  const response = await githubFetch(env, { step: "issue_create" }, `/repos/${env.GITHUB_REPOSITORY}/issues`, token, {
    method: "POST",
    body: JSON.stringify({
      title: issueTitle(metadata.message),
      labels: ["playtest-feedback", "needs-triage"],
      body: issueBody(metadata, expiresAt, bundle),
    }),
  });
  if (!response.ok) throw upstreamUnavailable();
  return await response.json() as { number: number; html_url: string };
}

export function issueBody(metadata: ReportMetadata, expiresAt: string = new Date(Date.now() + 180 * 86400_000).toISOString(), bundle?: BundleLink): string {
	const expires = new Date(expiresAt).toISOString().slice(0, 10);
	const screen = markdownText(metadata.game.current_screen);
	const platform = markdownText(metadata.runtime.os_name);
  const download = bundle
    ? `<!-- feedback-bundle:${bundle.repo}:${bundle.id}:${metadata.bundle_sha256} -->\n` +
      `[Download ZIP (private GitHub repository)](${bundle.url})\n\n` +
      "`python3 tools/fetch_feedback_report.py <this-issue-url>`\n"
    : `\`python3 tools/fetch_feedback_report.py ${metadata.report_id}\`\n`;
	return `<!-- feedback-report-id:${metadata.report_id} -->\n` +
    `## Player report\n\n${markdownText(metadata.message)}\n\n` +
    `## Agent handoff\n\n` +
    `| Field | Value |\n|---|---|\n` +
    `| Report | \`${metadata.report_id}\` |\n` +
    `| Tester | \`${metadata.tester_id}\` |\n` +
    `| Build | \`${markdownText(metadata.build.build_id)}\` |\n` +
    `| Commit | \`${markdownText(metadata.build.commit_sha)}\` |\n` +
		`| Platform | ${platform} |\n| Screen | ${screen} |\n\n` +
    `Private reproduction bundle (expires ${expires}):\n\n` +
    download;
}

function markdownText(value: string): string {
  const htmlSafe = sanitizePublicText(value)
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;");
  return Array.from(htmlSafe, (character) =>
    MARKDOWN_DELIMITERS.has(character) ? `\\${character}` : character).join("");
}

async function findIssue(env: Env, token: string, reportId: string): Promise<{ number: number; html_url: string } | null> {
  const query = encodeURIComponent(`repo:${env.GITHUB_REPOSITORY} in:body "feedback-report-id:${reportId}"`);
  const response = await githubFetch(env, { step: "issue_lookup" }, `/search/issues?q=${query}`, token);
  if (!response.ok) throw upstreamUnavailable();
  const result = await response.json() as { items?: Array<{ number: number; html_url: string }> };
  return result.items?.[0] ?? null;
}

export async function installationToken(env: Env, repo: string, permission: "issues" | "contents"): Promise<string> {
  const cacheKey = `${env.GITHUB_API_BASE}:${env.GITHUB_APP_ID}:${env.GITHUB_INSTALLATION_ID}:${repo}:${permission}`;
  const cached = tokens.get(cacheKey);
  if (cached && cached.until > Date.now() + 60_000) return cached.token;
  const jwt = await appJwt(env.GITHUB_APP_ID, env.GITHUB_PRIVATE_KEY);
  const response = await githubFetch(env, { step: `installation_token_${permission}` }, `/app/installations/${env.GITHUB_INSTALLATION_ID}/access_tokens`, jwt, {
    method: "POST",
    body: JSON.stringify({ repositories: [repo.split("/")[1]], permissions: { [permission]: "write" } }),
  });
  if (githubAccessDenied(response) || response.status === 422) throw new GitHubAccessError();
  if (!response.ok) throw upstreamUnavailable();
  const result = await response.json() as { token: string; expires_at: string };
  tokens.set(cacheKey, { token: result.token, until: Date.parse(result.expires_at) });
  return result.token;
}

async function appJwt(appId: string, pem: string): Promise<string> {
  const now = Math.floor(Date.now() / 1000);
  const encodedHeader = base64Url(new TextEncoder().encode(JSON.stringify({ alg: "RS256", typ: "JWT" })));
  const encodedPayload = base64Url(new TextEncoder().encode(JSON.stringify({ iat: now - 60, exp: now + 480, iss: appId })));
  const signingInput = `${encodedHeader}.${encodedPayload}`;
  const der = Uint8Array.from(atob(pem.replace(/-----[^-]+-----|\s/g, "")), (char) => char.charCodeAt(0));
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const signature = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, new TextEncoder().encode(signingInput));
  return `${signingInput}.${base64Url(new Uint8Array(signature))}`;
}

function base64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

export function githubValidationFailure(step: GitHubStep, response?: Response): RelayError {
  logGitHubFailure(step, "validation", response?.status);
  return upstreamUnavailable();
}

export async function githubFetch(
  env: Env, request: GitHubRequest, path: string, token: string, init: RequestInit = {},
): Promise<Response> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/vnd.github+json");
  headers.set("Authorization", `Bearer ${token}`);
  headers.set("X-GitHub-Api-Version", "2022-11-28");
  headers.set("User-Agent", "poke-wilds-feedback-relay");
  if (init.body && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const base = env.GITHUB_API_BASE ?? (request.upload ? "https://uploads.github.com" : "https://api.github.com");
  let response: Response;
  try {
    response = await fetch(`${base}${path}`, { ...init, headers, redirect: "manual" });
  } catch (error) {
    logGitHubFailure(request.step, "transport");
    throw error;
  }
  if (!response.ok && !(request.allowMissing && response.status === 404)) {
    logGitHubFailure(request.step, "http", response.status);
  }
  if (response.status >= 300 && response.status < 400) throw upstreamUnavailable();
  return response;
}
