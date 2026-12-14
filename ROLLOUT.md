# Rollout status

Moving nflverse data update workflows from `setup-r` + `setup-r-dependencies`
(60–110s setup per job) to `ghcr.io/nflverse/r-runner` + the actions in this
repo. Pattern first proven in nflverse-pbp #106/#107.

Last updated: 2026-12-06

## Decisions

- One central repo (this one). Callers only reference `nflverse/actions/<action>@v1`;
  third-party action versions live here, bumped by Dependabot.
- One **public** image. **No private packages in images** (GitHub Free plan:
  500 MB private package storage, the image is ~600 MB compressed). Private
  packages are installed at job time via `setup`'s `packages` input.
- Tokens come from the org-owned GitHub App "nflverse actions" via the
  `app-token` action (#1): short-lived, scoped per step to the repos and
  permissions it needs. Read-only for `setup` (private packages), write only
  on the step that uploads, minted after `setup`. No PATs left (their org
  secrets were deleted 2026-11-28).

## Done

- [x] Repo, r-runner image (built, public), `setup`, `season-matrix`,
      `commit-and-push`, `install-rclone`, `upload-timestamps`,
      `enable-workflows`, Dependabot, tests. Tagged `v1` at 1722d56.
- [x] Tests green on the runner and in the image. Setup in the image: 29–38s
      per job including the image pull.
- [x] PATs created 2026-11-27 (superseded by the app): `NFLVERSE_WORKFLOWS_TOKEN`
      (deleted, PAT revoked) and `NFLVERSE_READ_TOKEN` (org secret, Contents
      read on nflapi, ngsscrapR, nflverse-espn, nfldx). Both retired
      2026-11-28 (see Open).
- [x] `enable-workflows` dry run: token reads all 40 non-archived repos.
      nflverse-pff (stale since 2024) and NFLData.jl CompatHelper are disabled
      for inactivity and kept that way via `EXCLUDE`. Remove them there to
      revive them. The daily schedule is live.
- [x] Image safety (2026-11-27): only tested images become `latest`
      (candidate → tests incl. all consumer repos → promote), rollback via
      `rollback-to`, base pinned to R 4.6 with Dependabot. zstd layers.
- [x] Repo rules (2026-11-27): ruleset `main` (PR + required `all tests`, no
      force push, no bypass). `v1` moves only via the Release workflow.
- [x] GitHub App (2026-11-27, #1): org-owned "nflverse actions"
      (`nflverse-actions`, Contents r/w, Actions r/w, Metadata read, installed
      on all repos). `vars.NFLVERSE_APP_CLIENT_ID`, org secret
      `NFLVERSE_APP_PRIVATE_KEY` (visible to selected repos: actions). The
      `app-token` action mints scoped 1-hour tokens. `enable-workflows`,
      the tests and the Release workflow use it; `NFLVERSE_WORKFLOWS_TOKEN`
      deleted and its PAT revoked. tanho63's older "nflverse service app"
      (personal account, unused) uninstalled from the org and its unused
      `NFLVERSE_APP_ID` org secret deleted (2026-11-28). Deleting the app
      itself is up to tanho63.
- [x] Ruleset `release tags`: only the app can create, move or delete `v*`
      tags, i.e. only the Release workflow. Direct pushes are rejected
      (tested).
- [x] System libs (2026-11-27, #11): `libcurl4-openssl-dev libssl-dev
      libicu-dev` in the image plus `PKG_SYSREQS_UPDATE=false`. No more
      apt-get in jobs that build private packages from source. Setup in the
      consumer tests: pbp-internal 18 → 14s, players 18 → 15s, rosters
      33 → 24s.
- [x] Private package path tested (`setup-private` job): nflapi installed
      from GitHub at HEAD in 18s.
- [x] `upload-timestamps` tested 2026-11-27 (nflverse-pbp run 46053835741 from
      the PR #108 branch): 4 releases updated, only those with new files.

## Open

- [x] Migrate the data repos (table below, all done 2026-11-28) to the
      central jobs and app tokens, heartbeat workflows deleted. Release
      steps stay under 1 hour per token; long jobs were setup hangs
      everywhere except rotc player details (split, see gotchas).
- [x] Remaining PAT / `nflverse.workflows` uses (org-wide scan of all
      workflow files, 2026-11-28), all resolved 2026-11-28:
      - nflreadr R-CMD-check, test-coverage, pr-commands: `NFLVERSE_GH_TOKEN`
        env lines dropped (nflreadr#328). `tests/testthat/test-from_url.R`
        only reads public releases and passes with `gh::gh_token()`.
      - nfl4th `update_precompute`: migrated (nfl4th#65, table below).
      - nflverse-drivecharts `update_drivecharts`, nflverse-injurybot
        `update_injuries` (dispatch only, no recorded runs): workflows
        deleted (nflverse-drivecharts#2, nflverse-injurybot#1).
      - nflfastR-raw `run_patch` (disabled manually), nflverse-pff
        `update_players` (disabled for inactivity, `EXCLUDE`) still use
        `NFLVERSE_GH_TOKEN`: they fail if re-enabled after the revocation
        and need app tokens first.
- [x] PATs retired 2026-11-28 (#1): org secrets `NFLVERSE_READ_TOKEN` and
      `NFLVERSE_GH_TOKEN` deleted, `NFLVERSE_READ_TOKEN`'s PAT revoked.
      `NFLVERSE_GH_TOKEN` was tanho63's PAT: only they can revoke it.
- [x] `nflverse.workflows` R package retired 2026-11-28: no workflow calls
      it anymore, nflverse-workflows repo archived (read-only, unarchive to
      revive).
- [x] rotc player details split checked: the runs of 2026-11-29 and
      2026-12-06 succeeded (1h each).
- [ ] Checks: nfldata's first app-token upload at Lee's next games push.
- [x] rotc moved from GitHub schedules to guga's crontab (rotc#17): both
      workflows are dispatched by the crontab. See the rotc row below.

## How to migrate a repo

What every migration so far did, in this order. Each one is a PR in the data
repo plus a ROLLOUT.md update here (`main` is protected: PR + `all tests`).

1. **Local clone.** `git status`, stashes, unfinished merges. Don't touch
   work in progress: work in a fresh clone in the scratchpad instead and tell
   the user (ngs-data had an unfinished merge from August).
2. **Repo rules.** Default branch, allowed merge methods (some repos only
   allow squash), classic protection *and* rulesets
   (`gh api repos/nflverse/<repo>/rules/branches/<branch>`). A required
   review means the merge needs `--admin`.
3. **Read the workflows and scripts.** For each workflow: what it uploads
   where (`repo =` / `release_tag =` in `nflverse_save()` /
   `nflverse_upload()`; the default repo is nflverse-data), which secrets it
   needs, whether it commits files, whether anything reads private repos at
   runtime, and whether scripts use `pkgload::load_all()` or the installed
   package (`pkg::` → `install-local: true`).
4. **Job durations.** The longest jobs of the last runs, per step. So far
   every 20–50 min job was `setup-r` / `setup-r-dependencies` hanging, not
   the release step. Release steps over ~50 min need splitting (1-hour app
   tokens).
5. **Rewrite**, keeping workflow file names and dispatch inputs (guga's cron
   jobs dispatch them). Renames and merged workflows are fine: the user has
   access to guga's server and updates the crontab at merge time.
   - `container: ghcr.io/nflverse/r-runner:latest`, `nflverse/actions/setup@v1`
     with the GitHub packages (table below), `install-local` if needed.
   - Private packages: `app-token` with `repositories: <the private repos>`
     (contents read) → `setup`'s `github-pat`.
   - Upload: `app-token` with `contents: write` and exactly the repos it
     writes to, **after** `setup`, set as `GH_TOKEN` (plus `GITHUB_PAT` if
     piggyback or `gh::gh_token()` is used) **only on the release step**.
   - Other secrets only on the step that needs them. `permissions: contents:
     read` unless the job commits (then `contents: write` + `commit-and-push`).
   - Season matrices: `nflverse/actions/season-matrix` with the old
     first season (and `roster: true` where `get_current_season(roster = TRUE)`).
   - Crons off `:00`. Delete the heartbeat workflow and `.heartbeat`.
6. **Org secret visibility.** Add the repo to `NFLVERSE_APP_PRIVATE_KEY`:
   `gh api -X PUT orgs/nflverse/actions/secrets/NFLVERSE_APP_PRIVATE_KEY/repositories/<repo id>`.
7. **Commit and verify.** Stage everything (`git status`: first column), push,
   then check the PR's files on GitHub (`gh api repos/.../pulls/<n>/files`).
8. **Test run from the branch** (`gh workflow run <file> --ref <branch>`).
   Writes to real releases, so only with the user's go-ahead. Check: all jobs
   green, no annotations, uploads show `nflverse-actions[bot]` as uploader.
9. **Merge** (`--admin` only with the user's go-ahead). Then delete the
   heartbeat branch after checking it only has heartbeat commits
   (`gh api repos/<repo>/compare/<branch>...heartbeat`), and update the table
   below.

Template for an update job (see ngs-data `update_ngs.yaml` or
nflverse-players `update_players.yaml` for complete examples):

```yaml
    runs-on: ubuntu-latest
    container: ghcr.io/nflverse/r-runner:latest
    steps:
      - id: read-token            # only with private packages
        uses: nflverse/actions/app-token@v1
        with:
          client-id: ${{ vars.NFLVERSE_APP_CLIENT_ID }}
          private-key: ${{ secrets.NFLVERSE_APP_PRIVATE_KEY }}
          repositories: nflapi
      - uses: nflverse/actions/setup@v1
        with:
          packages: nflverse/nflapi nflverse/nflverse-data nflverse/nflreadr
          install-local: true
          github-pat: ${{ steps.read-token.outputs.token }}
      - id: upload-token
        uses: nflverse/actions/app-token@v1
        with:
          client-id: ${{ vars.NFLVERSE_APP_CLIENT_ID }}
          private-key: ${{ secrets.NFLVERSE_APP_PRIVATE_KEY }}
          repositories: nflverse-data   # exactly the repos it writes to
          contents: write
      - name: Release
        run: Rscript exec/update.R
        env:
          GH_TOKEN: ${{ steps.upload-token.outputs.token }}
```

## Repo migration order

Setup / total seconds from the latest successful run before migration.

| # | Repo / workflow | Setup / total | Packages for `setup` | Notes |
|---|---|---|---|---|
| 1 | nflverse-pbp `update_data`, `update_teams_color_logos` | 26–31 / 61–72 (own image already) | `nflverse/nflfastR nflverse/nflreadr nflverse/nflverse-data` | **Done** (#108, #109, 2026-11-27; jobs 53–70s, image pull + setup 27–40s). App tokens for all uploads (nflverse-data, nflverse-pbp), no PAT left. Old `nflverse-pbp` image package deleted |
| 2 | nflverse-pbp-internal `release_raw_pbp` (every 15 min), `refresh_raw_pbp` | 62 / 70 | `nflverse/nflapi nflverse/nflverse-data nflverse/nflreadr`, `install-local: true` | **Done** (nflverse-pbp-internal#2, 2026-11-27): ~40s per run (pull 13–21s, setup 18–21s incl. building nflapi). First repo on app tokens: read for nflapi in setup, write to nflverse-pbp only on the release step (uploads show as `nflverse-actions[bot]`). No PAT left |
| 3 | ngs-data `update_ngs` | 73–109 per job | `nflverse/nflverse-data nflverse/nflreadr` | **Done** (ngs-data#7, 2026-11-27): jobs 27–39s. The 25–54 min jobs were `setup-r` / `setup-r-dependencies` hanging, not the release step. App tokens: this repo (`ngs-season`) for the season jobs, nflverse-data (`nextgen_stats`) for combine |
| 3 | nflverse-players `update_players` | 64–96 per job, 12+ jobs | `nflverse/nflapi nflverse/nflverse-espn nflverse/nflverse-data nflverse/nflreadr nflverse/undercover`, `install-local: true` | **Done** (nflverse-players#33, 2026-11-27): 14 jobs at 44–65s, setup 15–22s. Long jobs (up to 33 min) were setup hangs. App tokens: read for nflapi/nflverse-espn, write to this repo (+ nflverse-data for `build_dataset`). R-CMD-check runs in the image without a token (the tests don't need the private packages; rcmdcheck, testthat and withr are in the image). Open: the test "manual overwrite is clean" fails on master (`inst/players_manual_overwrite.json` needs cleaning) |
| 3 | nflverse-ftn (4 workflows) | 81 / 91 | `nflverse/nflverse-data nflverse/nflreadr`, `install-local: true` | **Done** (nflverse-ftn#10, 2026-11-27): ~25s per run (was 80–94s, outliers up to 23 min). App tokens per workflow for nflverse-ftn (`raw`) and/or nflverse-data (`ftn_charting`, `pbp_participation`). Real job names. `rebuild` has never run: its token lasts 1 hour |
| 4 | nflverse-rosters `update_data` (rosters, injuries, depth charts) | 50–111 / 64–250 | `nflverse/nflapi nflverse/ngsscrapR nflverse/nflverse-espn nflverse/nflverse-players nflverse/nflverse-data nflverse/nflreadr` (DESCRIPTION deps, `setup` installs them) | **Done** (nflverse-rosters#105, 2026-11-28): one `update_data.yaml` replaces the three workflows, current season only, input `datasets` (all, rosters, injuries, depth_charts), `all` skips injuries Mar–Aug. One dispatch per day in guga's crontab, GitHub schedule off. Jobs 51–103s, run ~1:50. Read token nflapi/ngsscrapR/nflverse-espn, write nflverse-data. Dropped: officials (NGS 403 since 2026-09-03), NFL Data Exchange (dead; `NFLDX_*` secrets deleted), duplicate weekly roster upload. Stale `roster_2026.qs` / `depth_charts_2026.qs` deleted |
| 4 | nflverse-pfr `update_data` (snap counts, adv stats), `update_combine`, `update_draft_picks` | 58–92 / 65–416 | `nflverse/nflverse-data nflverse/nflreadr nflverse/undercover` (scripts use `pkgload::load_all()`, no `install-local`) | **Done** (nflverse-pfr#46, 2026-11-28): `update_data.yaml` replaces snap counts + adv stats, input `datasets` (all, snap_counts, adv_stats), dispatched every 6h in season by guga's crontab (GitHub schedule off). Jobs 54–117s, setup 18–19s. Write token nflverse-pfr (piggyback raw releases, `GITHUB_PAT`) + nflverse-data. Combine and draft picks: GitHub schedules removed, now dispatched by guga's crontab too, write nflverse-data; **untested, check at their first runs in 2027** (combine Mar 3, draft picks: Wednesdays in Jan, daily Feb 1–15). Season-level adv stats failed 2026-10-01 to 2026-11-28 (direct `rvest::read_html()` to PFR blocked on runners), fixed in nflverse-pfr#47 via ScrapeOps (+4 requests per run) |
| 4 | rotc `update_otc` (player IDs → contracts), `update_otc_player_details` | 62–85 / 106–9541 | `nflverse/nflverse-data nflverse/nflreadr`, `install-local: true` | **Done** (rotc#16, 2026-11-28): Player IDs and contracts are one workflow with two jobs (contracts reads the fresh `otc_players`). Jobs 40–66s. Player details scrapes 4,649 pages in about 1 h: split into scrape script (no token) → token → release script, first runs 2026-11-29 and 2026-12-06 succeeded. Write token nflverse-data only. GitHub schedules, which in November started a median 8.9 h (contracts) and 7.6 h (player details) late, up to 21 h, removed in rotc#17: guga's crontab dispatches player details weekly and contracts daily (times: status page), and `update_otc` also runs via `workflow_run` after each successful player details run on main. Separate `concurrency` groups per workflow. Deleted stale `otc_players.qs`, `historical_contracts.qs`, `historical_contracts.csv.gz` (2022) |
| 4 | espnscrapeR-data `update_qbr` | 60 / 128 | `jthomasmock/espnscrapeR nflverse/nflverse-data nflverse/nflreadr` | **Done** (espnscrapeR-data#8, 2026-11-28): 84s (setup 17s). GitHub schedule (no external dispatch), 09:17 UTC, fires hours late. Write token this repo (`raw_qbr`) + nflverse-data (`espn_data`). FPI/winrate workflow removed (dispatch only, no runs, data stops 2022). Expected log errors: HTTP 404 for playoff season totals and HTTP 500 for playoff weeks 1–4 until the playoffs start. Deleted stale `qbr_*_level.qs` Replaced by nflverse-qbr and archived (2026-12-14). |
| 4 | nfldata `release_games`, `release_trades` | 63 / 73 | `nflverse/nflverse-data nflverse/nflreadr` | **Done** (nfldata#50, 2026-11-28): runs 33–37s (setup 5–7s). Triggered by Lee's pushes of `data/games.rds` / `data/trades.csv` (no cron); releases queue via `concurrency`. Write token nflverse-data. Test dispatches found no changes, so **the first upload with the app token is Lee's next games push: check uploader in `schedules`**. Repo is 8.9 GB of history (current tree 11 MB): edit via `git clone --depth 1 --filter=blob:none --no-checkout` + `git sparse-checkout set --no-cone /.github/`; `setup` checks out depth 1 |
| 4 | nflverse-data `run_archive`, `run_s3_archive` | 37–1116 per job | `nflverse/nflreadr ropensci/piggyback`, `install-local: true` | **Done** (nflverse-data#111, 2026-11-28): archive 26 jobs ≤ 90s (the 40 min runs were setup hangs, archive steps ≤ 84s), 746 assets by `nflverse-actions[bot]`. Token: `nflverse-data-archives` contents write only, also reads the public nflverse-data. S3: no app token (`github.token` downloads), `install-rclone`, 177s for 950 files; R2 can return a transient 5xx, rclone's retry handles it. `test.yaml` removed |
| 5 | nfl4th `update_precompute` | 75 / 2672 (update script ~43 min, bootstrap) | `nflverse/nflverse-data nflverse/nflreadr`, `install-local: true` | **Done** (nfl4th#65, 2026-11-28): `season-matrix` (first season 2014) replaces `nflverse.workflows`, same inputs, `season_rebuild` now a string input (comma lists work in the dispatch form). Season job 33 min (setup 20s, `install-deps` adds xgboost), combine 42s. Uploads to its own release `nfl4th_infrastructure` with `GITHUB_TOKEN` (`contents: write` on the upload jobs): no app token, the job token outlives the ~40 min bootstrap. GitHub schedule (no external dispatch), 10:17 UTC Jan, Feb, Sep–Dec |
| 5 | nflverse-games `update_games` | – / 64–78 (new repo) | `nflverse/nflapi nflverse/nflverse-espn nflverse/nflverse-data nflverse/nflreadr` | **Done** (new repo, 2026-12-01, built on the image and actions from the start): jobs 64–78s, setup 18s. Read token nflapi/nflverse-espn for setup, then `GITHUB_TOKEN` for its own releases; write token of the app only for `commit-and-push` (main only accepts commits that passed the check, except the app's). Dispatched from the crontab of a server (nflverse-games#13). Needs `pdftools` (Suggests), in the image since actions#36 |
| 5 | nflverse-qbr `update_qbr` | 13 / 49–60 (new repo) | `nflverse.espn=nflverse/nflverse-espn nflversedata=nflverse/nflverse-data nflverse/nflreadr` | **Done** (new repo, 2026-12-14): replaces espnscrapeR-data `update_qbr`, same files in `espn_data`. Dispatched by the droplet at 07:00 and 15:00 ET (Sep–Feb). Read token nflverse-espn, write token nflverse-data. Full rebuild of 2006–2026 in 49s. |

## Gotchas learned

- `run:` steps in container jobs use `sh`, not bash: set
  `defaults: run: shell: bash` when using bash syntax.
- The image is public: no `credentials:` block needed on `container:`.
- pak drops `RemoteSha` for repo installs; the Dockerfile reinstalls
  r-universe packages with `install.packages()` to keep the commit, which
  `setup` compares with GitHub HEAD. The image build fails if that breaks.
- `setup` never fails the job; problems are warning annotations plus a job
  summary table. A failing update script after it is the real signal.
- pak updates already installed system requirements on CI (`CI=true`):
  apt-get update + install in every source build, even with nothing
  missing. The image sets `PKG_SYSREQS_UPDATE=false`; missing ones are
  still installed.
- Many data repos have a repository ruleset "protecc" (1 approval
  required, admins may bypass) besides or instead of classic branch
  protection. Check `gh api repos/nflverse/<repo>/rules/branches/<branch>`,
  not only `.../branches/<branch>/protection`, before planning a merge.
- Most data workflows are started by guga31bb's cron jobs via
  `gh workflow run` (GitHub's schedules are unreliable), so runs show up as
  `workflow_dispatch`. When a migration renames a workflow or changes its
  inputs, the crontab on guga's server needs updating (the user has access).
  GitHub's schedule on top of that only duplicates runs, hours late: comment
  it out. rotc (on GitHub schedules all of 2026) measured how late: median
  delay about 1 h in February, 9 h in November and December, up to 21 h,
  while every run started within seconds of its trigger (the delay is
  GitHub's scheduler, not runners). Moving the cron off `:00` didn't help.
- A workflow file that isn't on the default branch yet can't be dispatched
  (`gh workflow run --ref <branch>` only works for registered workflows). To
  test a new or renamed workflow, add a temporary `push: branches: [<branch>]`
  trigger, push, then revert it and squash-merge.
- Jobs that run longer than an hour before uploading (rotc player details):
  split the script so the upload token is minted after the long part.
- zsh (the local shell) doesn't word-split unquoted variables: loop over
  literal values or arrays, not `for x in $list` / `set -- $pair`.
- `nflverse_save()` no longer writes `.qs`. Current-season `.qs` assets go
  stale; delete them during the migration (older seasons are unchanged).
- `GITHUB_PAT` for `setup` must never be the upload token: `setup` installs
  unpinned GitHub code.
- Org is on GitHub Free: 20 concurrent jobs org-wide, so keep jobs
  short. Offset crons (not `:00`) didn't reduce rotc's schedule delays.
