# nflverse/actions

Shared GitHub Actions building blocks for nflverse data update workflows.
Instead of every data repo installing R and its packages on every run (60–110s
per job), jobs run in a prebuilt image and only refresh what is outdated.

| | |
|---|---|
| [`images/r-runner`](images/r-runner) | `ghcr.io/nflverse/r-runner`: R, gh, git, jq and the R packages the data repos use |
| [`setup`](setup) | Checkout + keep nflverse GitHub packages at HEAD + install missing deps / the repo itself |
| [`season-matrix`](season-matrix) | Current season and a JSON season array for job matrices, no R needed |
| [`commit-and-push`](commit-and-push) | Commit changed files and push, rebasing and retrying on concurrent pushes |
| [`upload-timestamps`](upload-timestamps) | Upload `timestamp.txt`/`.json` once per release, only if the run updated data in it |
| [`install-rclone`](install-rclone) | Pinned, checksum-verified rclone (Ubuntu's apt version fails on R2) |
| [`app-token`](app-token) | Short-lived token of the "nflverse actions" GitHub App, limited to the repos and permissions a step needs. Replaces the org PATs |
| [`enable-workflows`](.github/workflows/enable-workflows.yaml) | Daily job that re-enables scheduled workflows GitHub disabled for inactivity, replacing heartbeat commits |
| [`status-page`](.github/workflows/status-page.yaml) | Hourly [status page](https://status.nflverse.com/): every workflow that uses these actions, its recent runs, and which actions are used where |

Rollout status, open tasks and the repo migration plan: [ROLLOUT.md](ROLLOUT.md).

## Usage

```yaml
jobs:
  update:
    runs-on: ubuntu-latest
    container: ghcr.io/nflverse/r-runner:latest
    steps:
      # read-only token for private packages like nflapi. The repo needs
      # access to the org secret NFLVERSE_APP_PRIVATE_KEY.
      - id: token
        uses: nflverse/actions/app-token@v1
        with:
          client-id: ${{ vars.NFLVERSE_APP_CLIENT_ID }}
          private-key: ${{ secrets.NFLVERSE_APP_PRIVATE_KEY }}
          repositories: nflapi

      - uses: nflverse/actions/setup@v1
        with:
          packages: nflverse/nflreadr nflverse/nflverse-data nflverse/nflapi
          install-local: true
          github-pat: ${{ steps.token.outputs.token }}

      # write token for exactly the repos the job uploads to, minted after
      # setup (setup installs unpinned code from GitHub)
      - id: upload-token
        uses: nflverse/actions/app-token@v1
        with:
          client-id: ${{ vars.NFLVERSE_APP_CLIENT_ID }}
          private-key: ${{ secrets.NFLVERSE_APP_PRIVATE_KEY }}
          repositories: nflverse-data
          contents: write

      - name: Release data
        run: Rscript exec/update_data.R
        env:
          # upload token only on the step that uploads
          GH_TOKEN: ${{ steps.upload-token.outputs.token }}
```

Commit files a job produced (replaces the git config/add/commit/push steps):

```yaml
      - uses: nflverse/actions/commit-and-push@v1
        with:
          paths: released_games.csv
          message: Update released games
```

Release timestamps once per run, in a final job:

```yaml
  upload_timestamps:
    needs: [setup, update]
    if: ${{ !cancelled() && needs.setup.result == 'success' }}
    runs-on: ubuntu-latest
    steps:
      - id: token
        uses: nflverse/actions/app-token@v1
        with:
          client-id: ${{ vars.NFLVERSE_APP_CLIENT_ID }}
          private-key: ${{ secrets.NFLVERSE_APP_PRIVATE_KEY }}
          repositories: nflverse-data
          contents: write

      - uses: nflverse/actions/upload-timestamps@v1
        with:
          started-at: ${{ needs.setup.outputs.started_at }}
          token: ${{ steps.token.outputs.token }}
          releases: |
            nflverse/nflverse-data pbp
            nflverse/nflverse-data stats_player
```

Season matrix (replaces the R setup job that called `nflverse.workflows`):

```yaml
jobs:
  setup:
    runs-on: ubuntu-latest
    outputs:
      seasons: ${{ steps.seasons.outputs.seasons }}
    steps:
      - id: seasons
        uses: nflverse/actions/season-matrix@v1
        with:
          first-season: 2016
          season-rebuild: ${{ inputs.season_rebuild }}
          full-rebuild: ${{ inputs.full_rebuild }}

  update:
    needs: setup
    strategy:
      matrix:
        season: ${{ fromJson(needs.setup.outputs.seasons) }}
    # ...
```

## `app-token` inputs

| Input | Default | |
|---|---|---|
| `client-id`, `private-key` | | `vars.NFLVERSE_APP_CLIENT_ID`, `secrets.NFLVERSE_APP_PRIVATE_KEY` |
| `repositories` | `""` | nflverse repos the token can access, e.g. `nflapi, nfldx`. Empty: the current repo. `all`: every repo |
| `contents` | `read` | `read`, `write` (releases, pushes) or `""` |
| `actions` | `""` | `read`, `write` or `""` |

The token expires after one hour and is revoked when the job ends. A step
that runs longer, e.g. a release step that scrapes and uploads for over an
hour, needs its own token minted right before it. The action refuses to mint
a token without any permission input, which would get every permission of the
app.

The private key is an org secret visible to selected repos only: add a repo
there (org settings → Secrets → `NFLVERSE_APP_PRIVATE_KEY`) when it starts
using the app.

## `setup` inputs

| Input | Default | |
|---|---|---|
| `packages` | `""` | GitHub packages to keep at their latest commit: `owner/repo` or `pkg=owner/repo`, separated by whitespace or commas |
| `install-deps` | `true` | Install dependencies from the repo's `DESCRIPTION` that are missing from the image or too old |
| `install-local` | `false` | Install the checked out repo as a package (no dependencies) |
| `github-pat` | `github.token` | Token for the GitHub API and GitHub installs. Private packages need read access. **Never the upload token**: this step installs unpinned code |
| `checkout` | `true` | Run `actions/checkout` first |
| `ref`, `fetch-depth`, `checkout-token` | | Passed to `actions/checkout` |

For each package in `packages`, the action compares the installed commit
(`RemoteSha`) with GitHub HEAD. If they differ it installs the r-universe
binary, and if r-universe hasn't built HEAD yet (or doesn't have the package,
like private ones) it installs from GitHub with pak. The step never fails the
job: problems become warning annotations, and the job summary shows each
package's version and commit.

## Status page

<https://status.nflverse.com/> lists every workflow in a public
nflverse repo that uses `nflverse/actions/...`, rebuilt hourly by
[`status-page.yaml`](.github/workflows/status-page.yaml) (dispatched by
guga31bb's crontab, with a 3-hourly GitHub schedule as fallback):

- **Recent runs**: one line per workflow (two on phones): the last 20 runs (pull requests
  excluded), last run, who triggered it (GitHub schedule, or the person who
  dispatched or pushed, by first name for the logins in `PEOPLE` in the
  script) and median duration. "Needs attention first" puts workflows that
  fail, are disabled, or haven't run for much longer than usual ("quiet", at
  least 3 days) on top.
- **Usage by action**: which repos and workflows use each action, at which
  ref. Refs other than `vN` are highlighted, and actions nobody uses show up
  as unused.
- **Data releases**: every release tag of
  [nflverse-data](https://github.com/nflverse/nflverse-data/releases) with its
  newest file, number of datasets, latest season and the workflow that builds
  it, newest first.
  Which workflow builds which tag is kept by hand in `RELEASE_WORKFLOWS` in the
  script; add a line there when a workflow starts uploading to a new tag.
- **How to read this**: what each flag and column means.
- [`data.json`](https://status.nflverse.com/data.json) has all of it.

The page has the look and the menu of the
[nflverse website](https://github.com/nflverse/nflverse.github.io). The menu is a
copy (`HUB_BAR` in the script): when the website's menu changes, change it here too.
`HUB_URL` is the website's address.

Rows are grouped by repo (order: `REPOS_FIRST`, the rest alphabetically,
then `REPOS_LAST` in the script); switch to "Needs attention first" or filter with
the search box (<kbd>/</kbd> focuses it, all words must match). Quiet workflows
and those that never ran are hidden unless their checkbox next to the search box
is ticked, or they also have a worse flag such as failing. All of it ends up in
the URL, e.g. `?q=ftn&sort=attention&show=quiet,noruns`, so a view can be shared.

Nothing to register: a workflow shows up once it references an action here.
Private repos are skipped because the page is public. Workflows that use the
actions but don't update data (package checks such as R-CMD-check) can be left
out of the runs table with `WORKFLOWS_IGNORED` in the script; they still count
under "Usage by action".

**Discord alerts:** the build on main posts failing workflows and missed
scheduled starts to the nflverse Discord via the webhook in the
`DISCORD_WEBHOOK_URL` secret: 🔴 when a workflow starts failing, ⏰ when it
misses scheduled starts, 🔁 once a day while that goes on, ✅ once when it's
over. Nobody gets pinged. Missed starts are posted only when they leave the
data without a scheduled update for at least an hour (`MISSED_ALERT_GAP`):
one missed start of a workflow that runs every 15 minutes isn't posted (the
page still flags it), four in a row are; one missed start of an hourly or
daily workflow is. Workflows that missed the same starts (usually the server
skipping a minute) share one line.
Which failures were posted and when is kept under `alerts` in `data.json`,
so each build compares with the deployed one. If that can't be read, the
build skips the alerts, and the next one posts the current failures again as
new. A failed build of the status page itself is posted by its `report` job
(when the build before worked, then once a day). Pull requests and local
runs never post.

Link previews (Slack, Discord, social media) use the Open Graph tags in the
page head and the static 1200×630 card in
[`.github/status-page/social-card.png`](.github/status-page/social-card.png).
The run strips on it are decoration, not live data.

The page uses the fonts of the website, from
[`.github/status-page/fonts/`](.github/status-page/fonts), so that browsers
don't load them from Google.

**Previewing changes to the page:** render it from the live data, no token
and no API calls, then open it:

```sh
python3 .github/scripts/status_page.py --from https://status.nflverse.com/data.json
open _site/index.html
```

After the first run, `--from _site/data.json` re-renders from the local copy
(offline, instant). For fresh data, run it without `--from` and with
`GH_TOKEN=$(gh auth token)` (about 90s). Pull requests that change the page
also build it without deploying (artifact `github-pages` of the run).

## Dispatching from the droplet

Most data workflows are started by cron jobs on Ben's droplet. They run
[`droplet/gh-as-app`](droplet/gh-as-app) instead of plain `gh`, so the runs
are started by `nflverse-actions[bot]` and GitHub mails nobody about failures
(those go to Discord). It takes the same arguments as `gh` and mints a token
with only Actions: write on the repo given by `-R`:

```sh
gh-as-app workflow run update_data.yaml -R nflverse/nflverse-pbp
```

It needs a private key of the "nflverse actions" app at
`~/.config/nflverse-app/private-key.pem` (or `NFLVERSE_APP_KEY`). The droplet
has its own key, so it can be revoked in the app settings without touching
the workflows' `NFLVERSE_APP_PRIVATE_KEY`.

The dispatch lines sit in a marked `BEGIN nflverse` / `END nflverse` block of
the droplet's crontab. Every 15 minutes,
[`droplet/nflverse-crontab-sync`](droplet/nflverse-crontab-sync) publishes
that block as [`crontab`](https://github.com/nflverse/actions/blob/droplet-crontab/crontab)
on the orphan branch `droplet-crontab` (outside the "main" ruleset), without
private `##` notes and log redirects, and dispatches the status page when it
changed. It refuses to publish anything but comments and
`$GH workflow run <file> -R nflverse/<repo>` lines. The `# ...` comment above
a job is its public label: it says what runs, not when. The copy here is the
reference; the one that runs is `/home/ben/bin/nflverse-crontab-sync` on the
droplet.

## Rules

- **Set `shell: bash` in container jobs.** `run:` steps in a job with
  `container:` use `sh` by default, not bash. Add `defaults: run: shell: bash`
  to the workflow if a step uses bash syntax.
- **Only public packages in the image.** Private packages (nflapi, ngsscrapR,
  nflverse.espn, nfldx, ...) go into `packages` of the setup action. Put their
  dependencies into [`packages.txt`](images/r-runner/packages.txt) though, so
  installing them takes seconds.
- **Add a dependency the data repos share to `packages.txt`.** Rare,
  repo-specific dependencies don't need to be in the image: `install-deps`
  installs them at job time.
- **Callers only reference `nflverse/actions/...@v1`.** All third-party
  action versions (checkout, docker, ...) live in this repo and Dependabot
  bumps them here.

## Releases

Changes reach `main` only through PRs, and the PR check `all tests` has to
pass (ruleset "main").

`v1` is a moving tag. After merging a non-breaking change, run the
[Release](.github/workflows/release.yaml) workflow on main:

```sh
gh workflow run release.yaml -R nflverse/actions
```

It runs the full tests on main's HEAD and then moves `v1` there, so every
move is tested and logged. Nobody can push `v*` tags directly: the ruleset
"release tags" only lets the "nflverse actions" app change them, and the
workflow moves the tag with an app token. To undo a release, revert on main
and release again. Breaking
changes to inputs or outputs get `v2`: run the workflow with `tag: v2`.

### The image

`ghcr.io/nflverse/r-runner:latest` only ever points at an image that passed
the tests. [`build-r-runner.yaml`](.github/workflows/build-r-runner.yaml)
runs on changes to `images/r-runner`, weekly (Tuesday 06:17 UTC, for R patch
releases and new CRAN packages) and on manual trigger:

1. **build** pushes the new image as `candidate`.
2. **test** runs [`test.yaml`](.github/workflows/test.yaml) against it: all
   actions, plus a `consumers` job that installs and loads the GitHub
   packages and `DESCRIPTION` dependencies of every data repo. **Add a repo
   there when it starts using the image.**
3. **measure** compares pull and create times and size with the current
   `latest` (job summary). It doesn't block promotion.
4. **promote** tags the tested image `latest`, `YYYY-MM-DD` and the commit
   SHA. Nothing is promoted if a test fails: `latest` stays on the last good
   image and the run fails.

5. **cleanup** deletes test tags of closed PRs and deleted branches, and
   promoted images beyond the newest 8 besides `latest` (about two months of
   weekly builds), each with its two child manifests. Untagged leftovers go
   once they're a day old. See the plan without deleting:
   `GH_TOKEN=$(gh auth token) DRY_RUN=true python3 .github/scripts/cleanup_r_runner.py`

**Testing an image change before merging:** a PR from a branch in this repo
pushes `test-pr-<number>` and runs the tests and measure job against it. For
a Dependabot PR (read-only token) or any other branch, run the workflow with
workflow_dispatch on that branch: it pushes `test-<branch>`. Only main ever
promotes.

**Rolling back:** run "Build r-runner image" on main with `rollback-to` set
to an earlier date tag (e.g. `2026-11-24`) or commit SHA. `latest` points at
that image within seconds, no rebuild. The next build promotes a new image
again if its tests pass, so add a test for whatever broke (or disable the
workflow until it's fixed).

**R versions:** the base is pinned to the R minor version
(`rocker/r-ver:4.6`). Dependabot opens a PR for the next minor version,
which is tested like any other image change.
