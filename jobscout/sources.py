"""One adapter per applicant-tracking system. Each turns a company's job board into normalized dicts.

Normalized job:
    key, ats, slug, company, id, title, url, apply_url, locations (list[str]), workplace,
    remote_flag, posted (YYYY-MM-DD or None), department, salary_min, salary_max,
    salary_varies (several ranges listed; this is the highest), description

An adapter raises when a board can't be read. When it could only read part of one, it says so in the
board's own ctx, so publish.py can keep yesterday's copy of what's missing:
    ctx["missing"]    set of job ids that are listed but whose details couldn't be fetched
    ctx["truncated"]  True if the listing itself was cut short

Greenhouse, Ashby, Lever and Jibe return a whole board (descriptions included) in a call or a few pages. Workday and
SmartRecruiters list jobs without descriptions, so details are fetched per job only for jobs that
look US-based, and cached between runs (see `detail_cache`).
"""

import re
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

from .core import (Pacer, Refused, classify_location, clearly_non_us, html_to_text, http_json, iso_day,
                   parse_salary, pretty_slug)


def _job(company, **fields):
    job = {"ats": company["ats"], "slug": company["slug"], "company": company["name"],
           "apply_url": None, "locations": [], "workplace": "", "remote_flag": False, "posted": None,
           "department": "", "salary_min": None, "salary_max": None, "salary_varies": False, "description": ""}
    job.update(fields)
    job["id"] = str(job["id"])
    job["key"] = f"{company['ats']}:{company['slug']}:{job['id']}"
    job["locations"] = [l.strip() for l in dict.fromkeys(job["locations"]) if l and l.strip()]
    if job["salary_max"] is None:
        job["salary_min"], job["salary_max"], job["salary_varies"] = parse_salary(job["description"], job["locations"])
    return job


# ---------------------------------------------------------------- Greenhouse

def greenhouse(company, ctx):
    data = http_json(f"https://boards-api.greenhouse.io/v1/boards/{company['slug']}/jobs"
                     "?content=true&pay_transparency=true",
                     timeout=60)
    for j in (data or {}).get("jobs", []):
        work = ""
        for m in j.get("metadata") or []:
            if re.search(r"location type|workplace|remote", m.get("name") or "", re.I):
                v = m.get("value")
                work = " ".join(v) if isinstance(v, list) else str(v or "")
        offices = j.get("offices") or []
        job = _job(company,
                   id=j["id"], title=(j.get("title") or "").strip(),
                   url=j.get("absolute_url"),
                   locations=[(j.get("location") or {}).get("name") or ""]
                   + [o.get("location") or o.get("name") or "" for o in offices],
                   workplace=work, remote_flag="remote" in work.lower(),
                   posted=iso_day(j.get("first_published") or j.get("updated_at")),
                   department=", ".join(d.get("name", "") for d in j.get("departments") or []),
                   description=html_to_text(j.get("content")))
        if job["salary_max"] is None:
            job["salary_min"], job["salary_max"], job["salary_varies"] = greenhouse_pay(j, job["locations"])
        yield job


# ---------------------------------------------------------------- Ashby

def ashby(company, ctx):
    data = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{company['slug']}"
                     "?includeCompensation=true", timeout=60)
    for j in (data or {}).get("jobs", []):
        if j.get("isListed") is False:
            continue
        work = j.get("workplaceType") or ""
        lo = hi = None
        for c in (j.get("compensation") or {}).get("summaryComponents") or []:
            if c.get("compensationType") == "Salary" and c.get("currencyCode") in ("USD", None):
                mult = 2080 if "HOUR" in (c.get("interval") or "") else 1
                lo = (c.get("minValue") or 0) * mult or None
                hi = (c.get("maxValue") or 0) * mult or None
        yield _job(company,
                   id=j["id"], title=(j.get("title") or "").strip(),
                   url=j.get("jobUrl"), apply_url=j.get("applyUrl"),
                   locations=[j.get("location") or ""]
                   + [s.get("location") or "" for s in j.get("secondaryLocations") or []],
                   workplace=work,
                   # isRemote is set when *any* location is remote; trust it only if the type agrees.
                   remote_flag=work.lower() == "remote" or (not work and bool(j.get("isRemote"))),
                   posted=iso_day(j.get("publishedAt")),
                   department=j.get("department") or "",
                   salary_min=lo, salary_max=hi,
                   description=j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")))


# ---------------------------------------------------------------- Lever

def lever(company, ctx):
    data = http_json(f"https://api.lever.co/v0/postings/{company['slug']}?mode=json", timeout=60)
    for j in data or []:
        cat = j.get("categories") or {}
        work = j.get("workplaceType") or ""
        locs = [cat.get("location") or ""] + list(cat.get("allLocations") or [])
        if work == "remote" and j.get("country") == "US":
            locs.append("Remote (US)")
        parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            parts.append(f"{lst.get('text', '')}\n{html_to_text(lst.get('content'))}")
        parts.append(j.get("additionalPlain") or "")
        sr = j.get("salaryRange") or {}
        lo = hi = None
        if sr.get("max") and sr.get("currency", "USD") == "USD":
            mult = 2080 if "hour" in (sr.get("interval") or "").lower() else 1
            lo, hi = (sr.get("min") or 0) * mult or None, sr["max"] * mult
        yield _job(company,
                   id=j["id"], title=(j.get("text") or "").strip(),
                   url=j.get("hostedUrl"), apply_url=j.get("applyUrl"),
                   locations=locs, workplace=work, remote_flag=work.lower() == "remote",
                   posted=iso_day(j.get("createdAt")),
                   department=cat.get("department") or cat.get("team") or "",
                   salary_min=lo, salary_max=hi,
                   description="\n\n".join(p for p in parts if p).strip())


# ---------------------------------------------------------------- Workday

_POSTED_RE = re.compile(r"(today|yesterday|(\d+)\+?\s*days?)", re.I)


def _workday_age(posted_on):
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 3 Days Ago' -> 3, '30+' -> 30."""
    m = _POSTED_RE.search(posted_on or "")
    if not m:
        return None
    word = m.group(1).lower()
    return 0 if word == "today" else 1 if word == "yesterday" else int(m.group(2))


_US_NAME_RE = re.compile(r"(united states( of america)?|usa?)$", re.I)
# Listings are only roughly newest-first: Walmart and Accenture run 20+ pages of old jobs, then fresh ones.
_WORKDAY_OLD_PAGES = 30


def workday_group(host):
    """The server group a Workday board lives on: "nvidia.wd5.myworkdayjobs.com" -> "wd5"."""
    return host.split(".")[1]


def make_pacers(companies):
    """One request pacer per Workday server group. Workday turns away clients that ask too fast."""
    return {workday_group(c["host"]): Pacer() for c in companies if c["ats"] == "workday"}


def _workday_pacer(company, ctx):
    return ctx.get("pacers", {}).get(workday_group(company["host"]))


def _workday_us_facet(facets, param=None):
    """The filter for US jobs, e.g. {"locationCountry": [id]}; None if the board has no country filter."""
    for f in facets or []:
        name = f.get("facetParameter") or param
        ids = [v["id"] for v in f.get("values") or [] if v.get("id") and "values" not in v
               and _US_NAME_RE.match((v.get("descriptor") or "").strip())]
        if ids and re.search("country", name or "", re.I):
            return {name: ids}
        nested = _workday_us_facet([v for v in f.get("values") or [] if "values" in v], name)
        if nested:
            return nested
    return None


def _workday_listing(base, applied, ctx, deadline, pacer=None):
    """Yield (posting, age) for recent jobs in one listing, stopping after a long run of old pages."""
    seen, offset, page_size, old_pages = set(), 0, 20, 0
    while offset < ctx["workday_max_jobs"]:
        if time.monotonic() > deadline:
            ctx["truncated"] = True
            return
        data = http_json(f"{base}/jobs", body={"appliedFacets": applied, "limit": page_size,
                                               "offset": offset, "searchText": ""}, timeout=45, pacer=pacer)
        postings = (data or {}).get("jobPostings") or []
        paths = {p.get("externalPath") for p in postings}
        if paths <= seen:
            break  # nothing, or past the end: some boards repeat earlier pages forever
        seen |= paths
        too_old = 0
        for p in postings:
            age = _workday_age(p.get("postedOn"))
            if age is not None and age >= ctx["max_age_days"]:
                too_old += 1
                continue
            yield p, age
        old_pages = old_pages + 1 if too_old == len(postings) else 0
        if old_pages >= _WORKDAY_OLD_PAGES or len(postings) < page_size:
            break
        offset += page_size


def _fill_details(needed, fetch, ctx, deadline):
    """Fetch missing per-job details a few at a time and store them in ctx["detail_cache"].

    needed: {cache_key: argument for fetch}. Failures, and anything left when the board's time
    budget runs out, are skipped; the next run picks them up (finished ones stay cached).
    """
    cache = ctx["detail_cache"]
    todo = [(k, a) for k, a in needed.items() if k not in cache]
    if not todo:
        return

    def one(item):
        key, arg = item
        if time.monotonic() > deadline:
            return
        try:
            cache[key] = fetch(arg)
        except Exception:
            pass

    with ThreadPoolExecutor(ctx.get("detail_workers", 4)) as pool:
        list(pool.map(one, todo))


def workday(company, ctx):
    # slug is "tenant/site"; host is e.g. "nvidia.wd5.myworkdayjobs.com"
    tenant, site = company["slug"].split("/", 1)
    base = f"https://{company['host']}/wday/cxs/{tenant}/{site}"
    today = date.today()
    pacer = _workday_pacer(company, ctx)
    now, stop = time.monotonic(), ctx.get("workday_stop", float("inf"))
    if now > stop:
        raise Refused("no time left for this Workday board")
    deadline = min(now + ctx.get("board_budget_s", 600), stop)

    # 1. Page through the listing for postings newer than max_age_days. The US filter reaches jobs that
    # a global board's 2,000-result limit hides; the full list keeps US jobs the filter leaves out.
    first = http_json(f"{base}/jobs", body={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
                      timeout=45, pacer=pacer)
    us_facet = _workday_us_facet((first or {}).get("facets"))
    listed, seen = [], set()
    for applied in ([us_facet] if us_facet else []) + [{}]:
        for p, age in _workday_listing(base, applied, ctx, deadline, pacer):
            path, loc_text = p.get("externalPath"), p.get("locationsText") or ""
            if not path or not p.get("title") or path in seen:
                continue
            multi = bool(re.match(r"\d+\s+locations?$", loc_text, re.I))
            if not applied and not multi and clearly_non_us(loc_text):
                continue  # skip the detail call; unrecognized places like "Main Campus" need its country
            seen.add(path)
            listed.append((p, age, f"workday:{company['slug']}:{path}"))

    # 2. Details (description, all locations, exact date) for jobs we haven't seen before.
    def fetch(path):
        info = (http_json(f"{base}{path}", timeout=45, pacer=pacer) or {}).get("jobPostingInfo") or {}
        extra, country = info.get("additionalLocations"), (info.get("country") or {}).get("descriptor") or ""
        abroad = country and country != "United States of America" and not extra
        return {
            "locations": [info.get("location") or ""] + list(extra or []),
            "country": country,
            "remote": info.get("remoteType") or "",
            "posted": info.get("startDate") or info.get("postedOnDate"),
            "url": info.get("externalUrl"),
            "description": "" if abroad else html_to_text(info.get("jobDescription"))[:15_000],  # never published
            "time_type": info.get("timeType") or "",
        }
    _fill_details({key: p["externalPath"] for p, _, key in listed}, fetch, ctx, deadline)

    for p, age, key in listed:
        detail = ctx["detail_cache"].get(key)
        if detail is None:
            ctx.setdefault("missing", set()).add(p["externalPath"])
            continue
        locs = [l for l in detail["locations"] if l] or [p.get("locationsText") or ""]
        if detail["country"] not in ("", "United States of America") and len(locs) == 1:
            continue  # the country field beats the text: "Remote - Kuala Lumpur", "Bristol"
        if detail["country"] == "United States of America" and not any(classify_location([l])[0] for l in locs):
            locs.append("United States")
        yield _job(company,
                   id=p["externalPath"], title=p["title"].strip(),
                   url=detail["url"] or f"https://{company['host']}/{site}{p['externalPath']}",
                   locations=locs,
                   workplace=detail["remote"], remote_flag=bool(re.search(r"remote", detail["remote"], re.I)),
                   posted=iso_day(detail["posted"]) or (today - timedelta(days=age or 0)).isoformat(),
                   department=detail["time_type"],
                   description=detail["description"])


# ---------------------------------------------------------------- SmartRecruiters

def smartrecruiters(company, ctx):
    base = f"https://api.smartrecruiters.com/v1/companies/{company['slug']}/postings"
    cutoff = (date.today() - timedelta(days=ctx["max_age_days"])).isoformat()
    deadline = time.monotonic() + ctx.get("board_budget_s", 600)

    listed, offset = [], 0  # cache keys say "2" because parsed salaries are cached: raise it when parsing changes
    while True:
        data = http_json(f"{base}?limit=100&offset={offset}", timeout=45) or {}
        content = data.get("content") or []
        for p in content:
            posted = iso_day(p.get("releasedDate"))
            if ((p.get("location") or {}).get("country") or "").lower() == "us" and not (posted and posted < cutoff):
                listed.append((p, posted, f"smartrecruiters2:{company['slug']}:{p['id']}"))
        offset += len(content)
        if not content or offset >= data.get("totalFound", 0):
            break

    def fetch(job_id):
        d = http_json(f"{base}/{job_id}", timeout=45) or {}
        text = _smartrecruiters_text(d)
        # Only salary and links are kept; readers fetch SmartRecruiters descriptions directly.
        loc = d.get("location") or {}
        lo, hi, varies = parse_salary(text, [f"{loc.get('city') or ''}, {loc.get('region') or ''}"])
        return {"url": d.get("postingUrl"), "apply_url": d.get("applyUrl"), "smin": lo, "smax": hi, "varies": varies}
    _fill_details({key: p["id"] for p, _, key in listed}, fetch, ctx, deadline)

    for p, posted, key in listed:
        detail = ctx["detail_cache"].get(key) or {}
        loc = p.get("location") or {}
        city = ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
        remote = bool(loc.get("remote"))
        yield _job(company,
                   id=p["id"], title=(p.get("name") or "").strip(),
                   url=detail.get("url") or f"https://jobs.smartrecruiters.com/{company['slug']}/{p['id']}",
                   apply_url=detail.get("apply_url"),
                   locations=[f"{city}, US" if city else "United States"] + (["Remote (US)"] if remote else []),
                   workplace="Remote" if remote else "", remote_flag=remote,
                   posted=posted,
                   department=(p.get("department") or {}).get("label") or "",
                   salary_min=detail.get("smin"), salary_max=detail.get("smax"),
                   salary_varies=detail.get("varies", False))


# ---------------------------------------------------------------- Jibe (iCIMS / Google Talent careers sites)
# slug is the careers host, e.g. "careers.publicisgroupe.com". The listing includes descriptions,
# but the API doesn't allow browser requests, so they're hosted with the dataset like Workday's.

_JIBE_WORK_RE = re.compile(r"remote|hybrid|h.brido|on-?site", re.I)


def _jibe_list(v):
    if isinstance(v, list):
        return v
    try:  # some sites return Python-repr strings: "['Hybrid']"
        import ast
        return ast.literal_eval(v) if isinstance(v, str) and v.startswith("[") else []
    except (ValueError, SyntaxError):
        return []


def jibe(company, ctx):
    host = company["slug"]
    cutoff = (date.today() - timedelta(days=ctx["max_age_days"])).isoformat()
    deadline = time.monotonic() + ctx.get("board_budget_s", 600)
    page = 1
    while time.monotonic() < deadline:
        data = http_json(f"https://{host}/api/jobs?page={page}&limit=100&country=United%20States"
                         "&sortBy=posted_date&descending=true", timeout=45) or {}
        jobs = [j.get("data") or {} for j in data.get("jobs") or []]
        for d in jobs:
            posted = iso_day(d.get("posted_date"))
            if posted and posted < cutoff:
                return  # newest first, so everything after this is older
            if not d.get("title") or not d.get("req_id"):
                continue
            tags = [t for k in sorted(d) if k.startswith("tags") for t in _jibe_list(d[k])]
            work = next((t for t in tags if isinstance(t, str) and _JIBE_WORK_RE.fullmatch(t.strip())), "")
            work = "Hybrid" if re.match(r"h.brido", work, re.I) else work
            locs = [l.strip() for l in (d.get("full_location") or "").split(";")] or [d.get("short_location") or ""]
            if (d.get("country_code") or "").upper() == "US" and not any(classify_location([l])[0] for l in locs):
                locs.append("United States")
            desc = "\n\n".join(html_to_text(d.get(k)) for k in ("description", "responsibilities", "qualifications")
                                if d.get(k))
            yield _job(company,
                       id=d["req_id"], title=d["title"].strip(),
                       url=f"https://{host}/jobs/{d.get('slug') or d['req_id']}?lang={d.get('language') or 'en-us'}",
                       apply_url=d.get("apply_url"),
                       locations=locs,
                       workplace=work, remote_flag=work.lower() == "remote",
                       posted=posted,
                       department=", ".join(_jibe_list(d.get("tags"))[:1]),
                       description=desc[:15_000])
        page += 1
        if not jobs or (page - 1) * 100 >= (data.get("totalCount") or 0):
            return
    ctx["truncated"] = True


ADAPTERS = {"greenhouse": greenhouse, "ashby": ashby, "lever": lever,
            "workday": workday, "smartrecruiters": smartrecruiters, "jibe": jibe}


# ---------------------------------------------------------------- one job, live
# The published dataset hosts Workday and Jibe descriptions only; the others are fetched on demand.
# Keep the description parts in sync with descriptionFor() in web/index.html.

_ROUTINE_FIELDS = {"first_name", "last_name", "preferred_name", "email", "phone", "resume", "resume_text",
                   "cover_letter", "cover_letter_text", "location", "country"}
_ROUTINE_RE = re.compile(
    r"linked ?in|website|portfolio url|github|\b(?:preferred|legal|first|last|middle|full)\b.{0,12}\bname\b|pronouns"
    r"|how did you (?:hear|find|learn)|where did you hear|referred|referral|\bsms\b|text messages?"
    r"|\bi (?:consent|verify|certify|acknowledge|understand|agree|confirm)|by (?:submitting|checking|selecting|clicking)"
    r"|privacy|arbitrat|(?:18|eighteen) years|zip code|postal code|(?:street|mailing|home) address"
    r"|current (?:employer|company|title|job title)|if (?:yes|other|so|you were)\b.{0,40}(?:explain|list|name|specify|enter)", re.I)
_ANSWER = {"textarea": "written answer", "input_file": "file upload"}


def screening_questions(job):
    """Required application questions worth knowing before applying: [{label, answer}].

    Contact details, resume, consent boxes and "how did you hear about us" are left out.
    """
    out = []
    for q in job.get("questions") or []:
        fields, label = q.get("fields") or [{}], re.sub(r"\s+", " ", html_to_text(q.get("label"))).strip()
        if not q.get("required") or fields[0].get("name") in _ROUTINE_FIELDS or not label or _ROUTINE_RE.search(label):
            continue
        choices = [str(v.get("label")) for v in fields[0].get("values") or []]
        answer = _ANSWER.get(fields[0].get("type"), "")
        if choices and [c.lower() for c in choices] not in (["yes", "no"], ["no", "yes"]):
            answer = " / ".join(choices) if len(choices) <= 6 and sum(map(len, choices)) < 160 else f"{len(choices)} choices"
        out.append({"label": label[:300], "answer": answer})
    return out


def greenhouse_pay(job, locations):
    """(min, max, varies) from Greenhouse's own pay ranges (US dollars only), by the same rules as pay in text."""
    parts = []
    for r in job.get("pay_input_ranges") or []:
        if r.get("currency_type") != "USD" or not r.get("min_cents") or not r.get("max_cents"):
            continue
        title = html_to_text(r.get("title"))
        hourly = " per hour" if re.search(r"\bhour", f"{title} {html_to_text(r.get('blurb'))}", re.I) else ""
        parts.append(f"{title}\n${r['min_cents'] / 100:.2f} - ${r['max_cents'] / 100:.2f}{hourly}")
    return parse_salary("\n\n".join(parts), locations)


def _smartrecruiters_text(d):
    sections = (d.get("jobAd") or {}).get("sections") or {}
    return "\n\n".join(f"{s.get('title', '')}\n{html_to_text(s.get('text'))}".strip()
                       for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation")
                       if (s := sections.get(k)) and s.get("text"))


def fetch_job(ats, slug, job_id, host=None, pacer=None, boards=None):
    """Look one job up on its own board. Returns a dict with:

    status       "open"; "closed" only when the board clearly says so; "maybe_closed" for Workday's
                 "permission denied", which removed postings give; "unknown" for anything else
    description  text, where the board gives it here ("" for Workday and Jibe, which are hosted)
    questions    required screening questions (Greenhouse)
    pay          (min, max, varies) from the board's own pay fields (Greenhouse), else None

    Timeouts, refusals and server errors are "unknown", never "closed". boards: a dict that keeps
    Ashby boards between calls, since Ashby has no single-job lookup.
    """
    out = {"status": "unknown", "description": "", "questions": [], "pay": None}
    try:
        if ats == "greenhouse":
            d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}"
                          "?questions=true&pay_transparency=true")
            if d:
                out.update(description=html_to_text(d.get("content")), questions=screening_questions(d),
                           pay=greenhouse_pay(d, [(d.get("location") or {}).get("name") or ""]))
        elif ats == "lever":
            d = http_json(f"https://api.lever.co/v0/postings/{slug}/{job_id}")
            if d:
                parts = [d.get("descriptionPlain") or ""]
                parts += [f"{l.get('text', '')}\n{html_to_text(l.get('content'))}" for l in d.get("lists") or []]
                parts.append(d.get("additionalPlain") or "")
                out["description"] = "\n\n".join(p for p in parts if p).strip()
        elif ats == "smartrecruiters":
            d = http_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{job_id}")
            if d:
                out["description"] = _smartrecruiters_text(d)
                if d.get("active") is False:  # closed postings still load; this is how they're marked
                    d = None
        elif ats == "ashby":
            boards = {} if boards is None else boards
            if slug not in boards:
                boards[slug] = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if not isinstance((boards[slug] or {}).get("jobs"), list):
                return out  # the whole board is missing, which says nothing about this job
            d = next((j for j in boards[slug]["jobs"] if j.get("id") == job_id), None)
            if d:
                out["description"] = d.get("descriptionPlain") or html_to_text(d.get("descriptionHtml"))
        elif ats == "workday":
            tenant, site = slug.split("/", 1)
            d = http_json(f"https://{host}/wday/cxs/{tenant}/{site}{job_id}", timeout=15, retries=0, pacer=pacer)
            if d and not d.get("jobPostingInfo"):
                return out
        else:
            return out  # Jibe has no lookup we've been able to confirm
        out["status"] = "open" if d else "closed"
    except urllib.error.HTTPError as err:
        if ats == "workday" and err.code == 403 and b"permission denied" in err.read(2000):
            out["status"] = "maybe_closed"
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- board validation (for discovery)

def probe(ats, slug, host=None):
    """Check a board exists. Returns (job_count, company_name) or None if not found."""
    if ats == "greenhouse":
        d = http_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
        if d is None:
            return None
        jobs = d.get("jobs", [])
        return len(jobs), (jobs[0].get("company_name") if jobs else None)
    if ats == "ashby":
        d = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        return None if d is None else (len(d.get("jobs", [])), None)
    if ats == "lever":
        d = http_json(f"https://api.lever.co/v0/postings/{slug}?mode=json&limit=200")
        return None if d is None else (len(d), None)
    if ats == "smartrecruiters":
        d = http_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=1")
        if not d or not d.get("totalFound"):
            return None  # SmartRecruiters returns an empty 200 for unknown companies
        return d["totalFound"], ((d.get("content") or [{}])[0].get("company") or {}).get("name")
    if ats == "jibe":
        d = http_json(f"https://{slug}/api/jobs?page=1&limit=1&country=United%20States")
        if not d or not d.get("jobs"):
            return None
        return d.get("totalCount") or 0, None
    if ats == "workday":
        tenant, site = slug.split("/", 1)
        base = f"https://{host}/wday/cxs/{tenant}/{site}"
        d = http_json(f"{base}/jobs", body={"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
        if d is None:
            return None
        name = None
        if d.get("jobPostings"):  # the employer's display name is only on a job's detail page
            info = http_json(base + d["jobPostings"][0]["externalPath"]) or {}
            name = (info.get("hiringOrganization") or {}).get("name")
        return d.get("total") or 0, name
    raise ValueError(ats)


def default_name(ats, slug):
    return pretty_slug(slug.split("/")[0])
