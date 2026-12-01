import { upstreamUnavailable } from "./errors";
import { GitHubAccessError, githubAccessDenied, githubFetch, installationToken, type BundleLink } from "./github";
import type { Env } from "./types";

const REPOSITORY = /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9][A-Za-z0-9_.-]*$/;
const TAG = /^feedback-[a-z0-9-]+-\d{4}-\d{2}-\d{2}$/;
const REPORT = /^[0-9a-f-]{36}$/;
const PREFIX = "github:";
export const isBundleKey = (key: string): boolean => key.startsWith(PREFIX);

interface Location { repo: string; tag: string; name: string }
interface Asset { id: number; name: string; state: string; digest: string | null }
type GitHub = (path: string, init?: RequestInit, upload?: boolean) => Promise<Response>;

export function bundleKey(env: Env, cohort: string, report: string, now: Date): string {
  const repo = env.PRIVATE_FEEDBACK_REPOSITORY;
  if (!repo) throw upstreamUnavailable();
  const tag = `feedback-${env.ENVIRONMENT}-${cohort}-${now.toISOString().slice(0, 10)}`;
  const key = `${PREFIX}${repo}:${tag}:${report}`;
  locate(env, key);
  return key;
}

function locate(env: Env, key: string): Location {
  const [backend, repo, tag, report, extra] = key.split(":");
  const owner = env.GITHUB_REPOSITORY.split("/")[0].toLowerCase();
  if (backend !== "github" || !REPOSITORY.test(repo ?? "") || !TAG.test(tag ?? "") ||
      !REPORT.test(report ?? "") || extra !== undefined || repo.split("/")[0].toLowerCase() !== owner ||
      repo.toLowerCase() === env.GITHUB_REPOSITORY.toLowerCase()) throw upstreamUnavailable();
  return { repo, tag, name: `${report}.zip` };
}

async function privateGitHub(env: Env, repo: string): Promise<GitHub> {
  const token = await installationToken(env, repo, "contents");
  const api: GitHub = async (path, init, upload) => {
    const response = await githubFetch(env, `/repos/${repo}${path}`, token, init, upload);
    if (githubAccessDenied(response) && (response.status !== 404 || path === "")) throw new GitHubAccessError();
    return response;
  };
  const response = await api("");
  if (!response.ok || (await response.json() as { private?: boolean }).private !== true) throw upstreamUnavailable();
  return api;
}

async function releaseId(api: GitHub, tag: string, create: boolean): Promise<number | null> {
  const path = `/releases/tags/${tag}`;
  let response = await api(path);
  if (response.status === 404 && !create) return null;
  if (response.status === 404) {
    response = await api("/releases", {
      method: "POST",
      body: JSON.stringify({ tag_name: tag, name: tag, prerelease: true, make_latest: "false" }),
    });
    if (response.status === 422) response = await api(path);
  }
  if (!response.ok) throw upstreamUnavailable();
  const release = await response.json() as { id: number };
  if (!validId(release.id)) throw upstreamUnavailable();
  return release.id;
}

async function assets(api: GitHub, id: number, cleanup = false): Promise<Asset[]> {
  const all: Asset[] = [];
  for (let page = 1; page <= 10; page += 1) {
    const response = await api(`/releases/${id}/assets?per_page=100&page=${page}`);
    if (cleanup && response.status === 404) return [];
    if (!response.ok) throw upstreamUnavailable();
    const results = await response.json() as Asset[];
    all.push(...results);
    if (results.length < 100 || !response.headers.get("Link")?.includes('rel="next"')) return all;
  }
  throw upstreamUnavailable();
}

function validId(id: number): boolean {
  return Number.isSafeInteger(id) && id > 0;
}

async function deleteAsset(api: GitHub, id: number): Promise<void> {
  if (!validId(id)) throw upstreamUnavailable();
  const response = await api(`/releases/assets/${id}`, { method: "DELETE" });
  if (!response.ok && response.status !== 404) throw upstreamUnavailable();
}

export async function storeGitHubBundle(env: Env, key: string, bytes: Uint8Array<ArrayBuffer>, sha256: string): Promise<BundleLink> {
  const { repo, tag, name } = locate(env, key);
  const api = await privateGitHub(env, repo);
  const id = await releaseId(api, tag, true);
  if (id === null) throw upstreamUnavailable();
  let asset = (await assets(api, id)).find((candidate) => candidate.name === name);
  if (asset?.state === "starter") {
    await deleteAsset(api, asset.id);
    asset = undefined;
  }
  if (!asset) {
    const response = await api(`/releases/${id}/assets?name=${name}`, {
      method: "POST", body: bytes, headers: { "Content-Type": "application/zip" },
    }, true);
    if (!response.ok) throw upstreamUnavailable();
    asset = await response.json() as Asset;
  }
  if (!validId(asset.id) || asset.name !== name || asset.state !== "uploaded" || asset.digest !== `sha256:${sha256}`) {
    throw upstreamUnavailable();
  }
  return { repo, id: asset.id, url: `https://github.com/${repo}/releases/download/${tag}/${name}` };
}

export async function deleteGitHubBundles(env: Env, keys: string[]): Promise<void> {
  const repositories = new Map<string, GitHub | null>();
  const releases = new Map<string, Asset[]>();
  for (const key of keys) {
    const { repo, tag, name } = locate(env, key);
    try {
      let api = repositories.get(repo);
      if (api === null) continue;
      if (!api) {
        api = await privateGitHub(env, repo);
        repositories.set(repo, api);
      }
      const release = `${repo}:${tag}`;
      let entries = releases.get(release);
      if (!entries) {
        const id = await releaseId(api, tag, false);
        entries = id === null ? [] : await assets(api, id, true);
        releases.set(release, entries);
      }
      const entry = entries.find((asset) => asset.name === name);
      if (entry) await deleteAsset(api, entry.id);
    } catch (error) {
      if (!(error instanceof GitHubAccessError) || repo.toLowerCase() === env.PRIVATE_FEEDBACK_REPOSITORY?.toLowerCase()) throw error;
      repositories.set(repo, null);
      console.warn(JSON.stringify({ event: "feedback_cleanup_repository_inaccessible", repository: repo }));
    }
  }
}
