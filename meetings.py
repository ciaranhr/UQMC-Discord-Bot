"""Read-only Google Drive access (service account) for committee meeting to-do tables and the exec list.

Minutes live in MEETINGS_FOLDER_ID / <year> / "YYYY.MM.DD - 02-MIN - Committee - <place>" (Google Docs).
Each has a table with columns Name | To do | Status | Comments; that table is the only thing parsed.
"""
import asyncio
import csv
import io
import os
import re
from dataclasses import dataclass, field
from datetime import date
from html.parser import HTMLParser

import aiohttp

SA_FILE = os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE", "")
MEETINGS_FOLDER_ID = os.getenv("MEETINGS_FOLDER_ID", "")
EXEC_SHEET_ID = os.getenv("EXEC_SHEET_ID", "")
MINUTES_MARKER = os.getenv("MINUTES_MARKER", "02-MIN - Committee")
API = "https://www.googleapis.com/drive/v3/files"

_creds = None
_session: aiohttp.ClientSession | None = None


def enabled() -> bool:
    return bool(SA_FILE) and os.path.exists(SA_FILE)


async def _token() -> str:
    global _creds
    from google.oauth2 import service_account
    import google.auth.transport.requests
    if _creds is None:
        _creds = service_account.Credentials.from_service_account_file(
            SA_FILE, scopes=["https://www.googleapis.com/auth/drive.readonly"])
    if not _creds.valid:
        await asyncio.to_thread(_creds.refresh, google.auth.transport.requests.Request())
    return _creds.token


async def _get(url: str, params: dict) -> aiohttp.ClientResponse:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    headers = {"Authorization": f"Bearer {await _token()}"}
    resp = await _session.get(url, params=params, headers=headers)
    if resp.status >= 400:
        raise RuntimeError(f"Google Drive {resp.status}: {(await resp.text())[:200]}")
    return resp


async def _list(q: str, order: str = "name desc", n: int = 20) -> list[dict]:
    resp = await _get(API, {"q": q + " and trashed=false", "orderBy": order,
                            "pageSize": str(n), "fields": "files(id,name)"})
    return (await resp.json()).get("files", [])


async def _export(file_id: str, mime: str) -> str:
    return await (await _get(f"{API}/{file_id}/export", {"mimeType": mime})).text()


# ---------- exec list ----------

@dataclass
class Exec:
    name: str
    role: str

    @property
    def first(self) -> str:
        return self.name.split()[0]


async def fetch_execs() -> list[Exec]:
    rows = list(csv.DictReader(io.StringIO(await _export(EXEC_SHEET_ID, "text/csv"))))
    return [Exec(" ".join(r["Name"].split()), " ".join(r.get("Exec Role", "").split()))
            for r in rows if r.get("Name", "").strip()]


# ---------- minutes ----------

@dataclass
class Meeting:
    title: str
    url: str
    day: date | None
    rows: list[tuple[str, str, str, str]] = field(default_factory=list)  # who, task, status, comments


async def latest_meeting() -> Meeting | None:
    """Newest committee minutes: newest numeric year folder that contains any."""
    years = await _list(f"'{MEETINGS_FOLDER_ID}' in parents and "
                        "mimeType='application/vnd.google-apps.folder'", n=100)
    years = sorted((y for y in years if y["name"].strip().isdigit()), key=lambda y: y["name"], reverse=True)
    for y in years[:3]:
        docs = await _list(f"'{y['id']}' in parents and mimeType='application/vnd.google-apps.document' "
                           f"and name contains '{MINUTES_MARKER}'")
        docs = [d for d in docs if re.match(r"\d{4}\.\d{2}\.\d{2}", d["name"])]
        if docs:
            d = max(docs, key=lambda d: d["name"])
            y_, m_, d_ = map(int, d["name"][:10].split("."))
            html = await _export(d["id"], "text/html")
            return Meeting(d["name"], f"https://docs.google.com/document/d/{d['id']}/edit",
                           date(y_, m_, d_), todo_rows(html))
    return None


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tables, self.cell = [], None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables.append([])
        elif tag == "tr" and self.tables:
            self.tables[-1].append([])
        elif tag in ("td", "th"):
            self.cell = []
        elif tag in ("br", "p", "li") and self.cell:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.cell is not None and self.tables and self.tables[-1]:
            self.tables[-1][-1].append(" ".join("".join(self.cell).split()))
            self.cell = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def todo_rows(html: str) -> list[tuple[str, str, str, str]]:
    """Rows of every table whose header is Name | To do | ... ; empty rows skipped."""
    p = _Tables()
    p.feed(html)
    out = []
    for t in p.tables:
        if not t:
            continue
        head = [h.lower().strip(" :*") for h in t[0]]
        if not (head and head[0] == "name" and any(h.startswith("to do") for h in head)):
            continue
        idx = {k: next((i for i, h in enumerate(head) if h.startswith(k)), None)
               for k in ("name", "to do", "status", "comment")}

        def col(r, k):
            i = idx[k]
            return r[i].strip() if i is not None and i < len(r) else ""

        for r in t[1:]:
            if col(r, "to do"):
                out.append((col(r, "name"), col(r, "to do"), col(r, "status"), col(r, "comment")))
    return out


# ---------- who is responsible ----------

EVERYONE = "Everyone"
_ALL = {"all", "everyone", "exec", "execs", "committee", "new exec", "incoming exec", "incoming",
        "new", "all exec", "whole exec", "new execs"}
_ROLE_ALIASES = {"pres": "president", "prez": "president", "tres": "treasurer", "treas": "treasurer",
                 "sec": "secretary", "vp trips": "vice-president (trips)", "vpt": "vice-president (trips)",
                 "vp community": "vice-president (community", "vpc": "vice-president (community",
                 "qm": "quartermaster", "social media": "social media", "socials": "social events",
                 "publications": "publications", "website": "website", "pubs": "publications"}
_NICKNAMES = {"dani": "daniel", "dan": "daniel", "danny": "daniel", "mitch": "mitchell",
              "madeleine": "maddy", "madi": "maddy", "sam": "sam", "tom": "tom", "tim": "tim"}
_DONE = re.compile(r"\b(done|complete[d]?|finished|yes|y|✓|✔|✅)\b", re.I)


def is_done(status: str) -> bool:
    return bool(status) and bool(_DONE.search(status) or status.strip() in ("✓", "✔", "✅"))


def resolve(who: str, execs: list[Exec]) -> list[str]:
    """'Brogan/Ciaran' -> two exec names; 'Pres/Tres/Sec' -> by role; 'All' -> EVERYONE;
    anyone not on the exec list is kept as written (e.g. outgoing exec)."""
    out: list[str] = []
    chunks = [c.strip() for c in re.split(r"[/,&+]|\band\b", who, flags=re.I) if c.strip()]
    for chunk in chunks:
        low = " ".join(chunk.lower().split())
        if low in _ALL or low.endswith(" exec") and low.split()[0] in ("new", "incoming", "all", "whole"):
            out.append(EVERYONE)
            continue
        role = _ROLE_ALIASES.get(low, low if len(low) > 3 else None)
        by_role = ([e.name for e in execs if e.role.lower() == role]
                   or [e.name for e in execs if role and role in e.role.lower()]) if role else []
        if by_role:
            out += by_role
            continue
        words = chunk.split()
        firsts = {e.first.lower() for e in execs}
        if not any(_NICKNAMES.get(w.lower().strip("."), w.lower().strip(".")) in firsts for w in words):
            out.append("Outgoing exec" if low.startswith("outgoing") else chunk)  # not a current exec
            continue
        i = 0
        while i < len(words):
            w = words[i].lower().strip(".")
            first = _NICKNAMES.get(w, w)
            hit = [e for e in execs if e.first.lower() == first]
            if len(hit) > 1 and i + 1 < len(words):  # "Sam L" style disambiguation
                hit = [e for e in hit if e.name.split()[-1].lower().startswith(words[i + 1].lower())] or hit
            if hit:
                out.append(hit[0].name)
                if i + 1 < len(words) and len(words[i + 1].strip(".")) == 1:
                    i += 1  # skip a last initial
            elif len(w) > 1:
                out.append(words[i])
            i += 1
    seen, uniq = set(), []
    for n in out:
        if n.lower() not in seen:
            seen.add(n.lower())
            uniq.append(n)
    return uniq


@dataclass
class Task:
    text: str
    comment: str
    owners: list[str]


def tasks(meeting: Meeting, execs: list[Exec]) -> list[Task]:
    return [Task(t, c, resolve(w, execs) or [w or "Unassigned"])
            for w, t, s, c in meeting.rows if not is_done(s)]
