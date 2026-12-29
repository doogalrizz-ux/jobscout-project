"""Your own application tracker: read a CSV export of it, and build rows to paste back into it.

Export the applications sheet as CSV into `private/` (git-ignored; any file name). The newest CSV there
with Company and Role columns is used. It's only read on this computer, for the personal report:
nothing from it goes into the published dataset, the JSON export or the AI scoring prompt.
"""

import csv
import re
from datetime import date, datetime
from pathlib import Path

from .core import clean_company_name

# Used when there's no export to copy the column order from.
DEFAULT_COLUMNS = ["Company", "Role Title", "Source", "Date Applied", "Status", "Contact / Recruiter",
                   "Contact Email/Phone", "Salary Range", "Location / Remote", "Next Step", "Next Step Date",
                   "Fit", "Notes"]
TODAY = "{today}"  # replaced with the current date when the button is clicked
_NYC_RE = re.compile(r"\bnew york\b|\bnyc\b|\bny city\b|\bmanhattan\b|\bbrooklyn\b", re.I)


def _field(header):
    """Which value belongs under a column header, or None to leave the column blank."""
    h = header.strip().lower()
    for start, field in (("company", "company"), ("role", "role"), ("job title", "role"), ("source", "source"),
                         ("date applied", "date"), ("status", "status"), ("salary", "salary"), ("location", "location")):
        if h.startswith(start):
            return field
    return None


def parse_day(text):
    """'2026-07-20', '7/17/26' or '7/17/2026' -> date; None if it's something else."""
    for fmt in ("%Y-%m-%d", "%m/%d/%y", "%m/%d/%Y"):
        try:
            return datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


def company_names(name):
    """The names a company goes by, as word tuples: 'Acme (Rocket App)' -> {('acme',), ('rocket', 'app')}."""
    parts = [re.sub(r"\([^)]*\)", " ", name)] + re.findall(r"\(([^)]*)\)", name)
    out = set()
    for p in parts:
        words = re.findall(r"[a-z0-9]+", (clean_company_name(p) or "").lower().replace("'", "").replace("&", " and "))
        if words:
            out.add(tuple(words))
    return out


def exact_company(a, b):
    """True if the names match in full, ignoring case, spacing, punctuation and legal suffixes."""
    return bool({"".join(x) for x in company_names(a)} & {"".join(y) for y in company_names(b)})


def same_company(a, b):
    """Loose match: same letters ('SampleWorks' / 'Sample Works'), or one name starts with the other
    ('Acme' / 'Acme Robotics'). Short first words must match in full."""
    for x in company_names(a):
        for y in company_names(b):
            if "".join(x) == "".join(y):
                return True
            short, long = sorted((x, y), key=len)
            if len("".join(short)) >= 4 and long[:len(short)] == short:
                return True
    return False


class Tracker:
    def __init__(self, columns=None, applications=(), path=None):
        self.columns = columns or DEFAULT_COLUMNS
        self.applications = list(applications)  # dicts: company, role, date, status, day
        self.path = path

    @property
    def note(self):
        """One line for the report footer: which export this is, and how old."""
        if not self.path:
            return "No tracker CSV found in private/, so past applications aren't shown."
        exported = date.fromtimestamp(self.path.stat().st_mtime)
        return f"Past applications from {self.path.name}, saved {exported:%b} {exported.day} ({len(self.applications)} rows)."

    def past(self, company):
        """Applications to this company, newest first."""
        hits = [a for a in self.applications if same_company(a["company"], company)]
        return sorted(hits, key=lambda a: a["day"] or date.min, reverse=True)

    def row(self, job):
        """One value per tracker column for this job; blank where you fill it in yourself."""
        values = {"company": job["company"], "role": job["title"], "source": "JobScout", "date": TODAY,
                  "status": "Applied", "salary": salary_cell(job), "location": location_cell(job)}
        return [_cell(values.get(_field(c), "")) for c in self.columns]


def _cell(text):
    """One line, no tabs, and never read as a formula or a quoted cell by the spreadsheet."""
    text = re.sub(r"\s+", " ", text).strip().lstrip('"')
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text


def salary_cell(job):
    """Thousands, like '210-250'."""
    lo, hi = job["salary_min"], job["salary_max"]
    if not hi:
        return ""
    lo_k, hi_k = round((lo or hi) / 1000), round(hi / 1000)
    return f"{lo_k}-{hi_k}" if lo_k != hi_k else str(hi_k)


def location_cell(job):
    """'Remote', 'NY City', or the city of the place that matched your filters."""
    if job["loc_label"].startswith("Remote"):
        return "Remote"
    place = (job.get("local_place") or job["location"].split(";")[0]).strip()
    city = place.split(",")[0].strip()
    return "NY City" if _NYC_RE.search(city) else city


def read_csv(path):
    """A Tracker from one CSV file, or None if it has no Company/Role header row near the top."""
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        rows = list(csv.reader(f))
    for n, header in enumerate(rows[:20]):
        fields = [_field(h) for h in header]
        if "company" in fields and "role" in fields:
            break
    else:
        return None
    while header and not header[-1].strip():
        header = header[:-1]
    at = {f: fields.index(f) for f in ("company", "role", "date", "status") if f in fields}
    apps = []
    for r in rows[n + 1:]:
        a = {f: r[at[f]].strip() if f in at and at[f] < len(r) else "" for f in ("company", "role", "date", "status")}
        if a["company"]:
            apps.append(a | {"day": parse_day(a["date"])})
    return Tracker(header, apps, Path(path))


def load(folder):
    """The newest usable CSV in `folder`; an empty Tracker if there isn't one. Never raises over a bad file."""
    files = sorted(Path(folder).glob("*.csv"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files:
        try:
            found = read_csv(p)
        except (OSError, csv.Error) as e:
            print(f"  couldn't read {p.name}: {e}")
            continue
        if found:
            return found
    return Tracker()
