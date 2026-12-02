import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { bundleKey, deleteGitHubBundles, storeGitHubBundle } from "../src/github_bundles";
import { githubFetch, issueBody } from "../src/github";
import type { Env, ReportMetadata } from "../src/types";

const installationToken = vi.hoisted(() => vi.fn().mockResolvedValue("repo-token"));
vi.mock("../src/github", async (importOriginal) => ({
  ...await importOriginal<typeof import("../src/github")>(), installationToken,
}));

const env = { ENVIRONMENT: "staging", GITHUB_REPOSITORY: "owner/game", PRIVATE_FEEDBACK_REPOSITORY: "owner/private" } as Env;
const id = "01234567-89ab-cdef-0123-456789abcdef";
const tag = "feedback-staging-public-2026-12-01";
const key = `github:owner/private:${tag}:${id}`;
const hash = "a".repeat(64);
const bytes = new Uint8Array([80, 75]);
const asset = { id: 12, name: `${id}.zip`, state: "uploaded", digest: `sha256:${hash}` };
const fetchMock = vi.fn();
const release = () => Response.json({ id: 7 });
const missing = () => new Response(null, { status: 404 });

beforeEach(() => {
  fetchMock.mockReset();
  installationToken.mockClear();
  vi.stubGlobal("fetch", fetchMock);
});
afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("private release bundle storage", () => {
  it("selects a stable UTC cohort/day tag and refuses missing or unsafe configuration", () => {
    const now = new Date("2026-12-01T23:55:00Z");
    expect(bundleKey(env, "public", id, now)).toBe(key);
    for (const repo of [undefined, "", "owner/game", "elsewhere/private", "owner/private?query=1"]) {
      expect(() => bundleKey({ ...env, PRIVATE_FEEDBACK_REPOSITORY: repo }, "public", id, now)).toThrow("github_unavailable");
    }
  });

  it("refuses a public repository before creating a release or uploading a ZIP", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: false }));
    await expect(storeGitHubBundle(env, key, bytes, hash)).rejects.toThrow("github_unavailable");
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(installationToken).toHaveBeenCalledWith(env, "owner/private", "contents");
  });

  it("creates a daily prerelease and uploads the raw ZIP to GitHub's upload host", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(missing())
      .mockResolvedValueOnce(release()).mockResolvedValueOnce(Response.json([]))
      .mockResolvedValueOnce(Response.json(asset, { status: 201 }));
    const link = await storeGitHubBundle(env, key, bytes, hash);
    expect(JSON.parse(fetchMock.mock.calls[2][1].body)).toMatchObject({ tag_name: tag, prerelease: true, make_latest: "false" });
    expect(fetchMock.mock.calls[4][0]).toBe(`https://uploads.github.com/repos/owner/private/releases/7/assets?name=${id}.zip`);
    expect(fetchMock.mock.calls[4][1]).toMatchObject({ body: bytes, method: "POST", redirect: "manual" });
    expect(fetchMock.mock.calls[4][1].headers.get("Content-Type")).toBe("application/zip");
    const body = issueBody({ report_id: id, message: "Test", bundle_sha256: hash, tester_id: "PUBLIC-ALPHA",
      build: { build_id: "build", commit_sha: "commit" }, game: { current_screen: "overworld" },
      runtime: { os_name: "Linux" } } as ReportMetadata, "2027-05-30", link);
    expect(body).toContain(`<!-- feedback-bundle:owner/private:12:${hash} -->`);
    expect(body).toContain(`https://github.com/owner/private/releases/download/${tag}/${id}.zip`);
    expect(body).not.toContain("repo-token");
  });

  it.each([301, 302, 303, 307, 308])("rejects a GitHub upload redirect (%d) without a second request", async (status) => {
    fetchMock.mockResolvedValueOnce(new Response(null, {
      status, headers: { Location: "https://elsewhere.example/receive" },
    }));
    await expect(githubFetch(env, { step: "asset_upload", upload: true }, "/repos/owner/private/releases/7/assets", "repo-token", {
      method: "POST", body: bytes, redirect: "follow",
    })).rejects.toMatchObject({ code: "github_unavailable", status: 502 });
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith(
      "https://uploads.github.com/repos/owner/private/releases/7/assets",
      expect.objectContaining({ method: "POST", body: bytes, redirect: "manual" }),
    );
  });

  it("logs a refused release creation, not the expected lookup miss or any request or response data", async () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(missing())
      .mockResolvedValueOnce(Response.json({ message: "private GitHub error details" }, {
        status: 403, headers: { "X-GitHub-Request-Id": "upstream-request" },
      }));
    await expect(storeGitHubBundle(env, key, bytes, hash)).rejects.toMatchObject({ code: "github_unavailable", status: 502 });
    expect(warning).toHaveBeenCalledExactlyOnceWith(JSON.stringify({
      event: "feedback_github_failure", github_step: "release_create", failure: "http", github_status: 403,
    }));
  });

  it("records a redirect status without logging its target", async () => {
    const warning = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    fetchMock.mockResolvedValueOnce(new Response(null, {
      status: 307, headers: { Location: "https://elsewhere.example/receive?private=detail" },
    }));
    await expect(storeGitHubBundle(env, key, bytes, hash)).rejects.toMatchObject({ code: "github_unavailable", status: 502 });
    expect(warning).toHaveBeenCalledExactlyOnceWith(JSON.stringify({
      event: "feedback_github_failure", github_step: "verify_private_repo", failure: "http", github_status: 307,
    }));
  });

  it("reconciles a concurrent release create and reuses a matching asset without overwriting", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(missing())
      .mockResolvedValueOnce(new Response(null, { status: 422 })).mockResolvedValueOnce(release())
      .mockResolvedValueOnce(Response.json([asset]));
    await expect(storeGitHubBundle(env, key, bytes, hash)).resolves.toMatchObject({ id: asset.id });
    expect(fetchMock).toHaveBeenCalledTimes(5);
  });

  it("does not attach a mismatched asset to an issue", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(release())
      .mockResolvedValueOnce(Response.json([asset]));
    await expect(storeGitHubBundle(env, key, bytes, "b".repeat(64))).rejects.toThrow("github_unavailable");
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("deletes a failed upload placeholder before retrying the UUID", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(release())
      .mockResolvedValueOnce(Response.json([{ ...asset, state: "starter" }]))
      .mockResolvedValueOnce(new Response(null, { status: 204 })).mockResolvedValueOnce(Response.json(asset));
    await expect(storeGitHubBundle(env, key, bytes, hash)).resolves.toMatchObject({ id: asset.id });
    expect(fetchMock.mock.calls[3][1].method).toBe("DELETE");
    expect(fetchMock.mock.calls[4][1].method).toBe("POST");
  });

  it("deletes only the named expired asset, and tolerates an already-deleted asset", async () => {
    fetchMock.mockResolvedValueOnce(Response.json({ private: true })).mockResolvedValueOnce(release())
      .mockResolvedValueOnce(Response.json([asset, { ...asset, id: 13, name: "another.zip" }]))
      .mockResolvedValueOnce(missing());
    await deleteGitHubBundles(env, [key]);
    expect(fetchMock).toHaveBeenCalledTimes(4);
    expect(fetchMock.mock.calls[3][0]).toBe("https://api.github.com/repos/owner/private/releases/assets/12");
    expect(fetchMock.mock.calls[3][1].method).toBe("DELETE");
  });
});
