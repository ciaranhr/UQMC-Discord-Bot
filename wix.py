"""Read-only access to Wix Events (events, guest lists), Badges and Pricing Plans via a Wix API key."""
import asyncio
import difflib
import os
import time

import aiohttp

WIX_API_KEY = os.getenv("WIX_API_KEY", "")
WIX_SITE_ID = os.getenv("WIX_SITE_ID", "")
BASE = "https://www.wixapis.com"
EVENTS_TTL = 600  # event list changes rarely; cache 10 min

_session: aiohttp.ClientSession | None = None
_events_cache: tuple[float, list[dict]] | None = None


def enabled() -> bool:
    return bool(WIX_API_KEY and WIX_SITE_ID)


async def _post(path: str, body: dict) -> dict:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    headers = {"Authorization": WIX_API_KEY, "wix-site-id": WIX_SITE_ID,
               "Content-Type": "application/json"}
    async with _session.post(BASE + path, json=body, headers=headers) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Wix {resp.status}: {(await resp.text())[:200]}")
        return await resp.json()


_refresh_task: asyncio.Task | None = None


async def list_events() -> list[dict]:
    """All events (id, title, start), newest first. Cached; when stale, returns the old list
    immediately and refreshes in the background (autocomplete must answer within 3s)."""
    global _refresh_task
    if _events_cache:
        if time.monotonic() - _events_cache[0] >= EVENTS_TTL and (
                _refresh_task is None or _refresh_task.done()):
            _refresh_task = asyncio.create_task(_load_events())
        return _events_cache[1]
    return await _load_events()


async def _load_events() -> list[dict]:
    global _events_cache
    events, offset, total = [], 0, 1
    while offset < total:
        data = await _post("/events/v3/events/query",
                           {"query": {"paging": {"limit": 100, "offset": offset}}})
        events += data.get("events", [])
        total = data.get("pagingMetadata", {}).get("total", 0)
        offset += 100
    out = [{"id": e["id"], "title": e.get("title", ""),
            "start": (e.get("dateAndTimeSettings") or {}).get("startDate", "")} for e in events]
    out.sort(key=lambda e: e["start"], reverse=True)
    _events_cache = (time.monotonic(), out)
    return out


async def find_events(query: str, limit: int = 25) -> list[dict]:
    q = query.lower()
    return [e for e in await list_events() if q in e["title"].lower()][:limit]


GREEN_TAPE_BADGE = os.getenv("WIX_GREEN_TAPE_BADGE", "Green Tape")
BADGE_TTL = 60
_badge_cache: dict[str, tuple[float, set[str]]] = {}


async def badge_holders(title: str = GREEN_TAPE_BADGE) -> set[str]:
    """Member IDs holding the badge with this title. Cached briefly."""
    hit = _badge_cache.get(title)
    if hit and time.monotonic() - hit[0] < BADGE_TTL:
        return hit[1]
    badges = (await _post("/badges/v4/badges/query",
                          {"query": {"cursorPaging": {"limit": 100}}})).get("badges", [])
    badge = next((b for b in badges if b.get("title", "").lower() == title.lower()), None)
    if badge is None:
        raise RuntimeError(f"No Wix badge called “{title}”")
    holders, cursor = set(), None
    while True:
        query = ({"cursorPaging": {"limit": 100, "cursor": cursor}} if cursor else
                 {"filter": {"badgeId": badge["id"]}, "cursorPaging": {"limit": 100}})
        data = await _post("/badges/v4/assignments/query", {"query": query})
        holders |= {a["memberId"] for a in data.get("badgeAssignments", [])}
        meta = data.get("pagingMetadata") or {}
        cursor = meta.get("cursors", {}).get("next") if meta.get("hasNext") else None
        if not cursor:
            break
    _badge_cache[title] = (time.monotonic(), holders)
    return holders


async def member_names(ids: set[str]) -> dict[str, str]:
    """Member ID -> "First Last" (from the member's contact; falls back to profile nickname)."""
    out, ids = {}, sorted(ids)
    for i in range(0, len(ids), 100):
        data = await _post("/members/v1/members/query", {
            "fieldsets": ["FULL"],
            "query": {"filter": {"id": {"$in": ids[i:i + 100]}}, "paging": {"limit": 100}}})
        for m in data.get("members", []):
            c = m.get("contact") or {}
            name = " ".join(f"{c.get('firstName', '')} {c.get('lastName', '')}".split())
            out[m["id"]] = name or (m.get("profile") or {}).get("nickname", "")
    return out


async def badge_holder_names(title: str = GREEN_TAPE_BADGE) -> list[str]:
    return [n for n in (await member_names(await badge_holders(title))).values() if n]


async def guests(event_id: str, statuses=("ATTENDING",)) -> list[dict]:
    """One dict per person (name, member_id, email, phone, status) — ticket holders for
    ticketed events, RSVPs otherwise. member_id is None for guests without a member account."""
    people, cursor = {}, None
    while True:
        query = ({"cursorPaging": {"limit": 100, "cursor": cursor}} if cursor else
                 {"filter": {"eventId": event_id, "attendanceStatus": {"$in": list(statuses)}},
                  "cursorPaging": {"limit": 100}})
        data = await _post("/events/v2/guests/query", {"query": query, "fields": ["GUEST_DETAILS"]})
        for g in data.get("guests", []):
            if g.get("guestType") not in ("TICKET_HOLDER", "RSVP"):
                continue  # buyers duplicate their ticket holders
            d = g.get("guestDetails") or {}
            name = " ".join(f"{d.get('firstName', '')} {d.get('lastName', '')}".split())
            if name:
                people.setdefault(name.lower(), {
                    "name": name, "member_id": g.get("memberId"),
                    "email": d.get("email", ""), "phone": d.get("phone", ""),
                    "status": g.get("attendanceStatus", "")})
        cursor = (data.get("pagingMetadata") or {}).get("cursors", {}).get("next")
        if not cursor:
            break
    return sorted(people.values(), key=lambda p: p["name"].lower())


async def attendees(event_id: str) -> list[tuple[str, str | None]]:
    return [(p["name"], p["member_id"]) for p in await guests(event_id)]


async def event_details(event_id: str) -> dict:
    """Registration type/status, capacity (RSVP limit, if set) and booking counts."""
    data = await _post("/events/v3/events/query",
                       {"query": {"filter": {"id": event_id}, "paging": {"limit": 1}},
                        "fields": ["REGISTRATION", "DASHBOARD", "URLS"]})
    evs = data.get("events") or []
    if not evs:
        raise RuntimeError("event not found on Wix")
    e = evs[0]
    reg = e.get("registration") or {}
    summ = e.get("summaries") or {}
    url = (e.get("eventPageUrl") or {})
    return {
        "type": reg.get("type", ""),
        "reg_status": reg.get("status", ""),
        "limit": (reg.get("rsvp") or {}).get("limit"),
        "sold_out": (reg.get("tickets") or {}).get("soldOut", False),
        "waitlist": (summ.get("rsvps") or {}).get("waitlistCount", 0),
        "tickets_sold": (summ.get("tickets") or {}).get("ticketsSold"),
        "url": (url.get("base", "") + url.get("path", "")) if url else "",
    }


# ---------- membership (Pricing Plans) ----------

# Comma-separated plan names that count as club membership; blank = any active plan.
# Any active plan counts as membership except these (substring match, case-insensitive).
# Exclusion rather than an allowlist: old/renamed plans (e.g. "12-Month Membership",
# "12-Month Membership - Non-Students") still have ACTIVE orders and must count.
NON_MEMBERSHIP_PLANS = [p.strip().lower() for p in
                        os.getenv("WIX_NON_MEMBERSHIP_PLANS", "trial").split(",") if p.strip()]
MEMBERS_TTL = 300


def name_key(name: str) -> frozenset[str]:
    """Order-insensitive name key, so "Smith Jane" == "Jane Smith"."""
    return frozenset(_norm(name))


class Membership:
    """Active members, plus their account emails and names so tickets bought without
    (or under a different) member account can still be matched."""

    def __init__(self, ids: set[str], emails: dict[str, str], names: dict[frozenset, str]):
        self.ids, self.emails, self.names = ids, emails, names

    def status(self, member_id: str | None, email: str = "", name: str = "") -> str:
        """ok = ticket's account is active; matched = an active account with the same email
        or exact same name (any order); lapsed = linked account not active; unknown = no account."""
        if member_id and member_id in self.ids:
            return "ok"
        if (email and email.strip().lower() in self.emails) or (
                len(name_key(name)) > 1 and name_key(name) in self.names):
            return "matched"
        return "lapsed" if member_id else "unknown"


_members_cache: tuple[float, Membership] | None = None


async def _get(path: str, params) -> dict:
    global _session
    if _session is None or _session.closed:
        _session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
    headers = {"Authorization": WIX_API_KEY, "wix-site-id": WIX_SITE_ID}
    async with _session.get(BASE + path, params=params, headers=headers) as resp:
        if resp.status >= 400:
            raise RuntimeError(f"Wix {resp.status}: {(await resp.text())[:200]}")
        return await resp.json()


async def _members_by_id(ids: set[str]) -> list[dict]:
    out, ids = [], sorted(ids)
    for i in range(0, len(ids), 100):
        data = await _post("/members/v1/members/query", {
            "fieldsets": ["FULL"],
            "query": {"filter": {"id": {"$in": ids[i:i + 100]}}, "paging": {"limit": 100}}})
        out += data.get("members", [])
    return out


def _member_name(m: dict) -> str:
    c = m.get("contact") or {}
    name = " ".join(f"{c.get('firstName', '')} {c.get('lastName', '')}".split())
    return name or (m.get("profile") or {}).get("nickname", "")


async def membership() -> Membership:
    """Members with an active (non-trial) plan. Cached for a few minutes."""
    global _members_cache
    if _members_cache and time.monotonic() - _members_cache[0] < MEMBERS_TTL:
        return _members_cache[1]
    ids, offset = set(), 0
    while True:
        data = await _get("/pricing-plans/v2/orders",
                          [("orderStatuses", "ACTIVE"), ("limit", "50"), ("offset", str(offset))])
        orders = data.get("orders", [])
        for o in orders:
            plan = o.get("planName", "").lower()
            if any(x in plan for x in NON_MEMBERSHIP_PLANS):
                continue
            mid = (o.get("buyer") or {}).get("memberId")
            if mid:
                ids.add(mid)
        if len(orders) < 50:
            break
        offset += 50
    emails, names = {}, {}
    for m in await _members_by_id(ids):
        if m.get("loginEmail"):
            emails[m["loginEmail"].strip().lower()] = m["id"]
        if (n := _member_name(m)):
            names[name_key(n)] = m["id"]
    result = Membership(ids, emails, names)
    _members_cache = (time.monotonic(), result)
    return result


# ---------- fuzzy name matching — only used to annotate non-badge-holders with their
# progress from the hand-typed green tape sheet; the badge itself is the source of truth ----------

_ALIASES = {"tim": "timothy", "alex": "alexander", "ben": "benjamin", "sam": "samuel",
            "matt": "matthew", "nick": "nicholas", "will": "william", "dan": "daniel"}


def _norm(s: str) -> list[str]:
    return " ".join(s.lower().replace("’", "'").split()).split()


def name_score(a: str, b: str) -> float:
    a, b = _norm(a), _norm(b)
    if not a or not b:
        return 0.0
    fa, fb = _ALIASES.get(a[0], a[0]), _ALIASES.get(b[0], b[0])
    if fa == fb or fa.startswith(fb) or fb.startswith(fa):
        first = 1.0
    else:
        first = difflib.SequenceMatcher(None, a[0], b[0]).ratio()
    if len(a) > 1 and len(b) > 1:
        last = difflib.SequenceMatcher(None, " ".join(a[1:]), " ".join(b[1:])).ratio()
    else:
        last = 0.5
    return (first + last) / 2


MATCH_THRESHOLD = 0.75
