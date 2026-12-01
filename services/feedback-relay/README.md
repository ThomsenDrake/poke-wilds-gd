# Playtest feedback relay

Cloudflare Worker that accepts anonymous alpha and legacy invited reports, stores
the validated ZIP as a private GitHub release asset, and opens one public issue
through a repository-scoped GitHub App. The game never receives GitHub credentials.
GitHub requests refuse redirects with HTTP 502; the relay never forwards tokens
or bundle bytes to redirect targets.
In Workers Logs, filter for `event = feedback_github_failure` and inspect
`github_step`, `failure`, and `github_status` (when GitHub returned a status).
These events exclude URLs, credentials, report data, and response bodies.

Production and staging are already provisioned. Their successful end-to-end
canaries created issues #32 and #33, which were closed after verification.
The repository workflow now deploys relay changes through staging and production;
it does not create or rerun canary issues.

## Automated deployment

`.github/workflows/feedback-relay-deploy.yml` owns the deployment sequence. Pull
requests changing this service run `npm ci`, `npm run check`, and staging plus
production Wrangler dry-runs without Cloudflare credentials. A push to `main`
changing this directory runs the same validation, then:

1. applies pending D1 migrations and deploys through `feedback-staging`;
2. reads Wrangler's structured deployment output, probes the target Wrangler
   actually deployed, and verifies `/healthz` reports that exact Worker version,
   environment `staging`, and schema 1;
3. applies pending D1 migrations and deploys through `feedback-production`; and
4. verifies the corresponding production health contract.

Pushes and dispatches of `main` share one non-cancelling deployment concurrency
group, so migration/deploy runs do not overlap. Pull-request and non-main dispatch
validation use separate PR/ref groups and cannot replace a queued deployment. The
workflow passes `--strict` and `--keep-vars`: risky configuration drift refuses
deployment, while dashboard-managed non-secret vars remain intact. Worker secrets
are not replaced or copied into GitHub. The Cloudflare CI credential is scoped to
the four migration/deploy steps; lockfile installation, checks, dry-runs, and health
probes cannot read it. Each deploy tags the Worker version with `GITHUB_SHA`;
the health probe requires the Worker's version-metadata binding to return that
tag and the same version ID recorded by Wrangler's structured deploy output.
A local `wrangler deploy` that omits `--tag <git-sha>` publishes a Worker
whose `/healthz` `version_tag` is empty. `playtest-release` then refuses,
because it requires `version_tag` to contain the latest relay-touching
commit. Recover by dispatching `feedback-relay-deploy` on `main`, or by
pushing another relay-path change to `main`. Do not retag production with
an untagged local deploy.
Third-party GitHub Actions are pinned to full commit SHAs; dependency installation
continues to use the committed npm lockfile.

Each GitHub environment defines `CLOUDFLARE_ACCOUNT_ID` and a least-privilege
`CLOUDFLARE_API_TOKEN` restricted to this Cloudflare account with Account Settings
Read plus Workers Scripts, D1, Workers R2 Storage, and Workers Observability Edit
access. Never add `GITHUB_PRIVATE_KEY`, `ADMIN_TOKEN`, invite tokens, or build
metadata to GitHub Actions. A `workflow_dispatch` of `main` provides the same
staging-first recovery path when a deployment must be rerun without a source
change; dispatches of any other ref validate but cannot deploy.

D1 migrations in this service must use expand/contract sequencing: a migration
applied before a Worker deployment remains compatible with the currently running
Worker if that deployment refuses or fails.

## Provisioning

1. Create production and staging D1 databases and R2 buckets, then bind their
   IDs and names in `wrangler.jsonc`.
2. Apply `migrations/0001_initial.sql` with `wrangler d1 migrations apply` for
   each environment.
3. Before merging this change, create **private** `ThomsenDrake/poke-wilds-feedback`
   with an initial commit on its default branch. Keep releases mutable (immutable
   releases would prevent expiry); do not make the repository public or rename it
   while it holds reports. Restrict read access to maintainers and the Cursor
   runtime identity. `PRIVATE_FEEDBACK_REPOSITORY` configures the repo separately
   for staging and production in `wrangler.jsonc`. They default to the same repo
   with distinct release tags.
4. Add repository **Contents: read and write** to the existing GitHub App, keep
   **Issues: read and write** and **Metadata: read**, and accept the new permission
   on its existing installation. Select both the game and private feedback repos
   in that installation. The Worker requests a short-lived token limited to
   issue creation on the game repo and a separate token limited to asset storage on
   the private repo. No new PAT or Worker secret is required.
5. Keep the existing `GITHUB_APP_ID`, `GITHUB_INSTALLATION_ID`,
   `GITHUB_PRIVATE_KEY` (unencrypted PKCS#8), and `ADMIN_TOKEN` secrets.
   If provisioning or rotating any existing secret, run
   `npx wrangler secret put <NAME> --env staging` for staging and
   `npx wrangler secret put <NAME>` for production from this directory; enter
   values at the prompt. Never place values in this repo.
6. Pre-create the `playtest-feedback` and `needs-triage` labels if missing.
   The merge triggers `feedback-relay-deploy`; have the maintainer authorize
   staging, verify feedback and private read access with an approved canary,
   then allow production. If the deployment needs a rerun, dispatch the workflow
   on `main` so its health verification sees the exact deployed version tag.

The provisioned Workers are:

- Production: `https://poke-wilds-feedback-relay.drake-t.workers.dev`
- Staging: `https://poke-wilds-feedback-relay-staging.drake-t.workers.dev`

Set the R2 lifecycle on both buckets as defense in depth after bucket creation
(the scheduled handler also expires D1-linked objects):

```bash
npx wrangler r2 bucket lifecycle add poke-wilds-feedback-private feedback-artifacts-180d reports/ --expire-days 180 --abort-multipart-days 1
npx wrangler r2 bucket lifecycle add poke-wilds-feedback-private-staging feedback-artifacts-180d reports/ --expire-days 180 --abort-multipart-days 1
```

One private prerelease per environment, cohort, and UTC admission day keeps
release creation out of the per-report path. The 200-report daily cohort quota
keeps each release under GitHub's 1,000-assets limit. The report UUID names the
asset and the Worker checks its SHA-256 before issue creation and on retry.
Existing receipts keep their original R2 storage and admin downloads; R2 also
still serves updater artifacts, and the admin token still protects publisher
and invite administration. New bundles are read with GitHub access:

```sh
python3 tools/fetch_feedback_report.py <issue-url>
```

Use an authenticated `gh` session whose account can read the private repo
(or a repository-restricted Contents: read token for the Cursor runtime).
The fetch tool uses the private repository named in the issue marker, including
for reports stored before a repository change. Use `--repo OWNER/REPO` only to
require a specific repository.

The daily cron claims expired rows in 100-row pages, deletes GitHub release
assets or legacy R2 objects, then marks those rows expired. Before deploying
GitHub-backed storage, verify that the account uses Workers Paid and has not
set a lower subrequest limit: a full page can require 100 asset DELETE requests
plus GitHub lookups, which exceeds Workers Free's 50 external subrequests per
invocation. If the App loses
access to a former storage repository, the cron logs that repository and
finalizes its rows so they don't block other deletions. Restore access and
delete any remaining expired assets in that repository manually. The cron leaves empty
release/tag metadata. Interrupted claims retry on the next run; a full tenth
page emits aggregate capacity telemetry. Monitor that telemetry and cleanup
errors: GitHub assets have no separate lifecycle backstop. R2's existing
lifecycle remains in place for legacy reports. Terminal report IDs cannot
be resurrected by a late retry.
Worker logs contain identifiers, sizes, status, issue numbers, and aggregate cleanup
counts only.

Report uploads are invite-authorized and rate-limited before their multipart bodies
are read. The relay streams a hard body cap, validates only the EOCD-declared ZIP
directory and matching local headers before decompression, and compares all private
manifest identity and capture fields to the upload envelope. Public issues expose no
party, tile, area, time, battle, save, trace, screenshot, or diagnostics data.
