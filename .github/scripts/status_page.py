#!/usr/bin/env python3
"""Build the status page: which workflows use nflverse/actions, and how their
recent runs went.

Scans .github/workflows/ of every public, non-archived nflverse repo for
`uses: nflverse/actions/...@<ref>` and, for every workflow that has one,
reads its recent runs. Also lists the release tags of DATA_REPO with the
date of their newest file, and which workflow builds each one
(RELEASE_WORKFLOWS), and the update schedule: the cron jobs of the
droplet's crontab, published by droplet/nflverse-crontab-sync to the branch
SCHEDULE_BRANCH, plus the GitHub `cron:` schedules left in the workflows.
Writes OUT_DIR/index.html (the page) and OUT_DIR/data.json (everything the
page shows).

Private repos are skipped on purpose: the page is public.

Env: GH_TOKEN (contents and actions read on the org's repos), OUT_DIR
(default _site), RUNS (runs per workflow, default 20), DISCORD_WEBHOOK_URL
(post failing workflows and missed starts to Discord, see "alerts" below;
unset: no posts).

Local preview, see the README ("Status page"):
  python3 .github/scripts/status_page.py --from https://status.nflverse.com/data.json
renders the page from existing data, without a token or API calls, so
changes to the page show up in a second. Without --from it fetches
everything (GH_TOKEN=$(gh auth token)).
"""

import argparse
import html
import http.client
import json
import os
import re
import shutil
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ORG = "nflverse"
TOKEN = os.environ.get("GH_TOKEN")
OUT_DIR = Path(os.environ.get("OUT_DIR", "_site"))
RUNS = int(os.environ.get("RUNS", "20"))
SELF = os.environ.get("GITHUB_REPOSITORY", f"{ORG}/actions")
# Where GitHub Pages serves the page (custom domain, set in the repo's Pages
# settings); link previews need absolute URLs
PAGE_URL = "https://status.nflverse.com/"
# The nflverse website, whose look and menu this page has (nflverse/nflverse.github.io).
# https://nflverse.com once the domain points there.
HUB_URL = "https://nflverse.github.io"
# The data repo whose releases the load_*() functions read
DATA_REPO = f"{ORG}/nflverse-data"
# Which workflow builds which release tag of DATA_REPO, as repo/workflow file.
# Kept by hand: the uploads happen in R code, not in the workflow files, and
# run times can't tell apart workflows that the same cron starts together.
# A tag missing here shows up as "no workflow".
RELEASE_WORKFLOWS = {
    "pbp": "nflverse-pbp/update_data.yaml",
    "stats_player": "nflverse-pbp/update_data.yaml",
    "stats_team": "nflverse-pbp/update_data.yaml",
    "pbp_participation": "nflverse-ftn/update_participation.yaml",
    "ftn_charting": "nflverse-ftn/update_ftn.yaml",
    "pfr_advstats": "nflverse-pfr/update_data.yaml",
    "snap_counts": "nflverse-pfr/update_data.yaml",
    "draft_picks": "nflverse-pfr/update_draft_picks.yaml",
    "combine": "nflverse-pfr/update_combine.yaml",
    "rosters": "nflverse-rosters/update_data.yaml",
    "weekly_rosters": "nflverse-rosters/update_data.yaml",
    "injuries": "nflverse-rosters/update_data.yaml",
    "depth_charts": "nflverse-rosters/update_data.yaml",
    # From the gamebooks that nflverse-pbp/update_data.yaml stores in nflapi
    "officials": "nflverse-rosters/update_data.yaml",
    "players": "nflverse-players/update_players.yaml",
    "players_components": "nflverse-players/update_players.yaml",
    "nextgen_stats": "ngs-data/update_ngs.yaml",
    "contracts": "rotc/update_otc.yaml",
    "schedules": "nfldata/release_games.yml",
    "trades": "nfldata/release_trades.yml",
    "espn_data": "nflverse-qbr/update_qbr.yaml",
}
# Release tags left off the page
RELEASES_IGNORED = {"test"}
# Workflows (repo/workflow file) left out of the runs table: they use
# nflverse/actions but don't update data, such as package checks. They still
# count in "Usage by action", since a change to an action affects them too.
WORKFLOWS_IGNORED = {"nflverse-players/R-CMD-check.yaml"}
SEASON = re.compile(r"(?<!\d)((?:19|20)\d\d)(?!\d)")

ROOT = Path(__file__).resolve().parents[2]
# Logo, favicons (from nflverse/nflverse) and the 1200x630 social preview
# card (social-card.png), copied next to index.html
ASSETS = ROOT / ".github" / "status-page"

# The droplet's crontab (its nflverse block), published by
# droplet/nflverse-crontab-sync as the file "crontab" on this branch of SELF
SCHEDULE_BRANCH = "droplet-crontab"
# "<5 cron fields> gh workflow run <file> -R <owner>/<repo>"
CRON_JOB = re.compile(
    r"^(?P<cron>(?:\S+\s+){4}\S+)\s+gh workflow run (?P<file>\S+) -R (?P<repo>[\w.-]+/[\w.-]+)$"
)
# A workflow's own schedule: "- cron: '...'" (commented-out lines don't match)
GH_CRON = re.compile(r"^\s*-\s*cron:\s*['\"]([^'\"]+)['\"]", re.M)

USES = re.compile(
    r"^\s*(?:-\s+)?uses:\s*['\"]?nflverse/actions/([^@\s'\"]+)@([^\s'\"#]+)"
)

NOW = datetime.now(timezone.utc)
warnings = []


def warn(msg):
    warnings.append(msg)
    print(f"::warning::{msg}", file=sys.stderr)


def request(path, raw=False):
    if not TOKEN:
        sys.exit("GH_TOKEN is not set. Use --from to render from existing data.")
    url = path if path.startswith("https://") else f"https://api.github.com/{path}"
    accept = "application/vnd.github.raw" if raw else "application/vnd.github+json"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
                return (body.decode() if raw else json.loads(body)), resp.headers
        except urllib.error.HTTPError as e:
            if e.code >= 500 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
        except (OSError, http.client.HTTPException):
            # Dropped connections, timeouts and DNS errors (URLError,
            # RemoteDisconnected, TimeoutError) and truncated bodies.
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise


def get(path, raw=False):
    return request(path, raw)[0]


def paginate(path, key=None):
    url = path
    while url:
        data, headers = request(url)
        yield from (data[key] if key else data)
        m = re.search(r'<([^>]+)>;\s*rel="next"', headers.get("Link", ""))
        url = m.group(1) if m else None


def ts(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def iso(d):
    return d.strftime("%Y-%m-%dT%H:%M:%SZ") if d else None


# --- inventory --------------------------------------------------------------


def scan_workflow(text):
    """`uses:` of nflverse/actions in a workflow file."""
    uses = []
    for line in text.splitlines():
        m = USES.match(line)
        if m:
            uses.append({"action": m.group(1).rstrip("/"), "ref": m.group(2)})
    return uses


def inventory():
    repos = [
        r
        for r in paginate(f"orgs/{ORG}/repos?type=all&per_page=100")
        if not r["archived"] and r["visibility"] == "public"
    ]
    found = []
    for repo in sorted(repos, key=lambda r: r["name"].lower()):
        name = repo["full_name"]
        try:
            files = get(f"repos/{name}/contents/.github/workflows")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                warn(f"Can't list workflows of {name}: HTTP {e.code}")
            continue
        for f in files:
            if f["type"] != "file" or not f["name"].endswith((".yml", ".yaml")):
                continue
            try:
                text = get(
                    f"repos/{name}/contents/{urllib.parse.quote(f['path'])}", raw=True
                )
            except urllib.error.HTTPError as e:
                warn(f"Can't read {name}/{f['path']}: HTTP {e.code}")
                continue
            uses = scan_workflow(text)
            if uses:
                found.append(
                    {
                        "repo": name,
                        "path": f["path"],
                        "file": f["name"],
                        "uses": uses,
                        "crons": GH_CRON.findall(text),
                    }
                )
    return len(repos), found


# --- runs -------------------------------------------------------------------


def run_summary(r):
    started, updated = ts(r.get("run_started_at")), ts(r.get("updated_at"))
    done = r["status"] == "completed"
    # updated_at moves when GitHub touches an old run later (log or artifact
    # expiry), months after it finished. Jobs can't run longer than 6h, so
    # anything over a day isn't the run's duration.
    if done and started and updated and updated - started > timedelta(days=1):
        done = False
    return {
        "id": r["id"],
        "url": r["html_url"],
        "event": r["event"],
        # Who started it (for a dispatch: whose token or click)
        "actor": (r.get("triggering_actor") or r.get("actor") or {}).get("login"),
        "branch": r.get("head_branch"),
        "attempt": r.get("run_attempt", 1),
        "status": r["status"],
        "conclusion": r.get("conclusion"),
        "created_at": r["created_at"],
        "duration_s": int((updated - started).total_seconds())
        if done and started and updated
        else None,
    }


def health(w):
    runs = w["runs"]
    done = [r for r in runs if r["status"] == "completed"]
    flags = []
    if w["state"] != "active":
        flags.append("disabled")
    if done and done[0]["conclusion"] not in ("success", "skipped", "neutral"):
        if done[0]["conclusion"] != "cancelled":
            flags.append("failing")
    # "quiet": the last run is long overdue compared to how often it usually
    # runs, and at least 3 days. Off-season workflows show up here too, so
    # it's a hint, not an error.
    if len(runs) >= 5:
        created = [ts(r["created_at"]) for r in runs]
        gaps = [(a - b).total_seconds() for a, b in zip(created, created[1:])]
        typical = statistics.median(gaps)
        if (NOW - created[0]).total_seconds() > max(3 * typical, 3 * 86400):
            flags.append("quiet")
    elif not runs:
        flags.append("no runs")
    return flags


PR_EVENTS = {"pull_request", "pull_request_target", "merge_group"}


def collect(workflows):
    for w in workflows:
        repo = w["repo"]
        try:
            meta = get(f"repos/{repo}/actions/workflows/{w['file']}")
            # exclude_pull_requests only empties each run's pull_requests
            # field; pull request runs still come back. Fetch more and drop
            # them here.
            runs = get(
                f"repos/{repo}/actions/workflows/{w['file']}/runs"
                f"?per_page=100&exclude_pull_requests=true"
            )["workflow_runs"]
            runs = [r for r in runs if r["event"] not in PR_EVENTS][:RUNS]
        except urllib.error.HTTPError as e:
            warn(f"Can't read runs of {repo}/{w['path']}: HTTP {e.code}")
            meta, runs = {"name": w["file"], "state": "unknown"}, []
        w["name"] = meta.get("name") or w["file"]
        w["state"] = meta.get("state", "unknown")
        w["url"] = f"https://github.com/{repo}/actions/workflows/{w['file']}"
        w["runs"] = [run_summary(r) for r in runs]

        ok = [r for r in w["runs"] if r["conclusion"] == "success"]
        durations = [r["duration_s"] for r in ok if r["duration_s"] is not None]
        w["last_success"] = ok[0]["created_at"] if ok else None
        w["median_duration_s"] = int(statistics.median(durations)) if durations else None

        w["flags"] = health(w)
    return workflows


def usage(workflows):
    local = sorted(
        p.parent.name for p in ROOT.glob("*/action.y*ml") if p.parent.is_dir()
    )
    by_action = {a: [] for a in local}
    for w in workflows:
        seen = set()
        for u in w["uses"]:
            key = (u["action"], u["ref"])
            if key in seen:
                continue
            seen.add(key)
            by_action.setdefault(u["action"], []).append(
                {"repo": w["repo"], "path": w["path"], "ref": u["ref"]}
            )
    return {a: by_action[a] for a in sorted(by_action)}


def releases(workflows):
    """Release tags of DATA_REPO, newest first, with the workflow that
    builds each. The timestamp files the uploads add don't count as data."""
    by_key = {wf_key(w): w for w in workflows}
    try:
        tags = list(paginate(f"repos/{DATA_REPO}/releases?per_page=100"))
    except urllib.error.HTTPError as e:
        warn(f"Can't read releases of {DATA_REPO}: HTTP {e.code}")
        return []
    out = []
    for r in tags:
        if r["tag_name"] in RELEASES_IGNORED or r["draft"]:
            continue
        files = [a for a in r["assets"] if not a["name"].startswith("timestamp.")]
        newest = max((ts(a["updated_at"]) for a in files), default=None)
        # Latest season among the files of the last upload (within a week of
        # the newest), so old per-season files next to combined ones don't
        # count
        recent = [a for a in files if newest - ts(a["updated_at"]) < timedelta(days=7)]
        seasons = [int(y) for a in recent for y in SEASON.findall(a["name"])]
        key = RELEASE_WORKFLOWS.get(r["tag_name"])
        w = by_key.get(key)
        if key and not w:
            warn(f"Release {r['tag_name']}: workflow {key} doesn't use {SELF} or doesn't exist")
        # No "stale" flag from comparing with the workflow's runs: workflows
        # skip the upload when nothing changed (no new games, same trades)
        flags = [] if files else ["empty"]
        out.append({
            "tag": r["tag_name"],
            "url": r["html_url"],
            "description": (r.get("body") or "").strip().split("\n")[0][:200],
            # One per dataset, not per format: pbp_2026.rds, .csv, .parquet,
            # ... count once
            "datasets": len({a["name"].split(".", 1)[0] for a in files}),
            "newest_file": iso(newest) if newest else None,
            "season": max(seasons, default=None),
            "downloads": sum(a["download_count"] for a in files),
            "workflow": key,
            "flags": flags,
        })
    return sorted(out, key=lambda x: x["newest_file"] or "", reverse=True)


# --- schedule ---------------------------------------------------------------


def parse_crontab(text):
    """The published crontab -> (CRON_TZ, jobs). The comment line right above
    a job is its label (what it updates)."""
    tz, jobs, label = "UTC", [], None
    for n, line in enumerate(text.splitlines(), start=1):
        s = line.strip()
        if not s:
            label = None
            continue
        if s.startswith("CRON_TZ="):
            tz = s.split("=", 1)[1].strip()
            continue
        if s.startswith("#"):
            label = s.lstrip("#").strip() or None
            continue
        m = CRON_JOB.match(s)
        if not m:
            warn(f"Schedule: can't read line {n} of the crontab")
            label = None
            continue
        jobs.append(
            {
                "cron": " ".join(m["cron"].split()),
                "repo": m["repo"],
                "file": m["file"],
                "label": label,
                "source": "cron",
            }
        )
        label = None
    return tz, jobs


def schedule(workflows):
    """When each workflow runs: the droplet's cron jobs (in its CRON_TZ) and
    the GitHub schedules still in the workflow files (always UTC)."""
    try:
        commits = get(f"repos/{SELF}/commits?sha={SCHEDULE_BRANCH}&per_page=30")
        text = get(f"repos/{SELF}/contents/crontab?ref={commits[0]['sha']}", raw=True)
    except (urllib.error.HTTPError, IndexError) as err:
        warn(f"Can't read the crontab on branch {SCHEDULE_BRANCH} of {SELF}: {err}")
        return None
    tz, jobs = parse_crontab(text)
    job_since(tz, jobs, commits)
    for w in workflows:
        for cron in w.get("crons", []):
            jobs.append(
                {
                    "cron": " ".join(cron.split()),
                    "repo": w["repo"],
                    "file": w["file"],
                    "label": None,
                    "source": "github",
                }
            )
    changed_at = commits[0]["commit"]["committer"]["date"]
    check_missed(workflows, tz, jobs)
    return {
        "tz": tz,
        "url": f"https://github.com/{SELF}/blob/{SCHEDULE_BRANCH}/crontab",
        "changed_at": changed_at,
        "jobs": jobs,
    }


# --- missed runs ------------------------------------------------------------

# How far back scheduled starts are checked, how long after a start its run
# may be created (dispatches show up within seconds), and how old a start
# must be before it counts (its run may not exist yet)
MISSED_WINDOW = timedelta(hours=24)
MISSED_TOLERANCE = timedelta(minutes=10)
MISSED_GRACE = timedelta(minutes=10)
# Missed starts go to Discord only when they leave the data without a
# scheduled update for at least this long: from the first start of a row of
# missed ones to the next scheduled start after that row. One missed start of
# a workflow that runs every 15 minutes doesn't alert (e.g. the minute the
# crontab is edited), four in a row do; one missed start of an hourly or daily
# workflow does. The page shows every missed start either way.
MISSED_ALERT_GAP = timedelta(hours=1)


def cron_field(spec, lo, hi):
    """The values of one cron field, e.g. "*/15", "1,7,13,19" or "9-12"."""
    values = set()
    for part in spec.split(","):
        rng, _, step = part.partition("/")
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = map(int, rng.split("-"))
        else:
            a = int(rng)
            b = hi if step else a
        values.update(range(a, b + 1, int(step or 1)))
    return values


def cron_starts(cron, tz, start, end):
    """Start times of a cron line in [start, end), as cron(8) runs it: in
    time zone tz, day-of-month and day-of-week ORed when both are
    restricted. A wall-clock time that repeats when daylight saving time
    ends counts once, like cron runs it once."""
    f = cron.split()
    minute, hour = cron_field(f[0], 0, 59), cron_field(f[1], 0, 23)
    dom, month = cron_field(f[2], 1, 31), cron_field(f[3], 1, 12)
    dow = {d % 7 for d in cron_field(f[4], 0, 7)}
    either = f[2] != "*" and f[4] != "*"
    zone = ZoneInfo(tz)
    out, seen = [], set()
    t = start.replace(minute=0, second=0, microsecond=0)
    while t < end:
        local = t.astimezone(zone)
        day_ok = (local.day in dom) or (local.isoweekday() % 7 in dow) if either else (
            local.day in dom and local.isoweekday() % 7 in dow
        )
        if local.month in month and local.hour in hour and day_ok:
            for m in sorted(minute):
                at = t + timedelta(minutes=m - local.minute)
                wall = (local.date(), local.hour, m)
                if start <= at < end and wall not in seen:
                    seen.add(wall)
                    out.append(at)
        t += timedelta(hours=1)
    return out


def job_since(tz, jobs, commits):
    """Since when each cron job has been in the crontab without a break, as
    far back as MISSED_WINDOW: walks the branch's commits (newest first) and
    reads the older versions. A change to one line doesn't reset the others.
    Sets job["since"]; None for jobs that aren't cron jobs."""
    key = lambda j: (j["cron"], j["repo"], j["file"])
    cron = [j for j in jobs if j["source"] == "cron"]
    since = {key(j): ts(commits[0]["commit"]["committer"]["date"]) for j in cron}
    alive = set(since)
    for c in commits[1:]:
        if not alive:
            break
        at = ts(c["commit"]["committer"]["date"])
        try:
            old_tz, old = parse_crontab(
                get(f"repos/{SELF}/contents/crontab?ref={c['sha']}", raw=True)
            )
        except urllib.error.HTTPError as err:
            warn(f"Can't read an older crontab ({c['sha'][:7]}): HTTP {err.code}")
            break
        there = {key(j) for j in old if j["source"] == "cron"} if old_tz == tz else set()
        alive &= there
        for k in alive:
            since[k] = at
        if at < NOW - MISSED_WINDOW:
            break
    for j in cron:
        j["since"] = iso(since[key(j)])


def alerting(due, missed, jobs, tz):
    """The missed starts worth an alert (see MISSED_ALERT_GAP): each row of
    consecutive missed starts whose first start is at least MISSED_ALERT_GAP
    before the workflow's next scheduled start after the row."""
    missed_at = {ts(m) for m in missed}
    rows, row = [], []
    for t in due:
        if t in missed_at:
            row.append(t)
        elif row:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    out = []
    for row in rows:
        first, last = row[0], row[-1]
        soon = [
            t
            for j in jobs
            for t in cron_starts(
                j["cron"], tz, last + timedelta(minutes=1), first + MISSED_ALERT_GAP
            )
        ]
        if not soon:
            out += [iso(t) for t in row]
    return out


def check_missed(workflows, tz, jobs):
    """Compare the crontab's starts of the last MISSED_WINDOW with the runs
    each workflow had: a start without a run within MISSED_TOLERANCE was
    missed (the dispatch failed, or the server didn't run it). Each line
    counts from when it got into the crontab (job["since"]), and only as far
    back as the fetched runs go. Adds w["missed"] and the flag "missed"."""
    by_key = {wf_key(w): w for w in workflows}
    starts = {}
    for job in jobs:
        if job["source"] != "cron":
            continue
        w = by_key.get(f"{job['repo'].split('/')[1]}/{job['file']}")
        if w:
            starts.setdefault(wf_key(w), (w, []))[1].append(job)
    for w, mine in starts.values():
        floor = NOW - MISSED_WINDOW
        if len(w["runs"]) >= RUNS:
            floor = max(floor, ts(w["runs"][-1]["created_at"]))
        try:
            due = sorted(
                {
                    t
                    for j in mine
                    for t in cron_starts(
                        j["cron"], tz, max(floor, ts(j["since"])), NOW - MISSED_GRACE
                    )
                }
            )
        except (ValueError, KeyError) as err:
            warn(f"Schedule of {wf_key(w)}: can't work out its start times: {err}")
            continue
        runs = sorted(ts(r["created_at"]) for r in w["runs"])
        missed, used = [], set()
        for t in due:
            hit = next(
                (i for i, r in enumerate(runs)
                 if i not in used and t - timedelta(minutes=1) <= r <= t + MISSED_TOLERANCE),
                None,
            )
            if hit is None:
                missed.append(iso(t))
            else:
                used.add(hit)
        since = min(max(floor, ts(j["since"])) for j in mine)
        w["missed"] = {
            "since": iso(since),
            "due": len(due),
            "missed": missed,
            "alerting": alerting(due, missed, mine, tz),
        }
        if missed:
            w["flags"].append("missed")


# --- alerts -----------------------------------------------------------------

# Discord webhook (a channel's Integrations > Webhooks) for failing
# workflows. Only the deploying build on main gets it: local runs and pull
# requests send nothing.
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL")
# A workflow that keeps failing is posted again after this long. A bit under
# a day, since the hourly builds drift by a few minutes.
REMIND_AFTER = timedelta(hours=23, minutes=30)
GOOD = ("success", "skipped", "neutral")


def previous_data():
    """The deployed data.json, i.e. the last build's, or None."""
    try:
        url = f"{PAGE_URL}data.json?t={int(NOW.timestamp())}"
        with urllib.request.urlopen(url, timeout=30) as resp:
            return json.load(resp)
    except (urllib.error.URLError, ValueError, TimeoutError) as err:
        warn(f"Can't read the deployed data.json, no alerts this time: {err}")
        return None


def failing_streak(w):
    """Completed runs of the current failure streak, newest first (cancelled
    runs don't break it, like in health())."""
    streak = []
    for r in w["runs"]:
        if r["status"] != "completed" or r["conclusion"] == "cancelled":
            continue
        if r["conclusion"] in GOOD:
            break
        streak.append(r)
    return streak


def alert_line(w, icon):
    streak = failing_streak(w)
    last, first = streak[0], streak[-1]
    repo = w["repo"].split("/")[1]
    runs = f"{len(streak)}+ runs" if len(streak) == len(w["runs"]) else (
        f"{len(streak)} run{'s' if len(streak) > 1 else ''}"
    )
    return (
        f"{icon} **{repo}** · [{w['name']}](<{last['url']}>) failed "
        f"<t:{int(ts(last['created_at']).timestamp())}:R> ({triggered_by(last)}) · "
        f"failing since <t:{int(ts(first['created_at']).timestamp())}:R>, {runs}"
    )


def missed_line(w, icon):
    m = w["missed"]
    repo = w["repo"].split("/")[1]
    last = int(ts(m["alerting"][-1]).timestamp())
    return (
        f"{icon} **{repo}** · [{w['name']}](<{w['url']}>) didn't start "
        f"{len(m['missed'])} of {m['due']} scheduled times since "
        f"<t:{int(ts(m['since']).timestamp())}:R>, last one <t:{last}:R>"
    )


# Workflows named in one combined line of missed starts, so a line stays
# well under Discord's 2000 characters
GROUP_MAX = 8


def missed_lines(ws, icon):
    """One line per workflow, but workflows that missed the same starts
    (usually: the server didn't run anything at that minute) share one."""
    groups = {}
    for w in ws:
        groups.setdefault(tuple(w["missed"]["alerting"]), []).append(w)
    lines = []
    for times, group in groups.items():
        if len(group) == 1:
            lines.append(missed_line(group[0], icon))
            continue
        first, last = (int(ts(t).timestamp()) for t in (times[0], times[-1]))
        when = (
            f"at <t:{first}:t> (<t:{first}:R>)"
            if len(times) == 1
            else f"{len(times)} scheduled times from <t:{first}:t> to <t:{last}:t> (<t:{last}:R>)"
        )
        for i in range(0, len(group), GROUP_MAX):
            names = ", ".join(
                f"**{w['repo'].split('/')[1]}** · [{w['name']}](<{w['url']}>)"
                for w in group[i : i + GROUP_MAX]
            )
            lines.append(f"{icon} {names} didn't start {when}")
    return lines


# Flag -> (key prefix in the alert state, whether a workflow is alerting,
# new/again lines for a list of workflows, line when it's over)
ALERTS = {
    "failing": (
        "",
        lambda w: "failing" in w["flags"],
        lambda ws, icon: [alert_line(w, icon) for w in ws],
        "works again",
    ),
    "missed": (
        "missed:",
        lambda w: bool((w.get("missed") or {}).get("alerting")),
        missed_lines,
        "starts on schedule again",
    ),
}


def alerts(prev, workflows):
    """Lines to post, and the alert state to keep in data.json: wf_key (with
    "missed:" in front for missed runs) -> when it was last posted. Posts a
    workflow when it starts failing or missing its scheduled starts (only
    those worth an alert, see MISSED_ALERT_GAP), every REMIND_AFTER while
    that goes on, and once when it's over."""
    before = prev.get("alerts") or {}
    keep, lines, posted = {}, [], []
    for flag, (prefix, active, make_lines, over) in ALERTS.items():
        new, again, fixed = [], [], []
        for w in workflows:
            key = prefix + wf_key(w)
            if wf_key(w) in WORKFLOWS_IGNORED:
                continue
            if not active(w):
                if key in before:
                    fixed.append(w)
                continue
            last = ts(before.get(key))
            if last and NOW - last < REMIND_AFTER:
                keep[key] = before[key]
            else:
                (again if last else new).append(w)
        icon = "🔴" if flag == "failing" else "⏰"
        lines += make_lines(new, icon)
        lines += make_lines(again, "🔁")
        lines += [
            f"✅ **{w['repo'].split('/')[1]}** · [{w['name']}](<{w['url']}>) {over}"
            for w in fixed
        ]
        posted += [prefix + wf_key(w) for w in new + again]
    return lines, keep, posted


def post(lines):
    """Post to the Discord webhook: no pings, no link previews, split to
    stay under Discord's 2000 characters per message."""
    footer = f"[Status page](<{PAGE_URL}?sort=attention>)"
    chunks, cur = [], ""
    for line in lines + [footer]:
        if cur and len(cur) + len(line) > 1900:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    for content in chunks:
        body = {"content": content, "allowed_mentions": {"parse": []}, "flags": 4}
        req = urllib.request.Request(
            WEBHOOK,
            data=json.dumps(body).encode(),
            # Discord turns away urllib's default User-Agent
            headers={
                "Content-Type": "application/json",
                "User-Agent": f"nflverse-status-page ({PAGE_URL})",
            },
        )
        urllib.request.urlopen(req, timeout=30).close()


def send_alerts(workflows):
    """Post failing workflows, return the alert state for data.json. A post
    that fails isn't recorded, so the next build tries again."""
    prev = previous_data()
    if prev is None:
        return None
    lines, keep, posted = alerts(prev, workflows)
    if lines:
        try:
            post(lines)
        except (urllib.error.URLError, TimeoutError) as err:
            warn(f"Can't post to Discord: {err}")
            return prev.get("alerts")
        print(f"Posted {len(lines)} alert lines to Discord")
    keep.update({key: iso(NOW) for key in posted})
    return keep


def report_broken():
    """For a failed build of the status page itself (job `report`): post when
    the build before worked, and once a day while it stays broken."""
    run_id = int(os.environ["GITHUB_RUN_ID"])
    runs = [
        r
        for r in get(
            f"repos/{SELF}/actions/workflows/status-page.yaml/runs?branch=main&per_page=100"
        )["workflow_runs"]
        if r["id"] != run_id
        and r["event"] not in PR_EVENTS
        and r["status"] == "completed"
        and r["conclusion"] != "cancelled"
    ]
    if not runs:
        return
    prev = runs[0]
    ok = next((r for r in runs if r["conclusion"] in GOOD), None)
    if prev["conclusion"] in GOOD:
        line = "🔴 **The status page build failed**"
    elif ok:
        # Days since the last good build: post when that number goes up
        since, day = ts(ok["created_at"]), timedelta(days=1)
        if (NOW - since) // day == (ts(prev["created_at"]) - since) // day:
            return
        line = f"🔁 **The status page build keeps failing**, since <t:{int(since.timestamp())}:R>"
    else:
        return
    run_url = f"https://github.com/{SELF}/actions/runs/{run_id}"
    post([f"{line} · [run](<{run_url}>)"])


# --- page -------------------------------------------------------------------

ORDER = {"failing": 0, "missed": 1, "disabled": 2, "quiet": 3, "no runs": 4}
# Flags whose workflows are hidden until a toolbar checkbox shows them:
# flag -> (checkbox value, also the ?show= value; checkbox label). Only
# when it's the workflow's worst flag: a quiet workflow that is failing
# stays in sight.
HIDDEN_FLAGS = {"quiet": ("quiet", "quiet"), "no runs": ("noruns", "without runs")}

# Order of the repo groups: these first, in this order, then the rest
# alphabetically, then REPOS_LAST.
REPOS_FIRST = [
    "nflverse-pbp",
    "nflverse-pbp-internal",
    "nflverse-games",
    "nflverse-pfr",
    "nflverse-ftn",
    "nflverse-rosters",
    "nflverse-players",
    "ngs-data",
    "rotc",
]
REPOS_LAST = []


def repo_key(repo):
    name = repo.split("/")[1]
    if name in REPOS_FIRST:
        return (0, REPOS_FIRST.index(name), "")
    if name in REPOS_LAST:
        return (2, REPOS_LAST.index(name), "")
    return (1, 0, name.lower())


def wf_key(w):
    """repo/workflow file, as in RELEASE_WORKFLOWS and WORKFLOWS_IGNORED."""
    return f"{w['repo'].split('/')[1]}/{w['file']}"


def e(s):
    return html.escape(str(s), quote=True)


def fmt_s(s):
    if s is None:
        return "–"
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def time_tag(s):
    if not s:
        return '<span class="muted">never</span>'
    return f'<time datetime="{e(s)}">{e(s.replace("T", " ").replace("Z", " UTC"))}</time>'


EVENTS = {
    "schedule": "GitHub schedule",
    "workflow_dispatch": "dispatch",
    "repository_dispatch": "repo dispatch",
    "workflow_run": "after another workflow",
}


# GitHub logins shown by first name
PEOPLE = {
    "guga31bb": "Ben",
    "mrcaseb": "Seb",
    "tanho63": "Tan",
    "john-b-edwards": "John",
    "leesharpe": "Lee",
    # droplet cron jobs dispatch through droplet/gh-as-app
    "nflverse-actions[bot]": "cron",
}


def person(login):
    return PEOPLE.get(login, login)


def trigger(r):
    """How a run was started: event, plus who for anything but the schedule
    (a schedule's actor is whoever last edited the cron, not a trigger)."""
    label = EVENTS.get(r["event"], r["event"].replace("_", " "))
    if r.get("actor") and r["event"] != "schedule":
        label += f" by {person(r['actor'])}"
    return label


def triggered_by(r):
    """Who started a run, for the Triggered by column: the person for a
    dispatch, plus the event for anything else, or GitHub's own schedule."""
    if r["event"] == "schedule" or not r.get("actor"):
        return EVENTS.get(r["event"], r["event"].replace("_", " "))
    who = person(r["actor"])
    if r["event"] == "workflow_dispatch":
        return who
    return f"{who} · {EVENTS.get(r['event'], r['event'].replace('_', ' '))}"


def run_cell(r):
    state = r["conclusion"] if r["status"] == "completed" else "running"
    label = (
        f"{state} · {trigger(r)} · {r['created_at'].replace('T', ' ').replace('Z', ' UTC')}"
        + (f" · {fmt_s(r['duration_s'])}" if r["duration_s"] is not None else "")
        + (f" · attempt {r['attempt']}" if r["attempt"] > 1 else "")
    )
    return (
        f'<a class="run {e(state)}" href="{e(r["url"])}" title="{e(label)}">'
        f'<span class="sr">{e(label)}</span></a>'
    )


def rank(w):
    return min((ORDER[f] for f in w["flags"]), default=9)


def search_text(w):
    parts = [w["repo"], w["name"], w["file"], *w["flags"]]
    if w["runs"]:
        parts.append(triggered_by(w["runs"][0]))
    parts += sorted({u["action"] for u in w["uses"]})
    return " ".join(parts).lower()


def group_row(repo, wfs):
    counts = {}
    for w in wfs:
        for f in w["flags"]:
            counts[f] = counts.get(f, 0) + 1
    flags = "".join(
        f'<span class="flag {e(f.replace(" ", "-"))}">{n} {e(f)}</span>'
        for f, n in sorted(counts.items(), key=lambda x: ORDER[x[0]])
    )
    n = len(wfs)
    # The JS redoes the count and flags for the workflows the checkboxes show
    return (
        f'<tr class="group" data-repo="{e(repo)}"><td colspan="4">'
        f'{e(repo.split("/")[1])}'
        f' <span class="muted gcount">{n} workflow{"s" * (n != 1)}</span>'
        f' <span class="gflags">{flags}</span></td></tr>'
    )


def hidden_as(w):
    """The checkbox that shows this workflow, if its worst flag hides it."""
    worst = min(w["flags"], key=ORDER.get, default=None)
    return HIDDEN_FLAGS[worst][0] if worst in HIDDEN_FLAGS else None


def workflow_row(w):
    runs = "".join(run_cell(r) for r in reversed(w["runs"][:RUNS]))
    pad = '<span class="run empty"></span>' * (RUNS - len(w["runs"][:RUNS]))
    flags = "".join(f'<span class="flag {e(f.replace(" ", "-"))}">{e(f)}</span>' for f in w["flags"])
    last = w["runs"][0]["created_at"] if w["runs"] else None
    by = (
        f'<span class="muted" title="{e(trigger(w["runs"][0]))}"> · {e(triggered_by(w["runs"][0]))}</span>'
        if w["runs"]
        else ""
    )
    hide = hidden_as(w)
    hide = f' data-hide="{hide}"' if hide else ""
    return f"""<tr class="wfrow" data-repo="{e(w['repo'])}" data-rank="{rank(w)}" data-search="{e(search_text(w))}" data-flags="{e(",".join(w["flags"]))}"{hide}>
<td class="wf"><div class="name"><a href="{e(w['url'])}" title="{e(w['name'])} ({e(w['repo'].split('/')[1])}/{e(w['file'])})">{e(w['name'])}</a>{flags}</div></td>
<td class="runs"><div class="strip">{pad}{runs}</div></td>
<td class="last">{time_tag(last)}{by}</td>
<td class="num med">{fmt_s(w['median_duration_s'])}</td>
</tr>"""


def code_spans(text):
    """Escaped text with its `code` spans (from release notes) as <code>."""
    return re.sub(r"`([^`]+)`", r"<code>\1</code>", e(text))


def release_rows(rels, workflows):
    by_key = {wf_key(w): w for w in workflows}
    rows = []
    for r in sorted(rels, key=lambda x: x["newest_file"] or "", reverse=True):
        w = by_key.get(r["workflow"])
        if w:
            built = (
                f'<a href="{e(w["url"])}">{e(w["name"])}</a>'
                f'<div class="sub">{e(r["workflow"])}</div>'
            )
        elif r["workflow"]:
            built = f'<span class="muted">{e(r["workflow"])}</span>'
        else:
            built = '<span class="muted">no workflow</span>'
        flags = "".join(f'<span class="flag {e(f)}">{e(f)}</span>' for f in r["flags"])
        # The workflow's own trouble shows here too: it's why a tag goes stale
        if w:
            flags += "".join(
                f'<span class="flag {e(f.replace(" ", "-"))}">workflow {e(f)}</span>'
                for f in w["flags"]
            )
        parts = [r["tag"], r["workflow"] or "no workflow", *r["flags"]]
        if w:
            parts += [w["name"], *w["flags"]]
        search = " ".join(parts).lower()
        rows.append(
            f"""<tr class="relrow" data-search="{e(search)}">
<td class="wf"><a href="{e(r['url'])}"><code>{e(r['tag'])}</code></a>
<div class="sub muted">{code_spans(r['description'])}</div></td>
<td>{time_tag(r['newest_file'])}</td>
<td class="num">{r['season'] or '–'}</td>
<td class="num">{r['datasets']}</td>
<td class="wf">{built}</td>
<td>{flags}</td></tr>"""
        )
    return "\n".join(rows)


def usage_rows(by_action):
    rows = []
    for action, users in by_action.items():
        repos = sorted({u["repo"] for u in users})
        refs = sorted({u["ref"] for u in users})
        odd = [r for r in refs if not re.fullmatch(r"v\d+", r)]
        files = "".join(
            f'<li><a href="https://github.com/{e(u["repo"])}/blob/HEAD/{e(u["path"])}">'
            f'{e(u["repo"].split("/")[1])}/{e(u["path"].removeprefix(".github/workflows/"))}</a>'
            + (f' <span class="flag quiet">@{e(u["ref"])}</span>' if u["ref"] in odd else "")
            + "</li>"
            for u in sorted(users, key=lambda u: (u["repo"], u["path"]))
        )
        if not users:
            files = '<li class="muted">not used by any workflow</li>'
        search = " ".join([action, *repos, *(u["path"] for u in users), *refs]).lower()
        rows.append(
            f"""<tr class="userow" data-search="{e(search)}"><td class="wf"><code>{e(action)}</code></td>
<td class="num">{len(repos)}</td><td class="num">{len(users)}</td>
<td>{", ".join(f"<code>{e(r)}</code>" for r in refs) or "–"}</td>
<td><details><summary>{len(users)} workflow{'s' * (len(users) != 1)}</summary><ul>{files}</ul></details></td></tr>"""
        )
    return "\n".join(rows)


def schedule_rows(sched, workflows):
    """One row per workflow with a schedule. The times are worked out in the
    browser (see SCHED_JS), from the cron lines in data-jobs."""
    by_key = {wf_key(w): w for w in workflows}
    groups = {}
    for job in sched["jobs"]:
        groups.setdefault((job["repo"], job["file"]), []).append(job)
    rows = []
    for (repo, file), jobs in sorted(groups.items(), key=lambda g: (repo_key(g[0][0]), g[0][1])):
        key = f"{repo.split('/')[1]}/{file}"
        if key in WORKFLOWS_IGNORED:
            continue
        w = by_key.get(key)
        labels = [j["label"] for j in jobs if j["label"]]
        # One time: its whole label. Several: the part before ":" names the
        # data, the rest says what each time is for.
        if len(jobs) == 1 and labels:
            title = labels[0]
        else:
            title = labels[0].split(":")[0] if labels else (w["name"] if w else file)
        tags = [t for t, k in RELEASE_WORKFLOWS.items() if k == key]
        url = w["url"] if w else f"https://github.com/{repo}/actions/workflows/{file}"
        sources = {j["source"] for j in jobs}
        slots = []
        for i, j in enumerate(jobs):
            label = j["label"] or ""
            context = label.split(":", 1)[1].strip() if ":" in label and len(jobs) > 1 else ""
            flag = (
                ' <span class="flag quiet" title="The workflow\'s own cron: GitHub often starts these runs hours late">GitHub schedule</span>'
                if j["source"] == "github"
                else ""
            )
            slots.append(
                f'<li data-i="{i}"><span class="desc"><code>{e(j["cron"])}</code></span>'
                + (f' <span class="muted">· {e(context)}</span>' if context else "")
                + f"{flag}</li>"
            )
        twice = (
            '<span class="flag failing" title="Started by the droplet\'s crontab and by its own GitHub schedule">runs twice</span>'
            if sources == {"cron", "github"}
            else ""
        )
        miss = (w or {}).get("missed") or {}
        if miss.get("missed"):
            times = ", ".join(m.replace("T", " ").replace("Z", " UTC") for m in miss["missed"])
            twice += (
                f'<span class="flag missed" title="No run for {e(times)}">'
                f'missed {len(miss["missed"])} of {miss["due"]}</span>'
            )
        last = w["runs"][0] if w and w["runs"] else None
        last_html = (
            f'{run_cell(last)} {time_tag(last["created_at"])}'
            f'<span class="muted" title="{e(trigger(last))}"> · {e(triggered_by(last))}</span>'
            if last
            else '<span class="muted">–</span>'
        )
        took = w["median_duration_s"] if w else None
        search = " ".join([title, *labels, *tags, repo, file]).lower()
        jobs_json = [
            {"cron": j["cron"], "tz": sched["tz"] if j["source"] == "cron" else "UTC"}
            for j in jobs
        ]
        rows.append(
            f"""<tr class="schedrow" data-search="{e(search)}" data-jobs="{e(json.dumps(jobs_json))}">
<td class="wf"><div class="sname">{e(title)}{twice}</div>
<div class="sub">{" ".join(f"<code>{e(t)}</code>" for t in tags) or "not an " + e(DATA_REPO.split("/")[1]) + " release"}</div>
<div class="sub"><a href="{e(url)}">{e(key)}</a></div></td>
<td class="when"><ul class="slots">{"".join(slots)}</ul>
<details class="week"><summary>Next 7 days</summary><div class="grid"></div></details></td>
<td class="next"><span class="nextrun muted">–</span>
<div class="sub">{"takes about " + fmt_s(took) if took else ""}</div></td>
<td class="last">{last_html}</td></tr>"""
        )
    return "\n".join(rows)


def schedule_section(data, wfs):
    sched = data.get("schedule")
    if not sched:
        return """<h2 id="schedule"><a href="#schedule">Update schedule</a></h2>
<p class="muted">No schedule data in this build.</p>"""
    return f"""<h2 id="schedule"><a href="#schedule">Update schedule</a></h2>
<div class="legend"><span>When the data workflows run. Most are started by cron on the
nflverse server, see its <a href="{e(sched['url'])}">published crontab</a>
(changed {time_tag(sched['changed_at'])}). New data shows up once a run is done, and
only when the source had something new.
<a href="#how-to-read">How to read this</a></span></div>
<div class="legend"><label>Times in <select id="tzsel" aria-label="Time zone">
<option value="local">your time zone</option>
<option value="America/New_York">New York (ET)</option>
<option value="UTC">UTC</option></select></label></div>
<div class="scroll"><table id="schedtable" data-tz="{e(sched['tz'])}">
<thead><tr><th>Data · workflow</th><th>When</th><th>Next run</th><th>Last run · triggered by</th></tr></thead>
<tbody>
{schedule_rows(sched, wfs)}
<tr class="none" id="schednone" hidden><td colspan="4">No schedules match</td></tr>
</tbody></table></div>
"""


DESCRIPTION = f"Every {ORG} data workflow, when it runs and how its recent runs went."

# Theme: follows the system unless the switch sets data-theme on <html>
DARK = """--bg:#0d1322;--fg:#e6ebf5;--muted:#a3afc6;
--line:#2d3954;--head:#161f35;--ok:#3fb950;--fail:#f85149;--cancel:#6f7d99;
--run:#d29922;--empty:#1f2b47;--quiet-bg:#3b2e00;--quiet-fg:#e3b341;
--fail-bg:#4c1a1a;--fail-fg:#ff7b72;--link:#8fb0ff;--control:#56637f;
--glow:rgba(48,98,255,.22);color-scheme:dark"""

CSS = """
:root{--bg:#fff;--fg:#1b2333;--muted:#586278;--line:#dde3ef;--head:#f1f4fb;
--ok:#1a7f37;--fail:#cf222e;--cancel:#8a94a8;--run:#bf8700;--empty:#e6ebf5;
--quiet-bg:#fff8c5;--quiet-fg:#7d4e00;--fail-bg:#ffebe9;--fail-fg:#cf222e;--link:#2b51cc;
--control:#8a94a8;--glow:transparent;--bar:61px;
--sans:Figtree,system-ui,sans-serif;--title:Kanit,var(--sans);--mono:"Fira Code",ui-monospace,monospace;
color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){%s}}
:root[data-theme=dark]{%s}
""" % (DARK, DARK) + """/* The menu of the nflverse website */
.hub-bar{position:sticky;top:0;z-index:10;height:var(--bar);display:flex;align-items:center;gap:18px;
padding:0 30px;background:#090e1a;border-bottom:1px solid #27324b;font:500 17.8px/1 var(--sans)}
.hub-bar a{color:#eef2fa;text-decoration:none}.hub-bar a:hover{color:#fff;text-decoration:none}
.hub-bar a:focus-visible,.hub-bar button:focus-visible{outline:2px solid #fff;outline-offset:-2px;border-radius:4px}
.hub-brand{display:flex;align-items:center;gap:8px;font:400 23.8px/1 var(--title);font-variant-ligatures:no-common-ligatures}
.hub-bar nav{display:flex;align-items:center;gap:10px;min-width:0;overflow-x:auto;scrollbar-width:none}
.hub-bar nav a{display:flex;align-items:center;flex:none;height:46px;padding:0 10px}
.hub-bar nav a:hover,.hub-bar nav a[aria-current]{box-shadow:inset 0 -3px 0 #4d8dff}
.hub-icons{display:flex;align-items:center;gap:4px;margin-left:auto}
.hub-icons a,.hub-icons button{display:flex;padding:8px;border:0;background:none;color:#eef2fa;cursor:pointer}
.hub-icons svg{width:19px;height:19px}
.hub-icons .off{color:light-dark(#eef2fa,transparent)}
.hub-icons .on{color:light-dark(transparent,#eef2fa);margin-left:-19px}
/* Phones: two rows that scroll away, to leave the room to the toolbar */
@media (max-width:720px){.hub-bar{position:static;height:101px;flex-wrap:wrap;gap:0;padding:0 16px}
:root{--bar:0px}.hub-brand{height:58px}.hub-bar nav{order:1;width:100%;gap:2px}.hub-bar nav a{height:42px}}
*{box-sizing:border-box}
body{margin:0;color:var(--fg);font:15px/1.5 var(--sans);-webkit-font-smoothing:antialiased;-moz-osx-font-smoothing:grayscale;
background:var(--bg) radial-gradient(816px 340px at 50% 0,var(--glow),transparent 70%) no-repeat}
/* Same left edge as the website */
main{max-width:1201px;margin:0 auto;padding:48px 33px 60px}
h1,h2{font-family:var(--title);font-weight:500;font-variant-ligatures:no-common-ligatures}
h1{font-size:44px;line-height:1.2;margin:0 0 6px}h2{font-size:27px;line-height:1.25;margin:52px 0 8px}
/* Headings link to themselves, with a # on hover; jumping to one keeps it
   clear of the sticky toolbar */
h2{scroll-margin-top:calc(var(--sticky-top,0px) + 12px)}
h2>a{color:inherit}h2>a:hover{text-decoration:none}
h2>a::after{content:"#";margin-left:6px;color:var(--muted);font-weight:normal;opacity:0}
h2:hover>a::after,h2>a:focus-visible::after{opacity:1}
/* Section links: a row under the intro; on wide screens a column on the
   right that stays put while scrolling, with the current section marked */
.toc{margin-top:6px;font-size:13px;color:var(--muted)}.toc a.bad{color:var(--fail)}
.toc a+a::before{content:"·";display:inline-block;margin:0 6px;color:var(--muted)}
.toc-title{display:none}
@media (min-width:1530px){
.toc{position:fixed;top:calc(var(--bar) + 24px);left:calc(50% + 568px + 24px);width:164px;
margin:0;display:flex;flex-direction:column;gap:2px;border-left:1px solid var(--line)}
.toc-title{display:block;font-size:12px;font-weight:600;padding:0 0 4px 11px}
.toc a{padding:2px 0 2px 10px;border-left:2px solid transparent;margin-left:-1px}
.toc a+a::before{content:none}
.toc a[aria-current]{border-left-color:var(--link);font-weight:600}}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
.muted{color:var(--muted)}.sub{font-size:12px;color:var(--muted)}
.tiles{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.tile{border:1px solid var(--line);border-radius:10px;background:var(--head);padding:8px 14px;min-width:110px}
.tile b{display:block;font-size:22px;font-variant-numeric:tabular-nums}
.tile span{font-size:12px;color:var(--muted)}
.tile.bad b{color:var(--fail)}.tile.warn b{color:var(--quiet-fg)}
/* relative: keeps the hidden texts (.sr) inside the scroll box */
.scroll{position:relative;overflow-x:auto;border:1px solid var(--line);border-radius:10px;background:var(--bg)}
/* Wide screens: no scroll box, so the column headers can stick to the page,
   below the toolbar (its height is in --sticky-top, set by the script) */
@media (min-width:1024px){.scroll{overflow:visible}
th{position:sticky;top:var(--sticky-top,0);z-index:1}
th:first-child{border-top-left-radius:9px}th:last-child{border-top-right-radius:9px}}
table{border-collapse:collapse;width:100%}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
tr:last-child td{border-bottom:0}
th{background:var(--head);font-size:12px;font-weight:600;color:var(--muted);white-space:nowrap;
border-bottom:0;box-shadow:inset 0 -1px 0 var(--line)}
td{white-space:nowrap}td.wf,th:first-child{white-space:normal;min-width:220px;width:30%}
.num{text-align:right;font-variant-numeric:tabular-nums}
.strip{display:flex;gap:2px}
tr.wfrow td{vertical-align:middle;padding-top:3px;padding-bottom:3px}
/* Workflow names stay on one line, cut with … (full name on hover) */
tr.wfrow td.wf{max-width:0}
.name{display:flex;align-items:center;gap:6px;min-width:0}
.name a{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;min-width:0}
.name .flag{flex:none;margin:0}
.run{display:block;width:10px;height:16px;border-radius:2px;background:var(--cancel)}
.run.success{background:var(--ok)}.run.failure,.run.timed_out,.run.startup_failure{background:var(--fail)}
.run.running{background:var(--run)}.run.empty{background:var(--empty)}
.run:hover{outline:2px solid var(--fg);outline-offset:1px}
.flag{display:inline-block;font-size:11px;font-weight:600;padding:1px 7px;border-radius:10px;
margin:0 4px 2px 0;background:var(--quiet-bg);color:var(--quiet-fg)}
.flag.failing,.flag.missed{background:var(--fail-bg);color:var(--fail-fg)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
code{font:12px var(--mono)}
ul{margin:6px 0 0;padding-left:18px}summary{cursor:pointer;color:var(--link)}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin:8px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
footer{margin-top:48px;font-size:12px;color:var(--muted)}
.toolbar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:16px 0 4px;
position:sticky;top:var(--bar);z-index:2;background:var(--bg);padding:8px 0}
.toolbar input[type=search],.toolbar select{font:inherit;color:var(--fg);background:var(--bg);
border:1px solid var(--control);border-radius:6px;padding:5px 10px}
.toolbar input[type=search]{flex:1;min-width:220px;max-width:420px}
.toolbar input[type=search]:focus,.toolbar select:focus{outline:2px solid var(--link);outline-offset:-1px}
.toolbar label{display:inline-flex;align-items:center;gap:4px}
.toolbar input[type=checkbox]{margin:0;accent-color:var(--link)}
.toolbar .count{font-size:12px;color:var(--muted)}
kbd{font:11px var(--mono);border:1px solid var(--line);border-radius:4px;padding:0 4px}
tr.group td{background:var(--head);font-weight:600;padding:4px 10px}
tr.group .flag,tr.group .muted{font-weight:normal;margin-left:6px}
.by-attention tr.group{display:none}
tr.none td{text-align:center;color:var(--muted);padding:20px}
.help{max-width:780px}.help p{margin:8px 0}
.help dl{display:grid;grid-template-columns:max-content 1fr;gap:6px 12px;margin:12px 0}
.help dt{margin:0}.help dd{margin:0}
/* Phones: each workflow becomes a two-line card, name and median time on
   top, run strip and last run below */
@media (max-width:640px){main{padding:26px 16px 48px}h1{font-size:37px}
#wfbody,#wfbody tr,#wfbody td{display:block}
table:has(#wfbody) thead{display:none}
#wfbody tr.wfrow{display:grid;grid-template-columns:auto 1fr auto;gap:4px 10px;align-items:center;
padding:8px 10px;border-bottom:1px solid var(--line)}
#wfbody tr.wfrow td{padding:0;border:0;min-width:0;max-width:none;width:auto}
#wfbody td.wf{grid-area:1/1/2/3}#wfbody td.med{grid-area:1/3}
#wfbody td.runs{grid-area:2/1}#wfbody .run{width:8px}
#wfbody td.last{grid-area:2/2/3/4;overflow:hidden;text-overflow:ellipsis;font-size:12px;color:var(--muted)}
#wfbody td.last time{color:var(--fg)}
#wfbody tr.wfrow:last-child{border-bottom:0}}
[hidden]{display:none!important}
td.when{white-space:normal;min-width:280px}
.sname{font-weight:600}.sname .flag{margin-left:6px;font-weight:600}
.slots{list-style:none;margin:0;padding:0}.slots li{margin:0 0 2px}
.slots li.is-next .desc{font-weight:600}
.slots li.is-next .desc::after{content:" ← next";font-weight:normal;color:var(--muted);font-size:12px}
td.last .run{display:inline-block;vertical-align:-3px;margin-right:4px}
#tzsel{font:inherit;color:var(--fg);background:var(--bg);border:1px solid var(--control);border-radius:6px;padding:2px 6px}
details.week summary{font-size:12px;margin-top:4px}
.grid{display:grid;grid-template-columns:auto repeat(24,minmax(10px,14px));gap:2px;font-size:10px;
color:var(--muted);margin-top:6px;align-items:center}
.grid .c{height:12px;border-radius:2px;background:var(--empty)}
.grid .c.on{background:var(--link)}.grid .c.past{opacity:.35}
.grid .h{text-align:left;font-variant-numeric:tabular-nums}.grid .d{padding-right:6px;white-space:nowrap}
"""

# Runs in <head> so the page never flashes in the wrong theme
THEME_HEAD = r"""
try{const t=localStorage.getItem('theme');if(t==='light'||t==='dark')document.documentElement.dataset.theme=t}catch(e){}
"""

# Update schedule: cron lines -> next run, description and week view in the
# chosen time zone. Cron semantics as in cron(8): day-of-month and
# day-of-week are ORed when both are restricted. Assumes the crontab's time
# zone has whole-hour offsets (true for New York and UTC).
SCHED_JS = r"""
(()=>{
const table=document.getElementById('schedtable');if(!table)return;
const DOW=['Sun','Mon','Tue','Wed','Thu','Fri','Sat'];
const DOWS=['Sundays','Mondays','Tuesdays','Wednesdays','Thursdays','Fridays','Saturdays'];
const MON=['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
const HOUR=3600e3,DAY=24*HOUR,HORIZON=400*24,H0=Math.floor(Date.now()/HOUR)*HOUR;
function field(s,lo,hi){const set=new Set();
  for(const part of s.split(',')){const[r,st]=part.split('/');const step=st?+st:1;let a,b;
    if(r==='*'){a=lo;b=hi}else if(r.includes('-')){[a,b]=r.split('-').map(Number)}else{a=+r;b=st?hi:a}
    for(let v=a;v<=b;v+=step)set.add(v)}
  return{all:s==='*',set,sorted:[...set].sort((x,y)=>x-y)}}
function parse(c){const f=c.trim().split(/\s+/);const dow=field(f[4],0,7);
  if(dow.set.has(7)){dow.set.delete(7);dow.set.add(0);dow.sorted=[...dow.set].sort((x,y)=>x-y)}
  return{min:field(f[0],0,59),hour:field(f[1],0,23),dom:field(f[2],1,31),mon:field(f[3],1,12),dow}}
const fmts={};
function parts(tz,t){const f=fmts[tz]??=new Intl.DateTimeFormat('en-US',{timeZone:tz,hourCycle:'h23',
  year:'numeric',month:'numeric',day:'numeric',hour:'numeric',minute:'numeric',weekday:'short'});
  const o={};for(const x of f.formatToParts(t))o[x.type]=x.value;
  return{y:+o.year,mon:+o.month,dom:+o.day,hour:+o.hour%24,min:+o.minute,dow:DOW.indexOf(o.weekday)}}
const tables={};
const table_=tz=>tables[tz]??=Array.from({length:HORIZON},(_,i)=>parts(tz,H0+i*HOUR));
const dayOK=(c,p)=>{const a=c.dom.set.has(p.dom),b=c.dow.set.has(p.dow);return(!c.dom.all&&!c.dow.all)?a||b:a&&b};
function occ(job,from,to,first){const c=job.c,tb=table_(job.tz),out=[];
  for(let i=Math.max(0,Math.floor((from-H0)/HOUR));i<HORIZON;i++){const t0=H0+i*HOUR;if(t0>=to)break;
    const p=tb[i];if(!c.mon.set.has(p.mon)||!c.hour.set.has(p.hour)||!dayOK(c,p))continue;
    for(const m of c.min.sorted){const t=t0+m*60e3;if(t>=from&&t<to){if(first)return t;out.push(t)}}}
  return first?null:out}
const next=(job,from)=>occ(job,from,Infinity,true);
const wall=(tz,t)=>{const p=parts(tz,t);return Date.UTC(p.y,p.mon-1,p.dom,p.hour,p.min)};
let hmFmt;const hm=m=>hmFmt.format(Date.UTC(2000,0,1,0,((m%1440)+1440)%1440));
function runs(vals,lo,hi){const r=[];for(const v of vals){const l=r[r.length-1];if(l&&v===l[1]+1)l[1]=v;else r.push([v,v])}
  if(r.length>1&&r[0][0]===lo&&r[r.length-1][1]===hi){const l=r.pop();r[0]=[l[0],r[0][1]]}return r}
const span=([a,b],names)=>a===b?names(a):`${names(a)}–${names(b)}`;
function describe(job,disp,fallback){
  const c=job.c,ref=next(job,Date.now());
  if(ref===null)return{text:'not in the next 12 months'};
  const tz=fallback?job.tz:disp,off=(wall(tz,ref)-wall(job.tz,ref))/60e3;
  let times,shift=0;const mins=c.min.sorted;
  if(mins.length>1){const every=`every ${mins[1]-mins[0]} min`;
    times=c.hour.all?every:every+', '+runs(c.hour.sorted,0,23).map(([a,b])=>`${hm(a*60+off)}–${hm((b+1)*60+off)}`).join(', ')}
  else if(c.hour.all){times=`hourly at :${String(((mins[0]+off)%60+60)%60).padStart(2,'0')}`}
  else{const ts=c.hour.sorted.map(h=>h*60+mins[0]+off);const sh=new Set(ts.map(t=>Math.floor(t/1440)));
    shift=sh.size===1?[...sh][0]:null;
    const hourly=ts.length>4&&ts.every((t,i)=>!i||t-ts[i-1]===60);
    const td=[...ts].sort((a,b)=>((a%1440)+1440)%1440-((b%1440)+1440)%1440);
    times=hourly?`hourly ${hm(ts[0])}–${hm(ts[ts.length-1])}`:'at '+td.map(hm).join(', ')}
  // Day names and dates are in the crontab's time zone: when the times move to
  // another day, shift weekdays; for dates, describe it in the crontab's time
  if(!fallback&&((shift===null&&!c.dow.all)||(shift!==0&&!c.dom.all)))return describe(job,disp,true);
  if(shift===null)shift=0;
  let days='',months=c.mon.all?'':runs(c.mon.sorted,1,12).map(r=>span(r,m=>MON[m-1])).join(', ');
  if(!c.dow.all){const ds=[...new Set(c.dow.sorted.map(d=>((d+shift)%7+7)%7))].sort((a,b)=>a-b);
    days=ds.length===1?DOWS[ds[0]]:runs(ds,0,6).map(r=>span(r,d=>DOW[d])).join(', ')}
  if(!c.dom.all){const dd=runs(c.dom.sorted,1,31).map(r=>span(r,d=>d)).join(', ');
    const one=c.dom.set.size===1,ord=d=>d+(d%10===1&&d!==11?'st':d%10===2&&d!==12?'nd':d%10===3&&d!==13?'rd':'th');
    const d2=c.mon.set.size===1?`${MON[c.mon.sorted[0]-1]} ${dd}`:one?`the ${ord(c.dom.sorted[0])} of the month`:`days ${dd}`;
    if(c.mon.set.size===1)months='';days=days?`${d2} or ${days}`:d2}
  if(!days&&!/^(every|hourly)/.test(times))days='daily';
  let text=[days,times].filter(Boolean).join(' ');text=text[0].toUpperCase()+text.slice(1);
  return{text,months,note:fallback&&job.tz!==disp?job.tz==='UTC'?'UTC':'New York time':''}}
const rows=[...table.querySelectorAll('tr.schedrow')].map(tr=>({tr,
  jobs:JSON.parse(tr.dataset.jobs).map(j=>({...j,c:parse(j.cron)}))}));
const sel=document.getElementById('tzsel'),local=Intl.DateTimeFormat().resolvedOptions().timeZone;
sel.options[0].textContent=`your time zone (${local})`;
try{const t=localStorage.getItem('tz');if(t&&[...sel.options].some(o=>o.value===t))sel.value=t}catch(e){}
const dispTz=()=>sel.value==='local'?local:sel.value;
function week(row,disp){const now=Date.now(),grid=row.tr.querySelector('.grid');
  const keys=[],labels=[];for(let k=0;k<7;k++){const p=parts(disp,now+k*DAY);keys.push(`${p.y}-${p.mon}-${p.dom}`);labels.push(`${DOW[p.dow]} ${MON[p.mon-1]} ${p.dom}`)}
  const cnt={};const pn=parts(disp,now);
  for(const j of row.jobs)for(const t of occ(j,now,now+7*DAY)){const p=parts(disp,t);const k=`${p.y}-${p.mon}-${p.dom}|${p.hour}`;cnt[k]=(cnt[k]||0)+1}
  const h=['<span></span>'];for(let x=0;x<24;x++)h.push(`<span class="h">${x%6?'':hm(x*60).replace(/:00/,'')}</span>`);
  for(let d=0;d<7;d++){h.push(`<span class="d">${labels[d]}</span>`);
    for(let x=0;x<24;x++){const n=cnt[`${keys[d]}|${x}`]||0,past=d===0&&x<pn.hour;
      h.push(`<span class="c${n?' on':''}${past?' past':''}" title="${labels[d]}, ${hm(x*60)}: ${n?n+' start'+(n>1?'s':''):'no start'}"></span>`)}}
  grid.innerHTML=h.join('')}
function render(){const disp=dispTz(),now=Date.now();
  hmFmt=new Intl.DateTimeFormat(undefined,{hour:'numeric',minute:'2-digit',timeZone:'UTC'});
  const abs=new Intl.DateTimeFormat(undefined,{timeZone:disp,weekday:'short',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});
  for(const row of rows){const lis=row.tr.querySelectorAll('.slots li');let best=null;
    row.jobs.forEach((j,i)=>{const d=describe(j,disp,false);const el=lis[i].querySelector('.desc');
      el.textContent=d.text;el.title=`cron: ${j.cron} (${j.tz})`;
      if(d.months){const m=document.createElement('span');m.className='muted';m.textContent=` · ${d.months}`;el.append(m)}
      if(d.note){const m=document.createElement('span');m.className='muted';m.textContent=` (${d.note})`;el.append(m)}
      j.next=next(j,now);if(j.next!==null&&(best===null||j.next<best))best=j.next});
    row.jobs.forEach((j,i)=>lis[i].classList.toggle('is-next',best!==null&&j.next===best&&row.jobs.length>1));
    const n=row.tr.querySelector('.nextrun');
    if(best===null){n.textContent='not in the next 12 months';n.title=''}
    else{n.textContent=rel(new Date(best));n.title=abs.format(best);n.classList.remove('muted')}
    const det=row.tr.querySelector('details.week');if(det.open)week(row,disp)}}
for(const row of rows)row.tr.querySelector('details.week').addEventListener('toggle',ev=>{if(ev.target.open)week(row,dispTz())});
sel.addEventListener('change',()=>{try{sel.value==='local'?localStorage.removeItem('tz'):localStorage.setItem('tz',sel.value)}catch(e){}render()});
render();setInterval(render,60e3);
})();
"""

JS = f"const ORDER={json.dumps(ORDER)};" + r"""
// Light/dark switch in the menu. Follows the system until it is used, then
// remembered in localStorage.
document.getElementById('hub-mode').addEventListener('click',()=>{
  const root=document.documentElement;
  const now=root.dataset.theme||(matchMedia('(prefers-color-scheme:dark)').matches?'dark':'light');
  root.dataset.theme=now==='dark'?'light':'dark';
  try{localStorage.setItem('theme',root.dataset.theme)}catch(e){}
});
const rtf=new Intl.RelativeTimeFormat('en',{numeric:'auto'});
const steps=[[60,'second'],[60,'minute'],[24,'hour'],[7,'day'],[4.35,'week'],[12,'month'],[Infinity,'year']];
function rel(d){let v=(d-Date.now())/1000;for(const[n,u]of steps){if(Math.abs(v)<n)return rtf.format(Math.round(v),u);v/=n}}
for(const t of document.querySelectorAll('time')){const d=new Date(t.dateTime);
t.title=d.toLocaleString();t.textContent=rel(d)}

// The section links mark the section at the top of the window
const tocLinks=[...document.querySelectorAll('.toc a')];
const heads=tocLinks.map(a=>document.getElementById(a.hash.slice(1)));
function markToc(){
  const y=stickyTop()+16;let cur=0;
  heads.forEach((h,i)=>{if(h&&h.getBoundingClientRect().top<=y)cur=i});
  if(innerHeight+scrollY>=document.documentElement.scrollHeight-2)cur=heads.length-1;
  tocLinks.forEach((a,i)=>i===cur?a.setAttribute('aria-current','true'):a.removeAttribute('aria-current'));
}
addEventListener('scroll',markToc,{passive:true});addEventListener('resize',markToc);

// Column headers stick right below the menu and the toolbar, whatever their height
const toolbar=document.querySelector('.toolbar');
function stickyTop(){return parseFloat(getComputedStyle(toolbar).top)+toolbar.offsetHeight}
const setSticky=()=>document.documentElement.style.setProperty('--sticky-top',stickyTop()+'px');
new ResizeObserver(setSticky).observe(toolbar);addEventListener('resize',setSticky);
markToc();

// Search, sort and the checkboxes that show quiet workflows and those
// without runs. State lives in the URL (?q=...&sort=attention&show=quiet),
// so a filtered view can be shared as a link.
const q=document.getElementById('q'),sort=document.getElementById('sort');
const body=document.getElementById('wfbody'),table=body.closest('table');
const groups=[...body.querySelectorAll('tr.group')],rows=[...body.querySelectorAll('tr.wfrow')];
const uses=[...document.querySelectorAll('tr.userow')];
const rels=[...document.querySelectorAll('tr.relrow')],relnone=document.getElementById('relnone');
const scheds=[...document.querySelectorAll('tr.schedrow')],schednone=document.getElementById('schednone');
const grouped=[...body.children],count=document.getElementById('count');
const none=document.getElementById('none'),usenone=document.getElementById('usenone');
const toggles=[...document.querySelectorAll('.toolbar input[type=checkbox]')];
const tWorkflows=document.getElementById('t-workflows'),tRepos=document.getElementById('t-repos');
const params=new URLSearchParams(location.search);
q.value=params.get('q')||'';sort.value=params.get('sort')==='attention'?'attention':'repo';
const showParam=(params.get('show')||'').split(',');
for(const t of toggles)t.checked=showParam.includes(t.value);
const plural=(n,w)=>`${n} ${w}${n===1?'':'s'}`;
function groupFlags(kept){const c={};for(const r of kept)for(const f of r.dataset.flags.split(',').filter(Boolean))c[f]=(c[f]||0)+1;
  return Object.entries(c).sort((a,b)=>ORDER[a[0]]-ORDER[b[0]]).map(([f,n])=>{const s=document.createElement('span');
  s.className='flag '+f.replace(/ /g,'-');s.textContent=`${n} ${f}`;return s})}
function apply(){
  const terms=q.value.toLowerCase().split(/\s+/).filter(Boolean);
  const hit=el=>terms.every(t=>el.dataset.search.includes(t));
  let shown=0;
  const shownFlags=new Set(toggles.filter(t=>t.checked).map(t=>t.value));
  // Rows the checkboxes keep: the counts follow them, the search doesn't
  const kept=rows.filter(r=>!r.dataset.hide||shownFlags.has(r.dataset.hide));
  for(const r of rows){const ok=kept.includes(r)&&hit(r);r.hidden=!ok;shown+=ok}
  for(const g of groups){const mine=kept.filter(r=>r.dataset.repo===g.dataset.repo);
    g.querySelector('.gcount').textContent=plural(mine.length,'workflow');
    g.querySelector('.gflags').replaceChildren(...groupFlags(mine));
    g.hidden=!mine.some(r=>!r.hidden)}
  tWorkflows.textContent=kept.length;tRepos.textContent=new Set(kept.map(r=>r.dataset.repo)).size;
  let ushown=0;for(const u of uses){const ok=hit(u);u.hidden=!ok;ushown+=ok}
  if(scheds.length){let sshown=0;for(const r of scheds){const ok=hit(r);r.hidden=!ok;sshown+=ok}schednone.hidden=sshown>0}
  if(rels.length){let rshown=0;for(const r of rels){const ok=hit(r);r.hidden=!ok;rshown+=ok}relnone.hidden=rshown>0}
  none.hidden=shown>0;usenone.hidden=ushown>0;
  const attention=sort.value==='attention';
  table.classList.toggle('by-attention',attention);
  const order=attention?[...rows].sort((a,b)=>a.dataset.rank-b.dataset.rank):grouped;
  for(const el of order)body.appendChild(el);
  body.appendChild(none);
  count.textContent=terms.length?`${shown} of ${kept.length} workflows`:'';
  const p=new URLSearchParams();if(q.value)p.set('q',q.value);if(attention)p.set('sort','attention');if(shownFlags.size)p.set('show',[...shownFlags].join(','));
  const qs=p.toString().replace(/%2C/g,',');history.replaceState(null,'',(qs?'?'+qs:location.pathname)+location.hash);
}
q.addEventListener('input',apply);sort.addEventListener('change',apply);for(const t of toggles)t.addEventListener('change',apply);
addEventListener('keydown',ev=>{
  if(ev.key==='/'&&document.activeElement!==q){ev.preventDefault();q.focus()}
  else if(ev.key==='Escape'&&document.activeElement===q){q.value='';apply()}
});
apply();
"""


# A copy of the website's menu, without its search. Icons: Bootstrap Icons, MIT.
HUB_BAR = f"""<header class="hub-bar">
<a class="hub-brand" href="{HUB_URL}/"><img src="logo.png" alt="" width="33" height="38">nflverse</a>
<nav aria-label="nflverse">
<a href="{HUB_URL}/packages.html">Packages</a>
<a href="{HUB_URL}/data.html">Data</a>
<a href="{HUB_URL}/news/">News</a>
<a href="{HUB_URL}/community.html">Community</a>
<a href="{HUB_URL}/citation.html">Citation</a>
<a href="{PAGE_URL}" aria-current="page">Status</a>
</nav>
<div class="hub-icons">
<a href="https://discord.com/invite/5Er2FBnnQa" aria-label="nflverse Discord"><svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M13.545 2.907a13.2 13.2 0 0 0-3.257-1.011.05.05 0 0 0-.052.025c-.141.25-.297.577-.406.833a12.2 12.2 0 0 0-3.658 0 8 8 0 0 0-.412-.833.05.05 0 0 0-.052-.025c-1.125.194-2.22.534-3.257 1.011a.04.04 0 0 0-.021.018C.356 6.024-.213 9.047.066 12.032q.003.022.021.037a13.3 13.3 0 0 0 3.995 2.02.05.05 0 0 0 .056-.019q.463-.63.818-1.329a.05.05 0 0 0-.01-.059l-.018-.011a9 9 0 0 1-1.248-.595.05.05 0 0 1-.02-.066l.015-.019q.127-.095.248-.195a.05.05 0 0 1 .051-.007c2.619 1.196 5.454 1.196 8.041 0a.05.05 0 0 1 .053.007q.121.1.248.195a.05.05 0 0 1-.004.085 8 8 0 0 1-1.249.594.05.05 0 0 0-.03.03.05.05 0 0 0 .003.041c.24.465.515.909.817 1.329a.05.05 0 0 0 .056.019 13.2 13.2 0 0 0 4.001-2.02.05.05 0 0 0 .021-.037c.334-3.451-.559-6.449-2.366-9.106a.03.03 0 0 0-.02-.019m-8.198 7.307c-.789 0-1.438-.724-1.438-1.612s.637-1.613 1.438-1.613c.807 0 1.45.73 1.438 1.613 0 .888-.637 1.612-1.438 1.612m5.316 0c-.788 0-1.438-.724-1.438-1.612s.637-1.613 1.438-1.613c.807 0 1.451.73 1.438 1.613 0 .888-.631 1.612-1.438 1.612"/></svg></a>
<a href="https://github.com/{ORG}" aria-label="nflverse on GitHub"><svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27s1.36.09 2 .27c1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8"/></svg></a>
<a href="{HUB_URL}/news/index.xml" aria-label="RSS feed of the news"><svg viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M14 1a1 1 0 0 1 1 1v12a1 1 0 0 1-1 1H2a1 1 0 0 1-1-1V2a1 1 0 0 1 1-1zM2 0a2 2 0 0 0-2 2v12a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V2a2 2 0 0 0-2-2z"/><path d="M5.5 12a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0m-3-8.5a1 1 0 0 1 1-1c5.523 0 10 4.477 10 10a1 1 0 1 1-2 0 8 8 0 0 0-8-8 1 1 0 0 1-1-1m0 4a1 1 0 0 1 1-1 6 6 0 0 1 6 6 1 1 0 1 1-2 0 4 4 0 0 0-4-4 1 1 0 0 1-1-1"/></svg></a>
<button type="button" id="hub-mode" aria-label="Toggle dark mode"><svg class="off" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M11 4a4 4 0 0 1 0 8H8a5 5 0 0 0 2-4 5 5 0 0 0-2-4zm-6 8a4 4 0 1 1 0-8 4 4 0 0 1 0 8M0 8a5 5 0 0 0 5 5h6a5 5 0 0 0 0-10H5a5 5 0 0 0-5 5"/></svg><svg class="on" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true"><path d="M5 3a5 5 0 0 0 0 10h6a5 5 0 0 0 0-10zm6 9a4 4 0 1 1 0-8 4 4 0 0 1 0 8"/></svg></button>
</div>
</header>"""


def page(data):
    wfs = sorted(
        (w for w in data["workflows"] if wf_key(w) not in WORKFLOWS_IGNORED),
        key=lambda w: (repo_key(w["repo"]), w["file"]),
    )
    count = lambda f: sum(f in w["flags"] for w in wfs)
    # The JS counts workflows and repos again for what the checkboxes show
    tiles = [
        ("", len(wfs), "workflows", "t-workflows"),
        ("", len({w["repo"] for w in wfs}), "repos", "t-repos"),
        ("bad" if count("failing") else "", count("failing"), "failing"),
        ("bad" if count("missed") else "", count("missed"), "missed runs"),
        ("warn" if count("disabled") else "", count("disabled"), "disabled"),
        ("warn" if count("quiet") else "", count("quiet"), "quiet"),
    ]
    rels = data.get("releases", [])
    tiles_html = "".join(
        f'<div class="tile {c}"><b' + (f' id="{i[0]}"' if i else "")
        + f">{n}</b><span>{e(l)}</span></div>"
        for c, n, l, *i in tiles
    )
    warn_html = ""
    if data["warnings"]:
        items = "".join(f"<li>{e(w)}</li>" for w in data["warnings"])
        warn_html = f'<h2 id="problems"><a href="#problems">Problems building this page</a></h2><ul class="muted">{items}</ul>'
    sections = [("runs", "Runs"), ("schedule", "Schedule"), ("releases", "Releases"),
                ("usage", "Usage by action"), ("how-to-read", "How to read this")]
    toc_html = "".join(f'<a href="#{i}">{t}</a>' for i, t in sections)
    if warn_html:
        toc_html += '<a class="bad" href="#problems">Problems building this page</a>'
    hidden = [hidden_as(w) for w in wfs]
    toggles_html = "".join(
        f'<label class="sub"><input type="checkbox" value="{v}"> Show {hidden.count(v)} {e(label)}</label>'
        for v, label in HIDDEN_FLAGS.values()
        if v in hidden
    )
    rows = []
    for repo in dict.fromkeys(w["repo"] for w in wfs):
        mine = [w for w in wfs if w["repo"] == repo]
        rows.append(group_row(repo, mine))
        rows += [workflow_row(w) for w in mine]
    rows = "\n".join(rows)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light dark">
<meta name="theme-color" content="#090e1a">
<title>nflverse workflow status</title>
<link rel="icon" type="image/png" sizes="32x32" href="favicon-32x32.png">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<meta name="description" content="{e(DESCRIPTION)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="nflverse">
<meta property="og:title" content="nflverse workflow status">
<meta property="og:description" content="{e(DESCRIPTION)}">
<meta property="og:url" content="{e(PAGE_URL)}">
<meta property="og:image" content="{e(PAGE_URL)}social-card.png">
<meta property="og:image:width" content="1200">
<meta property="og:image:height" content="630">
<meta property="og:image:alt" content="nflverse workflow status: every nflverse data workflow and how its recent runs went">
<meta name="twitter:card" content="summary_large_image">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Figtree:wght@400;500;600;700&amp;family=Fira+Code&amp;family=Kanit:wght@400;500&amp;display=swap">
<script>{THEME_HEAD}</script>
<style>{CSS}</style></head><body>
{HUB_BAR}
<main>
<h1>Workflow status</h1>
<div class="muted">Workflows that use <a href="https://github.com/{e(SELF)}">{e(SELF)}</a>
and the <a href="#releases">{e(DATA_REPO.split("/")[1])} releases</a> they build.
<a href="#schedule">When does my data update?</a>
Updated {time_tag(data['generated_at'])}. {data['repos_scanned']} public repos scanned.</div>
<nav class="toc" aria-label="Sections"><span class="toc-title">On this page</span>{toc_html}</nav>
<div class="tiles">{tiles_html}</div>

<div class="toolbar">
<input id="q" type="search" placeholder="Filter by repo, workflow, data, action or flag" aria-label="Filter workflows" autocomplete="off">
<label class="sub">Order <select id="sort" aria-label="Order">
<option value="repo">Grouped by repo</option>
<option value="attention">Needs attention first</option></select></label>
{toggles_html}
<span class="count" id="count" aria-live="polite"></span>
<span class="sub">Press <kbd>/</kbd> to search</span>
</div>

<h2 id="runs"><a href="#runs">Recent runs</a></h2>
<div class="legend"><span><i style="background:var(--ok)"></i>success</span>
<span><i style="background:var(--fail)"></i>failure</span>
<span><i style="background:var(--cancel)"></i>cancelled / skipped</span>
<span><i style="background:var(--run)"></i>running</span>
<span>Last {RUNS} runs, newest on the right, pull requests excluded.
<a href="#how-to-read">How to read this</a></span></div>
<div class="scroll"><table>
<thead><tr><th>Workflow</th><th>Runs</th><th>Last run · triggered by</th>
<th class="num">Median time</th></tr></thead>
<tbody id="wfbody">
{rows}
<tr class="none" id="none" hidden><td colspan="4">No workflows match</td></tr>
</tbody></table></div>

{schedule_section(data, wfs)}

<h2 id="releases"><a href="#releases">Data releases</a></h2>
<div class="legend"><span>Release tags of
<a href="https://github.com/{e(DATA_REPO)}/releases">{e(DATA_REPO)}</a>, the files the
<code>load_*()</code> functions read, newest first.
<a href="#how-to-read">How to read this</a></span></div>
<div class="scroll"><table>
<thead><tr><th>Tag</th><th>Newest file</th><th class="num">Season</th><th class="num">Datasets</th>
<th>Built by</th><th></th></tr></thead>
<tbody>
{release_rows(rels, wfs)}
<tr class="none" id="relnone"{" hidden" if rels else ""}><td colspan="6">{"No releases match" if rels else "No release data"}</td></tr>
</tbody></table></div>

<h2 id="usage"><a href="#usage">Usage by action</a></h2>
<div class="scroll"><table>
<thead><tr><th>Action</th><th class="num">Repos</th><th class="num">Workflows</th><th>Refs</th><th>Where</th></tr></thead>
<tbody>
{usage_rows(data['usage'])}
<tr class="none" id="usenone" hidden><td colspan="5">No actions match</td></tr>
</tbody></table></div>
<h2 id="how-to-read"><a href="#how-to-read">How to read this</a></h2>
<div class="help">
<p>Every workflow in a public {ORG} repo that uses an action from
<a href="https://github.com/{e(SELF)}">{e(SELF)}</a> shows up here, without registering it.
The page is rebuilt every hour from the GitHub API.</p>
<dl>
<dt><span class="flag failing">failing</span></dt>
<dd>The latest finished run failed or timed out. A cancelled run doesn't count.</dd>
<dt><span class="flag missed">missed</span></dt>
<dd>In the last 24 hours, at least one of the workflow's start times in the
<a href="#schedule">update schedule</a> passed without a run starting within
10 minutes: the server didn't start it or the dispatch failed. Only the crontab's
times are checked (GitHub's own schedules start too late for that), each one
from when it got into the crontab. Hover the flag in the schedule for the times.</dd>
<dt><span class="flag disabled">disabled</span></dt>
<dd>The workflow is switched off in GitHub (by hand, or after 60 days without repo activity), so nothing runs.</dd>
<dt><span class="flag quiet">quiet</span></dt>
<dd>No run for at least 3 days and at least 3 times its usual gap between runs.
Workflows that pause in the off-season show up here too, so it's a hint, not an error.
These are hidden unless you tick <i>Show … quiet</i> next to the filter, or they
also have a worse flag.</dd>
<dt><span class="flag no-runs">no runs</span></dt>
<dd>The workflow has never run, apart from pull requests. These are hidden unless
you tick <i>Show … without runs</i> next to the filter.</dd>
</dl>
<p><b>Runs</b>: the last {RUNS} runs, newest on the right, pull requests excluded;
hover or focus one for its result, trigger, time and duration, click it to open the run.
<b>Last run · triggered by</b>: when it started, and who started it with the API or the
Run button (such as a cron job outside GitHub), with the event if it wasn't a dispatch
(push, ...), or <i>GitHub schedule</i> (the workflow's own <code>cron</code>).
Hover a workflow's name for its full name and file.
<b>Median time</b>: how long the successful runs among them took.</p>
<p><b>Update schedule</b>: one row per workflow, with the release tags it uploads to
(what <code>load_*()</code> reads) and every time it is started. The times come from the
<code>cron</code> lines and are shown in the time zone you pick: your own by default.
The cron jobs run in New York time and follow its daylight saving time, so in other time
zones a run can move by an hour for a few weeks a year. <span class="flag quiet">GitHub
schedule</span> marks a workflow's own <code>cron</code>, which GitHub often starts hours
late. <b>Next run</b> is the next start of any of the workflow's times; the run then takes
about its median time. <b>Next 7 days</b> shows the hours with a start, in your chosen time
zone. A run doesn't always mean new data: a workflow uploads only what changed.</p>
<p><b>Data releases</b>: <b>Newest file</b> is the tag's last upload (the timestamp
files don't count). Workflows upload only when something changed, so an old date next
to a green workflow can be fine, such as no new games. <b>Datasets</b>: files counted
once whatever formats they come in (rds, csv, parquet, ...). <b>Season</b>: the latest season
in the names of the files from that last upload. <b>Built by</b>: the workflow that
uploads to the tag, with its own flags; <i>no workflow</i> means the tag is updated by
hand or not at all.</p>
</div>
{warn_html}
<footer>Built by <a href="https://github.com/{e(SELF)}/blob/main/.github/workflows/status-page.yaml">status-page.yaml</a>
every hour. Raw data: <a href="data.json">data.json</a>.</footer>
</main><script>{JS}{SCHED_JS}</script></body></html>
"""


def write_site(data):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "data.json").write_text(json.dumps(data, indent=1))
    (OUT_DIR / "index.html").write_text(page(data))
    for f in ASSETS.iterdir():
        shutil.copy2(f, OUT_DIR / f.name)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--from",
        dest="source",
        metavar="DATA_JSON",
        help="render the page from an existing data.json (path or URL) without fetching",
    )
    parser.add_argument(
        "--report-broken",
        action="store_true",
        help="post to Discord that this build of the status page failed (job `report`)",
    )
    args = parser.parse_args()
    if args.report_broken:
        report_broken()
        return
    if args.source:
        if args.source.startswith("https://"):
            with urllib.request.urlopen(args.source, timeout=30) as resp:
                data = json.load(resp)
        else:
            data = json.loads(Path(args.source).read_text())
        write_site(data)
        print(f"Rendered {OUT_DIR}/index.html from {args.source} ({data['generated_at']})")
        return

    repos_scanned, workflows = inventory()
    print(f"{len(workflows)} workflows in {repos_scanned} public repos use nflverse/actions")
    collect(workflows)
    data = {
        "generated_at": iso(NOW),
        "repos_scanned": repos_scanned,
        "workflows": workflows,
        "usage": usage(workflows),
        "releases": releases(workflows),
        "schedule": schedule(workflows),
        "warnings": warnings,
    }
    if WEBHOOK:
        data["alerts"] = send_alerts(workflows)
    write_site(data)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        bad = [w for w in workflows if "failing" in w["flags"]]
        with open(summary, "a") as f:
            f.write(
                f"{len(workflows)} workflows in {len({w['repo'] for w in workflows})} repos, "
                f"{len(bad)} failing, {len(warnings)} warnings\n\n"
            )
            for w in bad:
                f.write(f"- failing: [{w['repo']} {w['name']}]({w['url']})\n")
            for r in data["releases"]:
                for flag in r["flags"]:
                    f.write(f"- release {flag}: [{r['tag']}]({r['url']})\n")
    print(f"Wrote {OUT_DIR}/index.html, {len(warnings)} warnings")


if __name__ == "__main__":
    main()
