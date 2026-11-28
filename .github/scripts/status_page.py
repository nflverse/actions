#!/usr/bin/env python3
"""Build the status page: which workflows use nflverse/actions, and how their
recent runs went.

Scans .github/workflows/ of every public, non-archived nflverse repo for
`uses: nflverse/actions/...@<ref>` and, for every workflow that has one,
reads its recent runs and the timing of its setup steps. Writes
OUT_DIR/index.html (the page) and OUT_DIR/data.json (everything the page
shows).

Private repos are skipped on purpose: the page is public.

Env: GH_TOKEN (contents and actions read on the org's repos), OUT_DIR
(default _site), RUNS (runs per workflow, default 20). Run it locally with
  GH_TOKEN=$(gh auth token) python3 .github/scripts/status_page.py
and open _site/index.html.
"""

import html
import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ORG = "nflverse"
TOKEN = os.environ["GH_TOKEN"]
OUT_DIR = Path(os.environ.get("OUT_DIR", "_site"))
RUNS = int(os.environ.get("RUNS", "20"))
SELF = os.environ.get("GITHUB_REPOSITORY", f"{ORG}/actions")
ROOT = Path(__file__).resolve().parents[2]

USES = re.compile(
    r"^\s*(?:-\s+)?uses:\s*['\"]?nflverse/actions/([^@\s'\"]+)@([^\s'\"#]+)"
)
STEP_START = re.compile(r"^(\s*)-\s+\S")
STEP_NAME = re.compile(r"^\s*(?:-\s+)?name:\s*['\"]?(.+?)['\"]?\s*$")

NOW = datetime.now(timezone.utc)
warnings = []


def warn(msg):
    warnings.append(msg)
    print(f"::warning::{msg}", file=sys.stderr)


def request(path, raw=False):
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
    """`uses:` of nflverse/actions in a workflow file, and the names of its
    setup steps (the jobs API reports steps by name)."""
    uses, setup_names = [], set()
    lines = text.splitlines()
    starts = [i for i, l in enumerate(lines) if STEP_START.match(l)] + [len(lines)]
    for a, b in zip(starts, starts[1:]):
        chunk = lines[a:b]
        name = None
        for line in chunk:
            m = STEP_NAME.match(line)
            if m and name is None:
                name = m.group(1)
            m = USES.match(line)
            if m:
                action, ref = m.group(1).rstrip("/"), m.group(2)
                uses.append({"action": action, "ref": ref})
                if action == "setup":
                    setup_names.add(name or f"Run nflverse/actions/setup@{ref}")
    return uses, setup_names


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
            uses, setup_names = scan_workflow(text)
            if uses:
                found.append(
                    {
                        "repo": name,
                        "path": f["path"],
                        "file": f["name"],
                        "uses": uses,
                        "setup_steps": sorted(setup_names),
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
        "branch": r.get("head_branch"),
        "attempt": r.get("run_attempt", 1),
        "status": r["status"],
        "conclusion": r.get("conclusion"),
        "created_at": r["created_at"],
        "duration_s": int((updated - started).total_seconds())
        if done and started and updated
        else None,
    }


def setup_seconds(repo, run_id, names):
    """Durations of the setup steps of every job of a run."""
    out = []
    jobs = get(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100")
    for job in jobs["jobs"]:
        for step in job.get("steps") or []:
            if step["name"] in names and step.get("completed_at"):
                d = ts(step["completed_at"]) - ts(step["started_at"])
                out.append(int(d.total_seconds()))
    return out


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


def collect(workflows):
    for w in workflows:
        repo = w["repo"]
        try:
            meta = get(f"repos/{repo}/actions/workflows/{w['file']}")
            runs = get(
                f"repos/{repo}/actions/workflows/{w['file']}/runs"
                f"?per_page={RUNS}&exclude_pull_requests=true"
            )["workflow_runs"]
        except urllib.error.HTTPError as e:
            warn(f"Can't read runs of {repo}/{w['path']}: HTTP {e.code}")
            meta, runs = {"name": w["file"], "state": "unknown"}, []
        w["name"] = meta.get("name") or w["file"]
        w["state"] = meta.get("state", "unknown")
        w["url"] = f"https://github.com/{repo}/actions/workflows/{w['file']}"
        w["runs"] = [run_summary(r) for r in runs]

        done = [r for r in w["runs"] if r["status"] == "completed"]
        ok = [r for r in done if r["conclusion"] == "success"]
        durations = [r["duration_s"] for r in ok if r["duration_s"] is not None]
        w["last_success"] = ok[0]["created_at"] if ok else None
        w["median_duration_s"] = int(statistics.median(durations)) if durations else None
        w["success_rate"] = round(len(ok) / len(done), 2) if done else None

        w["setup_s"] = None
        if ok and w["setup_steps"]:
            try:
                secs = setup_seconds(repo, ok[0]["id"], set(w["setup_steps"]))
                w["setup_s"] = int(statistics.median(secs)) if secs else None
            except urllib.error.HTTPError as e:
                warn(f"Can't read jobs of {repo} run {ok[0]['id']}: HTTP {e.code}")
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


# --- page -------------------------------------------------------------------

ORDER = {"failing": 0, "disabled": 1, "quiet": 2, "no runs": 3}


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


def run_cell(r):
    state = r["conclusion"] if r["status"] == "completed" else "running"
    label = (
        f"{state} · {r['event']} · {r['created_at'].replace('T', ' ').replace('Z', ' UTC')}"
        + (f" · {fmt_s(r['duration_s'])}" if r["duration_s"] is not None else "")
        + (f" · attempt {r['attempt']}" if r["attempt"] > 1 else "")
    )
    return (
        f'<a class="run {e(state)}" href="{e(r["url"])}" title="{e(label)}">'
        f'<span class="sr">{e(label)}</span></a>'
    )


def workflow_row(w):
    runs = "".join(run_cell(r) for r in reversed(w["runs"][:RUNS]))
    pad = '<span class="run empty"></span>' * (RUNS - len(w["runs"][:RUNS]))
    flags = "".join(f'<span class="flag {e(f.replace(" ", "-"))}">{e(f)}</span>' for f in w["flags"])
    rate = f"{round(w['success_rate'] * 100)}%" if w["success_rate"] is not None else "–"
    last = w["runs"][0]["created_at"] if w["runs"] else None
    actions = ", ".join(sorted({u["action"] for u in w["uses"]}))
    return f"""<tr>
<td class="wf"><a href="{e(w['url'])}">{e(w['name'])}</a>
<div class="sub"><a href="https://github.com/{e(w['repo'])}">{e(w['repo'].split('/')[1])}</a> · {e(w['file'])}</div>
<div class="sub muted">{e(actions)}</div></td>
<td class="runs"><div class="strip">{pad}{runs}</div></td>
<td>{time_tag(last)}</td>
<td>{time_tag(w['last_success'])}</td>
<td class="num">{rate}</td>
<td class="num">{fmt_s(w['median_duration_s'])}</td>
<td class="num">{fmt_s(w['setup_s'])}</td>
<td>{flags}</td>
</tr>"""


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
        rows.append(
            f"""<tr><td class="wf"><code>{e(action)}</code></td>
<td class="num">{len(repos)}</td><td class="num">{len(users)}</td>
<td>{", ".join(f"<code>{e(r)}</code>" for r in refs) or "–"}</td>
<td><details><summary>{len(users)} workflow{'s' * (len(users) != 1)}</summary><ul>{files}</ul></details></td></tr>"""
        )
    return "\n".join(rows)


CSS = """
:root{--bg:#fff;--fg:#1b1f24;--muted:#656d76;--line:#d8dee4;--head:#f6f8fa;
--ok:#1a7f37;--fail:#cf222e;--cancel:#8c959f;--run:#bf8700;--empty:#eaeef2;
--quiet-bg:#fff8c5;--quiet-fg:#7d4e00;--fail-bg:#ffebe9;--link:#0969da}
@media (prefers-color-scheme:dark){:root{--bg:#0d1117;--fg:#e6edf3;--muted:#8d96a0;
--line:#30363d;--head:#161b22;--ok:#3fb950;--fail:#f85149;--cancel:#6e7681;
--run:#d29922;--empty:#21262d;--quiet-bg:#3b2e00;--quiet-fg:#e3b341;
--fail-bg:#4c1a1a;--link:#4493f8}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
main{max-width:1280px;margin:0 auto;padding:24px 16px 48px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:36px 0 8px}
a{color:var(--link);text-decoration:none}a:hover{text-decoration:underline}
.muted{color:var(--muted)}.sub{font-size:12px;color:var(--muted)}
.tiles{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}
.tile{border:1px solid var(--line);border-radius:6px;padding:8px 14px;min-width:110px}
.tile b{display:block;font-size:22px;font-variant-numeric:tabular-nums}
.tile span{font-size:12px;color:var(--muted)}
.tile.bad b{color:var(--fail)}.tile.warn b{color:var(--quiet-fg)}
.scroll{overflow-x:auto;border:1px solid var(--line);border-radius:6px}
table{border-collapse:collapse;width:100%}
th,td{padding:8px 10px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}
tr:last-child td{border-bottom:0}
th{background:var(--head);font-size:12px;font-weight:600;color:var(--muted);white-space:nowrap}
td{white-space:nowrap}td.wf{white-space:normal;min-width:220px}
.num{text-align:right;font-variant-numeric:tabular-nums}
.strip{display:flex;gap:2px}
.run{display:block;width:10px;height:22px;border-radius:2px;background:var(--cancel)}
.run.success{background:var(--ok)}.run.failure,.run.timed_out,.run.startup_failure{background:var(--fail)}
.run.running{background:var(--run)}.run.empty{background:var(--empty)}
.run:hover{outline:2px solid var(--fg);outline-offset:1px}
.flag{display:inline-block;font-size:11px;font-weight:600;padding:1px 7px;border-radius:10px;
margin:0 4px 2px 0;background:var(--quiet-bg);color:var(--quiet-fg)}
.flag.failing{background:var(--fail-bg);color:var(--fail)}
.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0)}
code{font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
ul{margin:6px 0 0;padding-left:18px}summary{cursor:pointer;color:var(--link)}
.legend{display:flex;gap:14px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin:8px 0}
.legend i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:4px;vertical-align:-1px}
footer{margin-top:32px;font-size:12px;color:var(--muted)}
"""

JS = """
const rtf=new Intl.RelativeTimeFormat('en',{numeric:'auto'});
const steps=[[60,'second'],[60,'minute'],[24,'hour'],[7,'day'],[4.35,'week'],[12,'month'],[Infinity,'year']];
function rel(d){let v=(d-Date.now())/1000;for(const[n,u]of steps){if(Math.abs(v)<n)return rtf.format(Math.round(v),u);v/=n}}
for(const t of document.querySelectorAll('time')){const d=new Date(t.dateTime);
t.title=d.toLocaleString();t.textContent=rel(d)}
"""


def page(data):
    wfs = sorted(
        data["workflows"],
        key=lambda w: (min((ORDER[f] for f in w["flags"]), default=9), w["repo"], w["file"]),
    )
    count = lambda f: sum(f in w["flags"] for w in wfs)
    tiles = [
        ("", len(wfs), "workflows"),
        ("", len({w["repo"] for w in wfs}), "repos"),
        ("bad" if count("failing") else "", count("failing"), "failing"),
        ("warn" if count("disabled") else "", count("disabled"), "disabled"),
        ("warn" if count("quiet") else "", count("quiet"), "quiet"),
    ]
    tiles_html = "".join(
        f'<div class="tile {c}"><b>{n}</b><span>{e(l)}</span></div>' for c, n, l in tiles
    )
    warn_html = ""
    if data["warnings"]:
        items = "".join(f"<li>{e(w)}</li>" for w in data["warnings"])
        warn_html = f'<h2>Problems building this page</h2><ul class="muted">{items}</ul>'
    rows = "\n".join(workflow_row(w) for w in wfs)
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>nflverse workflow status</title>
<style>{CSS}</style></head><body><main>
<h1>nflverse workflow status</h1>
<div class="muted">Workflows that use <a href="https://github.com/{e(SELF)}">{e(SELF)}</a>.
Updated {time_tag(data['generated_at'])}. {data['repos_scanned']} public repos scanned.</div>
<div class="tiles">{tiles_html}</div>

<h2>Recent runs</h2>
<div class="legend"><span><i style="background:var(--ok)"></i>success</span>
<span><i style="background:var(--fail)"></i>failure</span>
<span><i style="background:var(--cancel)"></i>cancelled / skipped</span>
<span><i style="background:var(--run)"></i>running</span>
<span>Last {RUNS} runs, newest on the right, pull requests excluded.
<b>quiet</b>: no run for much longer than usual (off-season workflows too).</span></div>
<div class="scroll"><table>
<thead><tr><th>Workflow</th><th>Runs</th><th>Last run</th><th>Last success</th>
<th class="num">Success</th><th class="num">Median time</th><th class="num">Setup</th><th></th></tr></thead>
<tbody>
{rows}
</tbody></table></div>
<div class="sub" style="margin-top:6px">Median time: successful runs. Setup: median of the
<code>setup</code> steps in the last successful run.</div>

<h2>Usage by action</h2>
<div class="scroll"><table>
<thead><tr><th>Action</th><th class="num">Repos</th><th class="num">Workflows</th><th>Refs</th><th>Where</th></tr></thead>
<tbody>
{usage_rows(data['usage'])}
</tbody></table></div>
{warn_html}
<footer>Built by <a href="https://github.com/{e(SELF)}/blob/main/.github/workflows/status-page.yaml">status-page.yaml</a>
every hour. Raw data: <a href="data.json">data.json</a>.</footer>
</main><script>{JS}</script></body></html>
"""


def main():
    repos_scanned, workflows = inventory()
    print(f"{len(workflows)} workflows in {repos_scanned} public repos use nflverse/actions")
    collect(workflows)
    data = {
        "generated_at": iso(NOW),
        "repos_scanned": repos_scanned,
        "workflows": workflows,
        "usage": usage(workflows),
        "warnings": warnings,
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUT_DIR / "data.json").write_text(json.dumps(data, indent=1))
    (OUT_DIR / "index.html").write_text(page(data))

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
    print(f"Wrote {OUT_DIR}/index.html, {len(warnings)} warnings")


if __name__ == "__main__":
    main()
