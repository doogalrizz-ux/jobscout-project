"""Scan every registered board and publish the public dataset.

Output (in `public/data/`):
    jobs.json         compact index of every US job posted in the last `max_age_days`
    desc/<file>.json  Workday and Jibe descriptions, one file per company: {job id: text}. Other boards
                      allow browsers to fetch descriptions directly, so those aren't hosted.

State between runs:
    first-seen dates come from the previous jobs.json (the published one via --prev-url, or the local copy)
    jobs on boards that couldn't be read today are carried forward from it until they pass the age limit
    Workday/SmartRecruiters details are cached in state/details.sqlite so each job is fetched once

Memory: each board is reduced to slim records the moment it finishes, and hosted descriptions are
written to disk right away, so a full run over thousands of boards stays small.
"""

import json
import os
import re
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from pathlib import Path

from .cache import DetailCache
from .core import classify_location, default_urls, http_json
from .discover import load_registry
from .sources import ADAPTERS, make_pacers, workday_group

ROOT = Path(__file__).resolve().parent.parent
STATE = ROOT / "state" / "details.sqlite"
FIELDS = ["c", "id", "title", "loc", "remote", "work", "smin", "smax", "posted", "seen", "url", "apply", "varies"]
MAX_DESC = 15_000
HOSTED_DESC = {"workday", "jibe"}  # boards whose descriptions browsers can't fetch themselves
WORKDAY_BUDGET_S = 100 * 60  # boards not reached in this time keep yesterday's jobs and go first tomorrow
MAX_FAILED_RISE = 0.10  # don't publish if the share of failed boards rose more than this since the last run
WARN_FAILED = 0.10


class TooManyFailures(Exception):
    pass


def desc_file(company):
    return f"{company['ats']}-{re.sub(r'[^A-Za-z0-9_-]', '_', company['slug'])}.json"


def work_label(workplace, remote):
    w = (workplace or "").lower().replace("_", "-")
    if remote or "remote" in w:
        return "Remote"
    return "Hybrid" if "hybrid" in w else "On-site" if re.search(r"on-?site|office", w) else ""


class Previous:
    """The last published index: first-seen dates, and each board's rows in case it fails today."""

    def __init__(self, index=None, base=None):
        self.base = base  # URL or local folder holding desc/
        self.rows = {}  # "ats:slug" -> {job id: row without the company column, in FIELDS order}
        self.failed = set((index or {}).get("failed_boards", []))
        stats = (index or {}).get("stats", {})
        self.failed_share = stats["boards_failed"] / stats["boards"] if stats.get("boards") else None
        if index:
            pos = {f: i for i, f in enumerate(index["fields"])}
            take = [pos.get(f) for f in FIELDS[1:]]
            names = [f"{c[1]}:{c[2]}" for c in index["companies"]]
            for r in index["jobs"]:
                self.rows.setdefault(names[r[pos["c"]]], {})[r[pos["id"]]] = [None if i is None else r[i] for i in take]

    def __len__(self):
        return sum(len(r) for r in self.rows.values())

    def descriptions(self, company):
        try:
            if isinstance(self.base, Path):
                return json.loads((self.base / "desc" / desc_file(company)).read_text(encoding="utf-8"))
            return http_json(f"{self.base}/desc/{desc_file(company)}", timeout=60) or {}
        except Exception:
            return {}


def load_previous(out_dir, prev_url):
    """The published index if a URL is given (a 404 means there isn't one yet), else the local copy.

    Any other download error stops the run: without the last index every job would look new, and
    nothing could be carried forward.
    """
    if prev_url:
        return Previous(http_json(prev_url, timeout=120), prev_url.rsplit("/", 1)[0])
    path = out_dir / "data" / "jobs.json"
    if path.exists():
        return Previous(json.loads(path.read_text(encoding="utf-8")), path.parent)
    return Previous()


ID, TITLE, LOC, POSTED, SEEN = (FIELDS.index(f) - 1 for f in ("id", "title", "loc", "posted", "seen"))


def scan_board(company, ctx, previous, today, cutoff):
    """Scan one board. Returns (jobs scanned, rows for recent US jobs, {id: hosted description}, jobs carried).

    ctx is this board's own copy. Raises if the board can't be read at all.
    """
    before = previous.rows.get(f"{company['ats']}:{company['slug']}", {})
    recently = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
    rows, descs, seen_sig, scanned = [], {}, set(), 0
    for job in ADAPTERS[company["ats"]](company, ctx):
        scanned += 1
        is_us, remote = classify_location(job["locations"], job["remote_flag"])
        if job["id"] in before:
            first_seen = before[job["id"]][SEEN]
        elif not before and job["posted"] and job["posted"] < recently:
            first_seen = job["posted"]  # a board that's new to us, or back after an outage: its backlog isn't news
        else:
            first_seen = today
        if not is_us or (job["posted"] or first_seen) < cutoff:
            continue
        loc = "; ".join(job["locations"][:5])[:160]
        sig = (job["title"].lower(), loc.lower())
        if sig in seen_sig:
            continue  # same role re-posted under several requisitions
        seen_sig.add(sig)
        # Store links only when they differ from the board's standard pattern.
        std_url, std_apply = default_urls(company["ats"], company["slug"], job["id"], company.get("host"))
        url = job["url"] if job["url"] != std_url else None
        apply = job["apply_url"] if job["apply_url"] and job["apply_url"] not in (std_apply, job["url"]) else None
        rows.append([job["id"], job["title"], loc, int(remote), work_label(job["workplace"], remote),
                     job["salary_min"], job["salary_max"], job["posted"], first_seen, url, apply,
                     int(job["salary_varies"])])
        if company["ats"] in HOSTED_DESC:
            descs[job["id"]] = job["description"][:MAX_DESC]

    # Only part of the board could be read: keep yesterday's copy of the rest.
    have, missing = {r[ID] for r in rows}, ctx.get("missing", set())
    kept = [r for r in recent_rows(before, cutoff)
            if r[ID] not in have and (ctx.get("truncated") or r[ID] in missing)
            and (r[TITLE].lower(), r[LOC].lower()) not in seen_sig]
    add_old_descriptions(company, kept, descs, previous)
    return scanned, rows + kept, descs, len(kept)


def recent_rows(board_rows, cutoff):
    return [r for r in board_rows.values() if (r[POSTED] or r[SEEN]) >= cutoff]


def add_old_descriptions(company, rows, descs, previous):
    if rows and company["ats"] in HOSTED_DESC:
        old = previous.descriptions(company)
        descs.update({r[ID]: old[r[ID]] for r in rows if r[ID] in old})


def carry_board(company, previous, cutoff):
    """Yesterday's still-recent rows and descriptions for a board that couldn't be read today."""
    rows, descs = recent_rows(previous.rows.get(f"{company['ats']}:{company['slug']}", {}), cutoff), {}
    add_old_descriptions(company, rows, descs, previous)
    return rows, descs


def check_failures(failed, boards, previous_share):
    """Raise TooManyFailures if far more boards failed than last time (or half of them, on a first run)."""
    share = failed / boards if boards else 0
    limit = 0.5 if previous_share is None else previous_share + MAX_FAILED_RISE
    if share > limit:
        raise TooManyFailures(f"{failed:,} of {boards:,} boards failed ({share:.0%}; the limit today is {limit:.0%}). "
                              "Nothing was published, so the last good data stays up.")
    return share


def publish(out_dir, prev_url=None, max_age_days=14, workers=24, limit=None, guard=True):
    """guard=False writes the dataset however many boards failed (for the personal report's local fallback)."""
    out_dir = Path(out_dir)
    data_dir = out_dir / "data"
    companies = load_registry()["companies"][:limit]
    previous = load_previous(out_dir, prev_url)
    cache = DetailCache(STATE)
    pacers = make_pacers(companies)
    # board_budget_s: one huge board can't hold up the run; unfinished details resume next time.
    ctx = {"max_age_days": max_age_days, "workday_max_jobs": 2000, "board_budget_s": 600, "detail_cache": cache,
           "pacers": pacers, "workday_stop": time.monotonic() + WORKDAY_BUDGET_S}
    today = date.today().isoformat()
    cutoff = (date.today() - timedelta(days=max_age_days)).isoformat()
    (data_dir / "desc").mkdir(parents=True, exist_ok=True)

    print(f"Scanning {len(companies)} boards ({len(previous)} jobs from last run, {len(cache)} cached details)...")
    started = time.time()

    def run(c):
        """Returns (jobs scanned, rows, jobs carried forward, error or None)."""
        t0, error = time.time(), None
        try:
            scanned, rows, descs, carried = scan_board(c, dict(ctx), previous, today, cutoff)
        except Exception as e:
            error = f"{type(e).__name__}: {str(e)[:80]}"
            rows, descs = carry_board(c, previous, cutoff)
            scanned, carried = 0, len(rows)
        if descs:
            (data_dir / "desc" / desc_file(c)).write_text(json.dumps(descs, ensure_ascii=False), encoding="utf-8")
        if time.time() - t0 > 180:
            print(f"  slow board: {c['name']} ({c['ats']}) {time.time() - t0:.0f}s, {len(rows)} US jobs")
        return scanned, rows, carried, error

    # Each Workday server group gets its own two threads, so waiting on a slow group never holds up other
    # boards. Boards that failed last time go first.
    pools = {None: ThreadPoolExecutor(workers), **{g: ThreadPoolExecutor(2) for g in pacers}}
    order = sorted(companies, key=lambda c: f"{c['ats']}:{c['slug']}" not in previous.failed)
    futures = {pools[workday_group(c["host"]) if c["ats"] == "workday" else None].submit(run, c): c for c in order}
    comp_rows, rows, failed, reasons = [], [], [], Counter()
    scanned_total = carried_total = 0
    for n, fut in enumerate(as_completed(list(futures)), 1):
        c = futures.pop(fut)
        scanned, records, carried, error = fut.result()
        del fut
        scanned_total += scanned
        carried_total += carried
        if error:
            failed.append(f"{c['ats']}:{c['slug']}")
            reasons[(c["ats"], error)] += 1
        if records:
            ci = len(comp_rows)
            comp_rows.append([c["name"], c["ats"], c["slug"],
                              desc_file(c) if c["ats"] in HOSTED_DESC else None, c.get("host")])
            rows.extend([ci] + r for r in records)
        if n % 250 == 0:
            print(f"  {n}/{len(companies)} boards, {len(rows):,} US jobs, {time.time() - started:.0f}s")
    for pool in pools.values():
        pool.shutdown()
    cache.close()

    for (ats, error), n in reasons.most_common(10):
        print(f"  failed: {n} {ats} boards, {error}")
    for g, p in sorted(pacers.items()):
        print(f"  Workday {g}: {p.requests:,} requests, {p.refusals} refused{' (stopped asking)' if p.closed else ''}")
    share = check_failures(len(failed), len(companies), previous.failed_share if guard else 1.0)
    if share > WARN_FAILED:
        prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") else "  WARNING: "
        print(f"{prefix}{len(failed):,} of {len(companies):,} boards failed ({share:.0%}); "
              f"{carried_total:,} jobs were carried forward from the last run")

    new_today = sum(1 for r in rows if r[1 + SEEN] == today)
    index = {
        "generated": datetime.now().astimezone().isoformat(timespec="seconds"),
        "max_age_days": max_age_days,
        "stats": {"boards": len(companies), "boards_failed": len(failed),
                  "jobs_scanned": scanned_total, "us_jobs": len(rows), "new_today": new_today,
                  "jobs_carried": carried_total, "by_ats": dict(Counter(c[1] for c in comp_rows))},
        "fields": FIELDS,
        "companies": comp_rows,
        "jobs": rows,
        "failed_boards": sorted(failed),
    }
    with open(data_dir / "jobs.json", "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, separators=(",", ":"))  # streams to disk
    current = {c[3] for c in comp_rows if c[3]}
    for old in (data_dir / "desc").glob("*.json"):
        if old.name not in current:
            old.unlink()
    mins = (time.time() - started) / 60
    print(f"Published {len(rows):,} US jobs from {len(comp_rows):,} companies ({scanned_total:,} scanned, "
          f"{new_today:,} new, {carried_total:,} carried forward, {len(failed)} boards failed) in {mins:.1f} min")
    return index


if __name__ == "__main__":
    publish(sys.argv[1] if len(sys.argv) > 1 else ROOT / "public")
