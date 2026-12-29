"""Shared helpers: HTTP, text cleanup, dates, salary parsing, and US-location detection."""

import html
import json
import re
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone

USER_AGENT = "JobScout/2.0 (+https://github.com/doogalrizz-ux/jobscout-project)"


# ---------------------------------------------------------------- HTTP

class Refused(Exception):
    """A server group keeps answering "too many requests", so this run has stopped asking it."""


class Pacer:
    """Spaces out requests to one server group and backs off when it says "too many requests".

    Each refusal doubles the gap and pauses the group; each success shrinks the gap a little. After
    `give_up` refusals in a row the group is left alone for the rest of the run.
    """

    def __init__(self, gap=0.5, max_gap=8.0, pause=20.0, give_up=6):
        self.gap = self.min_gap = gap
        self.max_gap, self.pause, self.give_up = max_gap, pause, give_up
        self.requests = self.refusals = self._streak = 0
        self._next = 0.0
        self._lock = threading.Lock()

    @property
    def closed(self):
        return self._streak >= self.give_up

    def wait(self):
        while True:
            with self._lock:
                if self.closed:
                    raise Refused("server group keeps refusing requests")
                now = time.monotonic()
                if now >= self._next:
                    self._next = now + self.gap
                    self.requests += 1
                    return
                delay = self._next - now
            time.sleep(delay)

    def ok(self):
        with self._lock:
            self._streak = 0
            self.gap = max(self.min_gap, self.gap * 0.97)

    def refused(self):
        with self._lock:
            self.refusals += 1
            self._streak += 1
            self.gap = min(self.max_gap, self.gap * 2)
            self._next = max(self._next, time.monotonic() + self.pause)


def http_json(url, body=None, timeout=30, retries=2, pacer=None):
    """GET (or POST when body is given) a URL and parse JSON.
    Returns None on 404/410; raises on other errors after retrying."""
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    for attempt in range(retries + 1):
        if pacer:
            pacer.wait()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                result = json.load(resp)
            if pacer:
                pacer.ok()
            return result
        except urllib.error.HTTPError as e:
            if e.code == 429 and pacer:
                pacer.refused()  # the next wait() sits out the pause
            elif pacer:
                pacer.ok()  # any other answer means the server is still talking to us
            if e.code in (404, 410):
                return None
            if attempt == retries or e.code in (400, 401, 403, 422):
                raise
            if not (e.code == 429 and pacer):
                time.sleep(2 * (attempt + 1) if e.code != 429 else 15)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == retries:
                raise
            time.sleep(2 * (attempt + 1))


# ---------------------------------------------------------------- text and dates

def html_to_text(s):
    if not s:
        return ""
    s = html.unescape(s)  # Greenhouse double-escapes its content
    s = re.sub(r"(?i)<br\s*/?>|</(p|div|h\d|ul|ol|tr)>", "\n", s)
    s = re.sub(r"(?i)<li[^>]*>", "\n- ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s).replace("\xa0", " ")
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def pretty_slug(slug):
    return re.sub(r"[-_]+", " ", slug).strip().title()


def clean_company_name(name):
    """Tidy legal-entity names from Workday: '2100 NVIDIA USA' -> 'NVIDIA', 'Acme, Inc.' -> 'Acme'."""
    if not name:
        return name
    name = re.sub(r"^\s*[\d\-_.]+\s+", "", name)
    name = re.sub(r"[\s,]+(inc|llc|l\.l\.c|ltd|corp|corporation|co|usa|us|na|n\.a|group|holdings|company)\.?\s*$",
                  "", name, flags=re.I)
    name = re.sub(r"[\s,]+(inc|llc|ltd|corp|usa|us)\.?\s*$", "", name, flags=re.I)  # "Foo USA, Inc."
    return name.strip(" ,") or None


def parse_date(value):
    """ISO string or epoch-ms -> aware datetime, or None."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc)
    try:
        d = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def iso_day(value):
    d = parse_date(value) if not isinstance(value, (date, datetime)) else value
    return d.date().isoformat() if isinstance(d, datetime) else (d.isoformat() if d else None)


# ---------------------------------------------------------------- job links
# The published index omits links that follow these patterns; readers rebuild them.
# Keep in sync with urlsFor() in web/index.html.

def default_urls(ats, slug, job_id, host=None):
    """(posting url, apply url) a job gets when its board uses the standard link format."""
    if ats == "ashby":
        u = f"https://jobs.ashbyhq.com/{slug}/{job_id}"
        return u, u + "/application"
    if ats == "lever":
        u = f"https://jobs.lever.co/{slug}/{job_id}"
        return u, u + "/apply"
    if ats == "greenhouse":
        u = f"https://job-boards.greenhouse.io/{slug}/jobs/{job_id}"
        return u, u
    if ats == "workday":
        u = f"https://{host}/{slug.split('/', 1)[1]}{job_id}"
        return u, u
    if ats == "smartrecruiters":
        u = f"https://jobs.smartrecruiters.com/{slug}/{job_id}"
        return u, u
    if ats == "jibe":
        return f"https://{slug}/jobs/{job_id}?lang=en-us", None
    return None, None


# ---------------------------------------------------------------- US location detection

STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA",
    "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT",
    "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM",
    "new york": "NY", "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK",
    "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC",
    "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "district of columbia": "DC", "puerto rico": "PR",
}
US_CITIES = [
    "nyc", "manhattan", "brooklyn", "san francisco", "los angeles", "chicago", "boston", "seattle",
    "austin", "dallas", "houston", "denver", "atlanta", "miami", "philadelphia", "phoenix",
    "san diego", "san jose", "palo alto", "mountain view", "menlo park", "sunnyvale", "redwood city",
    "oakland", "portland", "minneapolis", "detroit", "nashville", "charlotte", "raleigh", "pittsburgh",
    "salt lake city", "las vegas", "baltimore", "st. louis", "kansas city", "columbus", "cincinnati",
    "indianapolis", "tampa", "orlando", "jersey city", "hoboken", "irving", "plano", "cambridge, ma",
    "silicon valley", "bay area", "washington, d.c", "washington dc", "basking ridge", "ashburn",
    "albany", "albuquerque", "anchorage", "ann arbor", "bakersfield", "bellevue", "beverly hills",
    "boca raton", "boise", "bronx", "buffalo", "burlingame", "chapel hill", "charleston", "chattanooga",
    "cleveland", "cupertino", "danvers", "east hanover", "el paso", "el segundo", "evendale",
    "fort worth", "foster city", "fresno", "grand rapids", "greenville", "hartford", "honolulu", "irvine",
    "jacksonville", "knoxville", "long beach", "long island", "louisville", "mankato", "mclean",
    "memphis", "milwaukee", "new haven", "new orleans", "newark", "oklahoma city", "omaha", "oxnard",
    "pasadena", "penn state", "princeton", "rensselaer", "reston", "sacramento", "saint louis",
    "san antonio", "san mateo", "santa clara", "santa monica", "saugus", "schenectady", "scottsdale",
    "spokane", "st louis", "stamford", "staten island", "tacoma", "tarrytown", "tempe", "tucson",
    "tulsa", "waltham", "waukesha", "westchester", "woburn",
]
_STATE_ABBRS = "|".join(sorted(set(STATES.values())))
US_RE = re.compile(
    r"\b(united states|u\.s\.a?\.?|usa|us|americas|north america)\b"
    r"|\b(" + "|".join(re.escape(s) for s in list(STATES) + US_CITIES) + r")\b",
    re.I)
_STATE_TITLES = "|".join(sorted({a.title() for a in STATES.values()}))
# State codes next to a separator or in a recognizable spot. Case-sensitive.
US_ABBR_RE = re.compile(
    r"(?:^|[,\-|/(_]\s*)(?:" + _STATE_ABBRS + r")(?=\s*(?:$|[,\-|/)_]))"  # "Austin, TX" / "US-TX-Austin" / "AZ_Phoenix"
    r"|,\s*(?:" + _STATE_ABBRS + r")\b"  # "Aspen, CO (10020)" / "Omaha, NE Onsite"
    r"|\b(?:" + _STATE_ABBRS + r")\s+\d{5}\b"  # "Woodbridge NJ 07095"
    r"|[\w.)]\s+(?:" + _STATE_ABBRS + r")\s*$"  # "Tulsa OK"
    r"|^(?:" + _STATE_ABBRS + r")\s+\w"  # "NY office"
    r"|,\s*(?:" + _STATE_TITLES + r")\s*$"  # "Gainesville, Fl"
    r"|\bSF\b")
# US towns that share a name with a foreign place on the NON_US list.
US_NAMESAKE_RE = re.compile(r"\b(?:" + "|".join([
    "dublin,? (?:ca|oh|california|ohio)", "melbourne,? (?:fl|florida)", "vancouver,? (?:wa|washington)",
    "ontario,? (?:or|california|oregon)", "paris,? (?:tx|tn|ky|texas|tennessee|kentucky)",
    "london,? (?:ky|oh|kentucky|ohio)", "lima,? (?:oh|ohio)", "peru,? (?:il|illinois|indiana)",
    "berlin,? (?:ct|md|nh|nj|pa|wi|connecticut|maryland|new hampshire|new jersey|pennsylvania|wisconsin)",
    "hamburg,? (?:ny|nj|pa|new york|new jersey|pennsylvania)", "warsaw,? (?:va|indiana|virginia)",
    "malta,? (?:ny|new york)",
]) + r")\b", re.I)
EXPLICIT_US_RE = re.compile(r"\b(united states|u\.s\.a?\.?|usa|us)\b", re.I)
NON_US_RE = re.compile(r"\b(" + "|".join([
    "canada", "uk", "united kingdom", "england", "scotland", "wales", "ireland", "europe", "eu",
    "emea", "apac", "latam", "latin america", "asia", "africa", "middle east", "india", "germany",
    "france", "spain", "portugal", "italy", "netherlands", "belgium", "switzerland", "austria",
    "poland", "romania", "czechia", "czech republic", "slovakia", "hungary", "greece", "sweden",
    "norway", "denmark", "finland", "estonia", "lithuania", "latvia", "ukraine", "serbia", "croatia",
    "bulgaria", "turkey", "israel", "uae", "dubai", "saudi arabia", "egypt", "nigeria", "kenya",
    "south africa", "brazil", "(?<!new )mexico", "argentina", "colombia", "chile", "peru", "uruguay",
    "costa rica", "australia", "new zealand", "singapore", "japan", "china", "hong kong", "taiwan",
    "korea", "philippines", "vietnam", "thailand", "malaysia", "indonesia", "pakistan", "bangladesh",
    "toronto", "vancouver", "montreal", "ottawa", "calgary", "london", "dublin", "berlin", "munich",
    "hamburg", "frankfurt", "paris", "amsterdam", "madrid", "barcelona", "lisbon", "milan", "zurich",
    "stockholm", "copenhagen", "oslo", "helsinki", "warsaw", "krakow", "prague", "bucharest",
    "tel aviv", "bangalore", "bengaluru", "hyderabad", "pune", "mumbai", "chennai", "gurgaon",
    "gurugram", "noida", "delhi", "sydney", "melbourne", "tokyo", "seoul", "shanghai", "beijing",
    "shenzhen", "manila", "sao paulo", "são paulo", "buenos aires", "bogota", "bogotá", "medellin",
    "santiago", "lima", "cdmx", "guadalajara", "monterrey", "ontario", "quebec", "british columbia",
    "alberta", "afghanistan", "albania", "armenia", "azerbaijan", "bangkok", "bolivia", "bosnia", "brasil",
    "cambodia", "cyprus", "deutschland", "dominican republic", "ecuador", "el salvador", "ethiopia",
    "european union", "ghana", "gibraltar", "guatemala", "honduras", "iceland", "istanbul", "jakarta",
    "kazakhstan", "kuala lumpur", "kyiv", "luxembourg", "manitoba", "malta", "méxico", "mississauga",
    "morocco", "nepal", "newfoundland", "nicaragua", "nova scotia", "panama(?! city)", "paraguay",
    "russia", "rwanda", "santo domingo", "saskatchewan", "slovenia", "sri lanka", "tanzania", "türkiye",
    "uganda", "united arab emirates", "uzbekistan", "venezuela",
]) + r")\b", re.I)
# Workday-style ISO country codes: "Remote (IND)", "Remote-GBR", "GBR - Remote", "Toronto, CAN". Codes are
# matched case-sensitively and only in those spots, so street addresses and acronyms don't trip it.
COUNTRY_CODE_RE = re.compile(r"(?:^|\(|,\s*|>\s*|(?i:\bremote)\s*[-–:,]\s*)(" + "|".join([
    "IND", "CAN", "GBR", "AUS", "NZL", "MEX", "BRA", "ARG", "COL", "CHL", "PER", "URY", "CRI", "DEU",
    "FRA", "ESP", "PRT", "ITA", "IRL", "NLD", "BEL", "CHE", "AUT", "POL", "ROU", "CZE", "SWE", "NOR",
    "DNK", "FIN", "UKR", "TUR", "ISR", "ARE", "SAU", "EGY", "ZAF", "NGA", "KEN", "JPN", "CHN", "HKG",
    "TWN", "KOR", "SGP", "PHL", "MYS", "IDN", "VNM", "THA", "PAK",
]) + r")\b")
REMOTE_RE = re.compile(r"\b(remote|anywhere|distributed|work from home|wfh|virtual|telecommute)\b", re.I)
BARE_US_RE = re.compile(r"^\s*(united states( of america)?|usa|us|u\.s\.)\s*$", re.I)


def _non_us(s):
    return bool(NON_US_RE.search(s) or COUNTRY_CODE_RE.search(s))


def _is_us_string(s):
    if US_NAMESAKE_RE.search(s):
        return True
    pos = bool(US_RE.search(s) or US_ABBR_RE.search(s))
    # "Berlin, DE" or "Toronto, ON, Canada" look US but aren't
    return pos and (not _non_us(s) or bool(EXPLICIT_US_RE.search(s)))


def clearly_non_us(s):
    """True only when a location names somewhere abroad; False for US or unrecognized places."""
    return _non_us(s) and not _is_us_string(s)


def classify_location(locations, remote_flag=False):
    """Decide whether a job is open to US candidates and whether it's remote.

    Returns (is_us, is_remote). A remote location with no country at all ("Remote") counts as
    US, since that's what it nearly always means on US-focused boards.
    """
    us_onsite = us_remote = False
    any_remote_string = False
    # One string can list several places: "Boston, MA; Vancouver, Canada" or "London & San Francisco".
    for s in (part for loc in locations if loc for part in re.split(r"\s*[;|&]\s*", loc)):
        if REMOTE_RE.search(s) or BARE_US_RE.match(s):
            any_remote_string = True
            if _is_us_string(s) or not _non_us(s):
                us_remote = True
        elif _is_us_string(s):
            us_onsite = True
    if remote_flag and not any_remote_string:
        if us_onsite or not any(s for s in locations) or not any(_non_us(s) for s in locations if s):
            us_remote = True
    return (us_onsite or us_remote), us_remote


# ---------------------------------------------------------------- salary

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?![\d,]*\d)"
_K = r"\s?([kK](?![A-Za-z]))?"
_SEP = r"\s*(?:-|–|—|to)\s*"
_RANGE_RES = [
    re.compile(r"\$\s?" + _NUM + _K + r"(?:\.?\s?USD)?" + _SEP + r"(?:USD\s?|US)?\$?\s?" + _NUM + _K),
    re.compile(r"(?:USD|US\$)\s?" + _NUM + _K + _SEP + r"(?:USD\s?)?" + _NUM + _K),
    re.compile(_NUM + _K + r"\s?(?:USD|US\$)" + _SEP + _NUM + _K + r"\s?(?:USD|US\$)"),  # "184,000 USD - 287,500 USD"
]
# One stated salary, only when the wording leaves no doubt. "Starting at $X" is a floor, so it isn't used.
_SINGLE_RES = [
    re.compile(r"\b(?:salary|annual (?:base )?(?:pay|compensation)|base (?:pay|compensation))\b(?P<mid>[^$\n.;]{0,40}?)"
               r"(?:\bis|:|\bof|\bat)\s*(?:approximately |about |up to )?(?:USD\s?)?\$\s?" + _NUM + _K, re.I),
    re.compile(r"\$\s?" + _NUM + _K + r"(?:\s?USD)?\s*(?:/\s?(?:yr|year)\b|per (?:year|annum)\b|annually\b|annual (?:base )?salary\b)", re.I),
]
_FLOOR_RE = re.compile(r"\b(?:start(?:s|ing)?|minimum|min|from|least)\b|\bup from\b", re.I)
_BIG_RE = re.compile(r"\s?(?:[mb]n?\b|mm\b|million|billion|trillion)", re.I)
_HOUR_RE = re.compile(r"\bhourly\b|\b(?:per|an) hour\b|/\s?(?:hr|hour)\b|\bper hr\b", re.I)
_FOREIGN_RE = re.compile(r"\s?\b(?:CAD|AUD|NZD|SGD|HKD|EUR|GBP)\b")
_NOT_PAY_AFTER = re.compile(r"\b(?:stipend|allowance|reimburse\w*|credits?|budgets?|revenue|arr|funding|quota|portfolio|"
                            r"bonus|deals?|contracts?|savings)\b", re.I)
_NOT_PAY_BEFORE = re.compile(r"\b(?:stipend|allowance|reimbursement|budgets?|revenue|arr|funding|raised|quota|portfolio|bonus|"
                             r"deals?|contracts?)\b(?:\s+(?:of|from|between|range|ranging|is|up to|worth|size|sizes))*\s*:?\s*$", re.I)
_PAY_WORD = re.compile(r"\b(?:plus|and|with|base|salary|pay)\b|\+", re.I)
_OTE = r"\bote\b|on[- ]target|total (?:target |cash )*(?:comp|cash|earnings)"
_KIND_RE = re.compile(rf"(?P<ote>{_OTE})|(?P<base>\bbase\b)", re.I)
_KIND_AFTER_RE = re.compile(rf"\s*(?:USD\s*)?\(?\s*(?:(?P<ote>{_OTE})|(?P<base>base\b))", re.I)
_PLACE_AFTER_RE = re.compile(r"\s*(?:USD\s*)?(?:\(|(?:for|in)\s)[^$\n.;)]{0,80}", re.I)
_ELSEWHERE_RE = re.compile(r"\b(?:outside|excluding|except|other than|not in)\b", re.I)
_CITY_NAMES = [
    r"\bnew york\b|\bnyc\b|\bmanhattan\b|\bbrooklyn\b",
    r"\bsan francisco\b|\bsf\b|\bbay area\b",
    r"\bwashington,? d\.?c\b|\bdc\b",
]


def _annual(num, k, hourly):
    v = float(num.replace(",", "")) * (1000 if k else 1)
    return v * 2080 if hourly and v < 500 else v


def _is_hourly(text, m):
    before = re.split(r"\$|\n\s*\n", text[max(0, m.start() - 80):m.start()])[-1]  # may be the heading line above
    after = re.split(r"[\n$]", text[m.end():m.end() + 40])[0]
    return bool(_HOUR_RE.search(before) or _HOUR_RE.search(after))


def _is_pay(text, m):
    """False for stipends, budgets, funding rounds, revenue figures and amounts in other currencies."""
    before, after = text[max(0, m.start() - 60):m.start()], text[m.end():m.end() + 40]
    if re.search(r"(?:\b(?:CA|C|AU|A|NZ|S|HK))$", before) or _FOREIGN_RE.match(after) or _BIG_RE.match(after):
        return False
    if _NOT_PAY_BEFORE.search(before.split("\n")[-1]):
        return False
    noun = _NOT_PAY_AFTER.search(re.split(r"[.;,(\n]", after)[0])
    return not noun or bool(_PAY_WORD.search(after[:noun.start()]))


def _place_patterns(locations):
    """Regexes for the city and state names in a job's own locations."""
    out = set()
    for loc in locations:
        for part in re.split(r"\s*[;|&]\s*", loc or ""):
            low = part.lower()
            known = [rx for rx in _CITY_NAMES if re.search(rx, low)]
            out.update(known)
            city = part.split(",")[0].strip()
            if not known and "," in part and len(city) > 3 and not REMOTE_RE.search(city) and city.lower() not in STATES:
                out.add(rf"\b{re.escape(city.lower())}\b")
            for name, code in STATES.items():
                if re.search(rf"\b{name}\b", low) or re.search(rf"(?:^|,\s*){code}\b", part):
                    out.add(rf"\b{name}\b|(?-i:\b{code}\b)")
    return [re.compile(p, re.I) for p in out]


def parse_salary(text, locations=()):
    """Find a job's yearly pay in free text. Returns (min, max, varies) in USD; (None, None, False) if none.

    Small numbers count as hourly pay only when the text says so. When a posting lists several
    ranges (pay zones, levels), they are never blended: the one labeled with the job's own location
    wins, else the highest, with varies=True. Base pay is preferred over on-target earnings.
    """
    text = text or ""
    matches = {}
    for rx in _RANGE_RES:
        for m in rx.finditer(text):
            if not any(m.start() < e and s < m.end() for s, e in matches):
                matches[m.span()] = m
    found, prev_end = [], 0
    for m in sorted(matches.values(), key=lambda m: m.start()):
        n1, k1, n2, k2 = m.groups()
        if not _is_pay(text, m):
            prev_end = m.end()
            continue
        hourly = _is_hourly(text, m)
        # "$230 - $275K": the K covers both numbers
        lo = _annual(n1, k1 or (k2 and float(n1.replace(",", "")) < 1000), hourly)
        hi = _annual(n2, k2 or (k1 and float(n2.replace(",", "")) < 1000), hourly)
        # What the posting calls this range: the words just before it, and just after it.
        before = re.split(r"\n\s*\n|\.\s|;", text[max(prev_end, m.start() - 120):m.start()])[-1]
        kind = _KIND_AFTER_RE.match(text, m.end())
        place = _PLACE_AFTER_RE.match(text, m.end())
        prev_end = max(x.end() for x in (m, kind, place) if x)
        kind = kind or next(reversed(list(_KIND_RE.finditer(before))), None)
        if 20_000 <= lo <= hi <= 2_000_000:  # else monthly figures, etc.
            found.append((round(lo), round(hi), before, place.group(0) if place else "", bool(kind and kind.group("ote"))))
    if not found:
        for rx in _SINGLE_RES:
            for m in rx.finditer(text):
                after = text[m.end():m.end() + 12]
                if (re.match(_SEP + r"\$?\s?\d|\s*\+", after) or not _is_pay(text, m) or _HOUR_RE.match(after.lstrip())
                        or _FLOOR_RE.search(text[max(0, m.start() - 15):m.start()] + (m.groupdict().get("mid") or ""))):
                    continue
                num, k = m.groups()[-2:]
                v = _annual(num, k, False)
                if 20_000 <= v <= 2_000_000:
                    found.append((round(v), round(v), "", "", bool(re.search(_OTE, m.group(0), re.I))))
    if not all(f[4] for f in found):
        found = [f for f in found if not f[4]]  # base pay beats on-target earnings
    ranges = {f[:2] for f in found}
    if not ranges:
        return None, None, False
    if len(ranges) > 1:
        places = _place_patterns(locations)
        here = {f[:2] for f in found if any(p.search(label) and not _ELSEWHERE_RE.search(label)
                                            for p in places for label in f[2:4])}
        if len(here) == 1:
            return (*here.pop(), False)
        lo, hi = max(here or ranges, key=lambda r: (r[1], r[0]))
        return lo, hi, True
    return (*ranges.pop(), False)


def parse_salary_text(text):
    """(min, max) yearly USD pay found in free text, or (None, None)."""
    return parse_salary(text)[:2]
