"""Reads the club's Activity List tab from a Google Sheet as CSV (read-only)."""
import csv
import io
import os
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime
from urllib.parse import quote

import aiohttp

SHEET_ID = os.getenv("SHEET_ID", "")
SHEET_TAB = os.getenv("SHEET_TAB", "Activity List")

_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATE_FIELDS = ("start", "end", "paperwork_due")


@dataclass
class Activity:
    category: str
    start: date
    end: date
    trip: str
    outcome: str
    leaders: list[str]
    on_call: str
    on_call_phone: str
    paperwork_resp: str
    paperwork_due: date | None
    ap_drafted: str
    ap_submitted: str
    ext_review: str
    web_drafted: str
    published: str
    groupchat: str

    def date_str(self) -> str:
        s = self.start.strftime("%a %d %b")
        if self.end != self.start:
            s += " – " + self.end.strftime("%a %d %b")
        return s

    def to_dict(self) -> dict:
        d = asdict(self)
        for f in _DATE_FIELDS:
            d[f] = d[f].isoformat() if d[f] else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Activity":
        d = dict(d)
        for f in _DATE_FIELDS:
            d[f] = date.fromisoformat(d[f]) if d.get(f) else None
        return cls(**d)


def _parse_date(value: str) -> date | None:
    m = _DATE_RE.search(value or "")
    return datetime.strptime(m.group(), "%Y-%m-%d").date() if m else None


def _clean(value: str) -> str:
    v = (value or "").strip()
    return "" if v.upper() == "N/A" or v == "-" else v


def parse_activities(csv_text: str) -> list[Activity]:
    rows = list(csv.reader(io.StringIO(csv_text)))
    header = rows[0]
    idx = {name: i for i, name in enumerate(header) if name}

    def get(row, name):
        i = idx.get(name)
        return row[i].strip() if i is not None and i < len(row) else ""

    out = []
    for row in rows[1:]:
        start = _parse_date(get(row, "Start Date"))
        if not start or not get(row, "Trip"):
            continue
        out.append(Activity(
            category=get(row, "Category"),
            start=start,
            end=_parse_date(get(row, "End Date")) or start,
            trip=get(row, "Trip"),
            outcome=get(row, "Outcome"),
            leaders=[x for x in (_clean(get(row, "Activity Leader 1")),
                                 _clean(get(row, "Activity Leader 2"))) if x],
            on_call=_clean(get(row, "On-Call Person")),
            on_call_phone=_clean(get(row, "On-Call Person Phone Number")),
            paperwork_resp=_clean(get(row, "Resp. for Paperwork")),
            paperwork_due=_parse_date(get(row, "Paperwork By")),
            ap_drafted=get(row, "AP & RA Drafted?"),
            ap_submitted=get(row, "AP & RA Submitted?"),
            ext_review=get(row, "External Review?"),
            web_drafted=get(row, "Website Event Drafted?"),
            published=get(row, "Published?"),
            groupchat=_clean(get(row, "Groupchat Links")),
        ))
    return sorted(out, key=lambda a: a.start)


CACHE_TTL = float(os.getenv("SHEET_CACHE_SECONDS", "60"))
_cache: dict[str, tuple[float, str]] = {}
_session: aiohttp.ClientSession | None = None


async def _get(url: str) -> str:
    """GET a CSV URL, reusing one HTTP session and caching results for CACHE_TTL seconds."""
    global _session
    hit = _cache.get(url)
    now = time.monotonic()
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    async with _session.get(url) as resp:
        resp.raise_for_status()
        text = await resp.text()
    _cache[url] = (now, text)
    return text


async def _fetch_csv(tab: str) -> str:
    return await _get(f"https://docs.google.com/spreadsheets/d/{SHEET_ID}/gviz/tq"
                      f"?tqx=out:csv&sheet={quote(tab)}")


async def fetch_activities() -> list[Activity]:
    return parse_activities(await _fetch_csv(SHEET_TAB))


# ---------- KP roster ----------

KP_TAB = os.getenv("KP_TAB", "KP Roster")
_KP_DATE_RE = re.compile(r"^([A-Za-z]{3})-(\d{1,2})-([A-Za-z]{3})$")  # e.g. Tue-03-Nov
_WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


@dataclass
class KPEntry:
    day: date
    week: str
    outcome: str
    people: list[str]


def _kp_date(value: str, today: date) -> date | None:
    """Roster dates have no year (Tue-03-Nov): pick the year whose weekday matches, nearest today."""
    m = _KP_DATE_RE.match(value.strip())
    if not m:
        return None
    wd, dd, mon = m.group(1).lower(), int(m.group(2)), m.group(3)
    best = None
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            d = datetime.strptime(f"{dd}-{mon}-{year}", "%d-%b-%Y").date()
        except ValueError:
            continue
        if _WEEKDAYS[d.weekday()] == wd and (best is None or abs(d - today) < abs(best - today)):
            best = d
    return best


def parse_kp(csv_text: str, today: date) -> list[KPEntry]:
    rows = list(csv.reader(io.StringIO(csv_text)))
    idx = {name: i for i, name in enumerate(rows[0]) if name}
    tl_cols = [i for name, i in idx.items() if re.fullmatch(r"TL \d+", name)]
    out, week = [], ""
    for row in rows[1:]:
        def cell(i):
            return row[i].strip() if i < len(row) else ""
        day = _kp_date(cell(idx["Date"]), today)
        if not day:
            continue
        week = cell(idx["Week"]) or week
        out.append(KPEntry(day=day, week=week, outcome=cell(idx["Outcome"]),
                           people=[cell(i) for i in tl_cols if cell(i)]))
    return sorted(out, key=lambda e: e.day)


async def fetch_kp(today: date) -> list[KPEntry]:
    return parse_kp(await _fetch_csv(KP_TAB), today)


# ---------- Green tape tracker ----------

GREENTAPE_SHEET_ID = os.getenv("GREENTAPE_SHEET_ID", "")
GREENTAPE_GID = os.getenv("GREENTAPE_GID", "")  # blank = first tab


@dataclass
class GreenTape:
    name: str
    # skill -> (1st assessment passed, 2nd assessment passed)
    skills: dict[str, tuple[bool, bool]]
    # "Wix Form + Wix Badge" columns: assessor name written once that round's Wix form is in
    assessors: tuple[str, str]

    @property
    def forms_needed(self) -> list[str]:
        return [r for r, who in zip(("1st", "2nd"), self.assessors) if not who]

    @property
    def complete(self) -> bool:
        return all(a and b for a, b in self.skills.values())

    @property
    def started(self) -> bool:
        return any(a or b for a, b in self.skills.values())


def parse_greentape(csv_text: str) -> list[GreenTape]:
    """Layout: row 1 = skill names (each spanning 2 cols), row 2 = 1st/2nd assessment, then people."""
    rows = list(csv.reader(io.StringIO(csv_text)))
    hdr_i = next(i for i, r in enumerate(rows) if r and r[0].strip().lower() == "name")
    names, subs = rows[hdr_i], rows[hdr_i + 1]

    def sub(i):
        return subs[i].strip().lower() if i < len(subs) else ""

    skill_cols, assessor_cols = {}, []
    for i, h in enumerate(names):
        h = h.strip()
        if not h or i == 0:
            continue
        if sub(i) == "1st assessment":  # not just "assessment": the Forms column's link contains it
            skill_cols[h] = (i, i + 1)
        elif "assessor" in sub(i):
            assessor_cols = [i, i + 1]

    out = []
    for row in rows[hdr_i + 2:]:
        def cell(i):
            return row[i].strip() if i < len(row) else ""
        name = " ".join(cell(0).split())
        if not name:
            continue
        out.append(GreenTape(
            name=name,
            skills={s: (cell(a).upper() == "TRUE", cell(b).upper() == "TRUE")
                    for s, (a, b) in skill_cols.items()},
            assessors=tuple(cell(i) for i in assessor_cols) if assessor_cols else ("", ""),
        ))
    return out


async def fetch_greentape() -> list[GreenTape]:
    url = f"https://docs.google.com/spreadsheets/d/{GREENTAPE_SHEET_ID}/export?format=csv"
    if GREENTAPE_GID:
        url += f"&gid={GREENTAPE_GID}"
    return parse_greentape(await _get(url))
