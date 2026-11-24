import asyncio
import json
import os
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

load_dotenv()
import checks  # noqa: E402
import meetings  # noqa: E402
import sheets  # noqa: E402  (after load_dotenv so it sees SHEET_ID / SHEET_TAB)
import wix  # noqa: E402

GUILD_ID = os.getenv("GUILD_ID")
DIGEST_CHANNEL_ID = os.getenv("DIGEST_CHANNEL_ID")
ALERT_CHANNEL_ID = os.getenv("ALERT_CHANNEL_ID") or DIGEST_CHANNEL_ID
KP_CHANNEL_ID = os.getenv("KP_CHANNEL_ID") or ALERT_CHANNEL_ID
CALENDAR_CHANNEL_ID = os.getenv("CALENDAR_CHANNEL_ID") or DIGEST_CHANNEL_ID
CALENDAR_WEEKS = int(os.getenv("CALENDAR_WEEKS", "4"))
CALENDAR_STATE = Path(__file__).with_name("calendar.json")
DIGEST_HOUR = int(os.getenv("DIGEST_HOUR", "9"))
TZ = ZoneInfo(os.getenv("TIMEZONE", "Australia/Brisbane"))
STATE_FILE = Path(__file__).with_name("state.json")
CHECK_WINDOW_DAYS = 14


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=discord.Intents.default())
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if GUILD_ID:  # guild sync is instant; global sync can take up to an hour
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        if DIGEST_CHANNEL_ID:
            weekly_digest.start()
        if ALERT_CHANNEL_ID or CALENDAR_CHANNEL_ID:  # change_watch also refreshes the trip board
            change_watch.start()
        if KP_CHANNEL_ID:
            weekly_kp.start()
        if meetings.enabled():  # warm the exec list so /tasks name autocomplete is instant
            self._execs_warm = asyncio.create_task(cached_execs())
        if wix.enabled():  # warm the event cache so /greentape trip autocomplete is instant
            self._wix_warm = asyncio.create_task(wix.list_events())


bot = Bot()


# ---------- helpers ----------

def today_local() -> date:
    return datetime.now(TZ).date()


def chunk_text(text: str, limit: int = 1900) -> list[str]:
    chunks, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > limit:
            chunks.append(cur)
            cur = ""
        cur += para + "\n"
    if cur.strip():
        chunks.append(cur)
    return chunks


async def reply(interaction: discord.Interaction, text: str):
    for chunk in chunk_text(text):
        await interaction.followup.send(chunk)


async def load_or_report(interaction: discord.Interaction):
    try:
        return await sheets.fetch_activities()
    except Exception as e:
        await interaction.followup.send(f"Couldn't read the sheet: `{e}`")
        return None


def format_activity(a: sheets.Activity) -> str:
    line = f"**{a.date_str()}** — {a.trip} ({a.category})"
    if a.outcome:
        line += f" _[{a.outcome}]_"
    if a.leaders:
        line += f"\n  Leaders: {', '.join(a.leaders)}"
    return line


def days_away(a: sheets.Activity, today: date) -> str:
    n = (a.start - today).days
    return "now on" if n <= 0 else "tomorrow" if n == 1 else f"in {n} days"


def paperwork_report(acts, today, days) -> list[str]:
    cutoff = today + timedelta(days=days)
    lines = []
    for a in acts:
        if not checks.is_live(a, today) or a.start > cutoff:
            continue
        missing = checks.paperwork_missing(a)
        if not missing:
            continue
        line = f"**{a.date_str()}** ({days_away(a, today)}) — {a.trip} ({a.category})"
        if a.paperwork_resp:
            line += f" — resp: {a.paperwork_resp}"
        line += f"\n  Missing: {', '.join(missing)}"
        if a.paperwork_due:
            due = a.paperwork_due.strftime("%a %d %b")
            late = a.paperwork_due < today and any(
                m.startswith("AP & RA") or m == "external review" for m in missing)
            line += f"\n  Paperwork due {due}" + (" — **OVERDUE**" if late else "")
        lines.append(line)
    return lines


def readiness_report(acts, today, days) -> list[str]:
    cutoff = today + timedelta(days=days)
    lines = []
    for a in acts:
        if not checks.is_live(a, today) or a.start > cutoff:
            continue
        gaps = checks.readiness_gaps(a)
        if gaps:
            lines.append(f"**{a.date_str()}** ({days_away(a, today)}) — {a.trip}: "
                         + ", ".join(gaps))
    return lines


def kp_report(entries: list[sheets.KPEntry], monday: date, label: str) -> str:
    sunday = monday + timedelta(days=6)
    head = f"**KP {label}** ({monday.strftime('%a %d %b')} – {sunday.strftime('%a %d %b')})"
    week = [e for e in entries if monday <= e.day <= sunday]
    if not week:
        return head + "\nNothing in the KP Roster for this week."
    lines = []
    for e in week:
        line = f"**{e.day.strftime('%a %d %b')}**" + (f" ({e.week})" if e.week else "") + ": "
        line += ", ".join(e.people) if e.people else (
            "" if e.outcome else "⚠️ nobody rostered yet")
        if e.outcome and e.outcome.lower() != "kp ran":
            line = line.rstrip() + f" _[{e.outcome}]_"
        lines.append(line.rstrip(": "))
    return head + "\n" + "\n".join(lines)


# ---------- commands ----------

@bot.tree.command(description="Who is on KP this week (or next)")
@app_commands.choices(which=[app_commands.Choice(name="This week", value="this"),
                             app_commands.Choice(name="Next week", value="next")])
async def kp(interaction: discord.Interaction, which: str = "this"):
    await interaction.response.defer()
    today = today_local()
    try:
        entries = await sheets.fetch_kp(today)
    except Exception as e:
        await interaction.followup.send(f"Couldn't read the KP Roster: `{e}`")
        return
    monday = today - timedelta(days=today.weekday()) + timedelta(weeks=(which == "next"))
    await interaction.followup.send(kp_report(entries, monday, f"{which} week"))


@bot.tree.command(description="Show upcoming club activities")
@app_commands.describe(days="How many days ahead to look (default 30)")
async def events(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    today = today_local()
    cutoff = today + timedelta(days=days)
    upcoming = [a for a in acts if a.end >= today and a.start <= cutoff]
    if not upcoming:
        await interaction.followup.send(f"Nothing scheduled in the next {days} days.")
        return
    await reply(interaction, f"**Upcoming activities (next {days} days)**\n\n" + "\n\n".join(
        format_activity(a) for a in upcoming))


@bot.tree.command(description="Look up a trip by name")
@app_commands.describe(name="Part of the trip name")
async def trip(interaction: discord.Interaction, name: str):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    matches = [a for a in acts if name.lower() in a.trip.lower()][:5]
    if not matches:
        await interaction.followup.send(f"No trips matching “{name}”.")
        return
    parts = []
    for a in matches:
        s = format_activity(a)
        if a.groupchat:
            s += f"\n  Carpool/group chat: {a.groupchat}"
        parts.append(s)
    await reply(interaction, "\n\n".join(parts))


@bot.tree.command(description="Trips with outstanding paperwork")
@app_commands.describe(days="How many days ahead to check (default 30)")
async def paperwork(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    lines = paperwork_report(acts, today_local(), days)
    if not lines:
        await interaction.followup.send(f"✅ All paperwork is up to date for the next {days} days.")
        return
    await reply(interaction, f"**Paperwork outstanding (next {days} days)**\n\n" + "\n\n".join(lines))


@bot.tree.command(description="Trips missing a leader, on-call person or group chat")
@app_commands.describe(days="How many days ahead to check (default 14)")
async def readiness(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 14):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    lines = readiness_report(acts, today_local(), days)
    if not lines:
        await interaction.followup.send(f"✅ Every trip in the next {days} days is fully staffed.")
        return
    await reply(interaction, f"**Readiness gaps (next {days} days)**\n\n" + "\n".join(lines))


@bot.tree.command(description="Who is on call for upcoming trips")
@app_commands.describe(days="How many days ahead to look (default 7)")
async def oncall(interaction: discord.Interaction, days: app_commands.Range[int, 1, 90] = 7):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    today = today_local()
    cutoff = today + timedelta(days=days)
    lines = []
    for a in acts:
        if not checks.is_live(a, today) or a.start > cutoff or a.category.lower() == "social":
            continue
        who = f"{a.on_call} {a.on_call_phone}".strip() if a.on_call else "⚠️ none assigned"
        lines.append(f"**{a.date_str()}** — {a.trip}: {who}")
    if not lines:
        await interaction.followup.send(f"No trips in the next {days} days.")
        return
    await reply(interaction, f"**On call (next {days} days)**\n\n" + "\n".join(lines))


DIGEST_WEEKS = 4
_STEPS = [("AP & RA drafted", "ap_drafted"), ("AP & RA submitted", "ap_submitted"),
          ("External review", "ext_review"), ("Website drafted", "web_drafted"),
          ("Published", "published")]


def paperwork_status(a: sheets.Activity, today: date) -> str:
    """One icon per step: ✅ done, ⏳ pending (before due date), 🔴 overdue."""
    steps = _STEPS[3:] if a.category.lower() == "social" else _STEPS
    overdue = bool(a.paperwork_due and a.paperwork_due < today)
    parts = []
    for label, field in steps:
        icon = "✅" if checks._done(getattr(a, field)) else "🔴" if overdue else "⏳"
        parts.append(f"{icon} {label}")
    return " · ".join(parts)


def digest_entry(a: sheets.Activity, today: date) -> str:
    line = f"`{a.date_str()}` **{a.trip}** ({a.category})"
    if a.outcome:
        return line + f" _[{a.outcome}]_"
    line += f"\n  👥 {', '.join(a.leaders) or '**no leader**'}"
    if a.category.lower() != "social":
        line += f" · 📞 {a.on_call or '**no on-call**'}"
    if checks.paperwork_missing(a):
        line += "\n  " + paperwork_status(a, today)
        extra = []
        if a.paperwork_due:
            late = a.paperwork_due < today
            extra.append(("**overdue** since " if late else "due ") + a.paperwork_due.strftime("%a %d %b"))
        if a.paperwork_resp:
            extra.append(f"resp: {a.paperwork_resp}")
        if extra:
            line += "\n  📝 " + " · ".join(extra)
    else:
        line += "\n  ✅ paperwork complete"
    return line


def build_digest(acts: list[sheets.Activity], today: date, weeks: int = DIGEST_WEEKS,
                 prefix: str = "UQMC trips") -> list[discord.Embed]:
    """Every trip in the next `weeks` weeks (from this Monday), grouped by week, with status."""
    monday = today - timedelta(days=today.weekday())
    end = monday + timedelta(weeks=weeks) - timedelta(days=1)
    title = f"{prefix} — {monday.strftime('%d %b')} to {end.strftime('%d %b')}"
    lines = []
    for w in range(weeks):
        ws = monday + timedelta(weeks=w)
        we = ws + timedelta(days=6)
        starting = [a for a in acts if ws <= a.start <= we]
        ongoing = [a for a in acts if a.start < ws <= a.end and not a.outcome]
        lines.append(f"__**Week of {ws.strftime('%a %d %b')}**__")
        lines += [f"↪️ Continuation of **{a.trip}** (until {a.end.strftime('%a %d %b')})" for a in ongoing]
        lines += [digest_entry(a, today) for a in starting]
        if not starting and not ongoing:
            lines.append("_Nothing scheduled._")
        lines.append("")
    lines.append("_✅ done · ⏳ pending · 🔴 overdue (past the Paperwork By date)_")

    chunks, cur = [], ""
    for line in lines:  # embed descriptions cap at 4096 chars
        if len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    return [discord.Embed(title=title if i == 0 else f"{title} (cont.)", description=c)
            for i, c in enumerate(chunks)]


greentape = app_commands.Group(name="greentape", description="Green tape assessment tracking")
bot.tree.add_command(greentape)


async def greentape_sheet_without_badge() -> tuple[list[sheets.GreenTape], int]:
    """Sheet rows minus anyone whose name matches a Wix Green Tape badge holder (badge wins).
    Returns (remaining people, how many were dropped because they hold the badge)."""
    people = await sheets.fetch_greentape()
    if not wix.enabled():
        return people, 0
    names = await wix.badge_holder_names()
    keep = [p for p in people
            if not any(wix.name_score(p.name, n) >= wix.MATCH_THRESHOLD for n in names)]
    return keep, len(people) - len(keep)


READY_HEAD = "⚠️ Ready for badge — assessments + forms done, issue the badge on Wix"


def ready_for_badge(p: sheets.GreenTape) -> bool:
    return p.complete and not p.forms_needed


def ready_line(name: str, p: sheets.GreenTape) -> str:
    return f"• **{name}** (forms: {' / '.join(p.assessors)})"


def greentape_pending_report(people: list[sheets.GreenTape], badged: int = 0) -> str:
    pending = [p for p in people if p.started and not ready_for_badge(p)]
    ready = sorted((p for p in people if ready_for_badge(p)), key=lambda p: p.name.lower())
    not_started = sorted((p.name for p in people if not p.started), key=str.lower)
    out = [f"**Green tape in progress** — {len(pending)} in progress, {len(ready)} ready for badge, "
           f"{len(not_started)} not started, {badged} have the badge"]
    if ready:
        out.append(f"\n**{READY_HEAD} ({len(ready)})**\n" + "\n".join(ready_line(p.name, p) for p in ready))
    out.append("\n**In progress**\n" + ("\n".join(
        f"**{p.name}** — needs {greentape_needs(p)}"
        for p in sorted(pending, key=lambda p: p.name.lower())) or "Nobody is part-way through."))
    if not_started:
        out.append(f"\n**Not started ({len(not_started)})**\n" + ", ".join(not_started))
    return "\n".join(out)


def greentape_needs(p: sheets.GreenTape) -> str:
    """Remaining assessments grouped by round, groups split by ' | '."""
    groups = [
        ("Both", [s for s, (a, b) in p.skills.items() if not a and not b]),
        ("1st", [s for s, (a, b) in p.skills.items() if not a and b]),
        ("2nd", [s for s, (a, b) in p.skills.items() if a and not b]),
    ]
    parts = [f"**{label}:** " + ", ".join(skills) for label, skills in groups if skills]
    if p.forms_needed:
        parts.append("**Forms:** " + ", ".join(p.forms_needed))
    return " | ".join(parts)


@greentape.command(name="pending", description="Green tape progress: ready for badge, in progress, and not started")
async def greentape_pending(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    try:
        people, badged = await greentape_sheet_without_badge()
    except Exception as e:
        await interaction.followup.send(f"Couldn't read the green tape sheet / Wix badges: `{e}`", ephemeral=True)
        return
    for chunk in chunk_text(greentape_pending_report(people, badged)):
        await interaction.followup.send(chunk, ephemeral=True)


def greentape_checklist(people: list[sheets.GreenTape], who: str = "") -> str:
    """Member-facing: ✅/⬜ per skill for 1st + 2nd assessment. No forms or admin info.
    Plain text (no ** / _ markdown) so it pastes cleanly into group chats."""
    started = [p for p in people if p.started]
    if who:
        best = max(people, key=lambda p: wix.name_score(who, p.name), default=None)
        if not best or wix.name_score(who, best.name) < wix.MATCH_THRESHOLD:
            return f"Couldn't find “{who}” on the green tape sheet (or they already have the badge)."
        started = [best]
    if not started:
        return "Nobody is part-way through green tape right now."

    def box(done: bool) -> str:
        return "✅" if done else "⬜"

    lines = ["🟩 Green tape checklist",
             "Each skill needs a 1st and a 2nd assessment: ✅ passed · ⬜ still to do", ""]
    for p in sorted(started, key=lambda p: p.name.lower()):
        ticks = " | ".join(f"{s} {box(a)}{box(b)}" for s, (a, b) in p.skills.items())
        left = sum((not a) + (not b) for a, b in p.skills.values())
        status = "all assessments passed 🎉" if not left else f"{left} to go"
        lines.append(f"{p.name} — {status}\n{ticks}\n")
    return "\n".join(lines)


@greentape.command(name="checklist", description="Member-friendly green tape checklist (what each person still has to tick off)")
@app_commands.describe(name="Optional: just show one person")
async def greentape_checklist_cmd(interaction: discord.Interaction, name: str = ""):
    await interaction.response.defer(ephemeral=True)
    try:
        people, _ = await greentape_sheet_without_badge()
    except Exception as e:
        await interaction.followup.send(f"Couldn't read the green tape sheet / Wix badges: `{e}`", ephemeral=True)
        return
    for chunk in chunk_text(greentape_checklist(people, name.strip())):
        await interaction.followup.send(chunk, ephemeral=True)


def greentape_trip_report(title: str, guests: list[tuple[str, str | None]],
                          holders: set[str], people: list[sheets.GreenTape]) -> str:
    """Badge on Wix = source of truth. Sheet is only used to say how far along people are."""
    without, ready, no_account, have = [], [], [], 0
    for name, member_id in guests:
        if member_id is None:
            no_account.append(name)
        elif member_id in holders:
            have += 1
        else:
            best = max(people, key=lambda p: wix.name_score(name, p.name), default=None)
            matched = best and wix.name_score(name, best.name) >= wix.MATCH_THRESHOLD
            if matched and ready_for_badge(best):
                ready.append(ready_line(name, best))
                continue
            note = (("needs " + greentape_needs(best) if best.started else "not started")
                    if matched else "not on the green tape sheet")
            without.append(f"• {name} — {note}")
    out = [f"**Green tape check — {title}**",
           f"🟢 {have} of {len(guests)} attending have the Green Tape badge"]
    if ready:
        out.append(f"\n**{READY_HEAD} ({len(ready)})**\n" + "\n".join(ready))
    if without:
        out.append(f"\n**🔴 No Green Tape badge ({len(without)})**\n" + "\n".join(without))
    elif not ready:
        out.append("\n✅ Everyone with a member account has green tape.")
    if no_account:
        out.append(f"\n**❔ Couldn't check — ticket not linked to a member account ({len(no_account)})**\n"
                   + ", ".join(no_account))
    return "\n".join(out)


async def trip_autocomplete(interaction: discord.Interaction, current: str):
    if not wix.enabled():
        return []
    try:
        events = await wix.find_events(current or "")
    except Exception:
        return []
    return [app_commands.Choice(name=f"{e['title']} ({e['start'][:4]})"[:100], value=e["id"])
            for e in events]


@greentape.command(name="trip", description="Who booked on a Wix event doesn't have green tape yet")
@app_commands.describe(event="Start typing the event name")
@app_commands.autocomplete(event=trip_autocomplete)
async def greentape_trip(interaction: discord.Interaction, event: str):
    await interaction.response.defer(ephemeral=True)
    if not wix.enabled():
        await interaction.followup.send("Wix isn't configured (WIX_API_KEY / WIX_SITE_ID).", ephemeral=True)
        return
    try:
        events = await wix.list_events()
        ev = next((e for e in events if e["id"] == event), None)
        if ev is None:  # user typed text instead of picking a suggestion
            matches = await wix.find_events(event, limit=1)
            ev = matches[0] if matches else None
        if ev is None:
            await interaction.followup.send(f"No Wix event matching “{event}”.", ephemeral=True)
            return
        guests, holders = await asyncio.gather(wix.attendees(ev["id"]), wix.badge_holders())
    except Exception as e:
        await interaction.followup.send(f"Couldn't load the data: `{e}`", ephemeral=True)
        return
    if not guests:
        await interaction.followup.send(f"Nobody is booked on **{ev['title']}** yet.", ephemeral=True)
        return
    try:  # optional: progress detail from the sheet
        people = await sheets.fetch_greentape()
    except Exception:
        people = []
    for chunk in chunk_text(greentape_trip_report(ev["title"], guests, holders, people)):
        await interaction.followup.send(chunk, ephemeral=True)


# ---------- Wix trip rosters + attendee details ----------

LEADER_ROLE_IDS = {int(r) for r in os.getenv("LEADER_ROLE_IDS", "").split(",") if r.strip()}


def can_see_contacts(interaction: discord.Interaction) -> bool:
    """Contact details are personal info: only leader roles (or Manage Events if none set)."""
    member = interaction.user
    if not isinstance(member, discord.Member):
        return False
    if LEADER_ROLE_IDS:
        return any(r.id in LEADER_ROLE_IDS for r in member.roles)
    return member.guild_permissions.manage_events


async def resolve_event(interaction: discord.Interaction, event: str) -> dict | None:
    """Autocomplete gives an ID; typed text falls back to a name search."""
    if not wix.enabled():
        await interaction.followup.send("Wix isn't configured (WIX_API_KEY / WIX_SITE_ID).", ephemeral=True)
        return None
    events = await wix.list_events()
    ev = next((e for e in events if e["id"] == event), None)
    if ev is None:
        matches = await wix.find_events(event, limit=1)
        ev = matches[0] if matches else None
    if ev is None:
        await interaction.followup.send(f"No Wix event matching “{event}”.", ephemeral=True)
    return ev


async def membership_or_none() -> wix.Membership | None:
    try:
        return await wix.membership()
    except Exception as e:
        print(f"Membership lookup failed: {e}")
        return None


def _mstatus(p: dict, members: wix.Membership) -> str:
    return members.status(p["member_id"], p.get("email", ""), p["name"])


_FLAGS = {"ok": "", "matched": " 🔗", "lapsed": " ⚠️", "unknown": " ❔"}


def member_flag(p: dict, members: wix.Membership | None) -> str:
    return "" if members is None else _FLAGS[_mstatus(p, members)]


MEMBERSHIP_KEY = ("⚠️ no active membership · ❔ no member account linked and no match found · "
                  "🔗 ticket not on their member account, but an active member has the same email "
                  "or name — probably fine, double-check")


def membership_summary(people: list[dict], members: wix.Membership | None) -> str:
    if members is None:
        return "_Membership check unavailable (Pricing Plans lookup failed)._"
    by = {k: [p["name"] for p in people if _mstatus(p, members) == k]
          for k in ("lapsed", "unknown", "matched")}
    if not any(by.values()):
        return "✅ Everyone booked has an active membership."
    out = []
    if by["lapsed"]:
        out.append(f"**⚠️ No active membership ({len(by['lapsed'])}):** " + ", ".join(by["lapsed"]))
    if by["unknown"]:
        out.append(f"**❔ Not linked to a member account, no match found ({len(by['unknown'])}):** "
                   + ", ".join(by["unknown"]))
    if by["matched"]:
        out.append(f"**🔗 Active via matching email/name, not ticket account ({len(by['matched'])}):** "
                   + ", ".join(by["matched"]))
    return "\n".join(out)


def roster_report(ev: dict, info: dict, going: list[dict], waiting: list[dict],
                  members: wix.Membership | None) -> str:
    n = len(going)
    if info["limit"]:
        spots = f"{n}/{info['limit']} booked — {max(info['limit'] - n, 0)} spots left"
    else:
        spots = f"{n} booked" + (" — **sold out**" if info["sold_out"] else "")
    status = info["reg_status"].replace("_", " ").lower()
    out = [f"**{ev['title']}** ({ev['start'][:10]})", f"🎟️ {spots} · registration {status}"]
    if info["url"]:
        out.append(f"<{info['url']}>")
    out.append("")
    out += [f"• {p['name']}{member_flag(p, members)}" for p in going] or ["_Nobody booked yet._"]
    if waiting:
        out.append(f"\n**Waitlist ({len(waiting)})**")
        out += [f"{i}. {p['name']}{member_flag(p, members)}" for i, p in enumerate(waiting, 1)]
    if members is not None and any(member_flag(p, members) for p in going + waiting):
        out.append(f"\n_{MEMBERSHIP_KEY}_")
    return "\n".join(out)


@bot.tree.command(description="Who's booked on a Wix event, spots left and waitlist")
@app_commands.describe(event="Start typing the event name")
@app_commands.autocomplete(event=trip_autocomplete)
async def roster(interaction: discord.Interaction, event: str):
    await interaction.response.defer(ephemeral=True)
    try:
        ev = await resolve_event(interaction, event)
        if ev is None:
            return
        info, going, waiting, members = await asyncio.gather(
            wix.event_details(ev["id"]), wix.guests(ev["id"]),
            wix.guests(ev["id"], ("IN_WAITLIST",)), membership_or_none())
    except Exception as e:
        await interaction.followup.send(f"Couldn't load the data: `{e}`", ephemeral=True)
        return
    for chunk in chunk_text(roster_report(ev, info, going, waiting, members)):
        await interaction.followup.send(chunk, ephemeral=True)


@bot.tree.command(description="Attendee details for a Wix event (leaders only, only you see it)")
@app_commands.describe(event="Start typing the event name", show="What to show")
@app_commands.autocomplete(event=trip_autocomplete)
@app_commands.choices(show=[app_commands.Choice(name="Summary (names, counts, membership)", value="summary"),
                            app_commands.Choice(name="Names", value="names"),
                            app_commands.Choice(name="Emails", value="emails"),
                            app_commands.Choice(name="Phone numbers", value="phones"),
                            app_commands.Choice(name="Everything (CSV file)", value="csv")])
async def attendees(interaction: discord.Interaction, event: str, show: str = "summary"):
    await interaction.response.defer(ephemeral=True)
    if show != "names" and show != "summary" and not can_see_contacts(interaction):
        await interaction.followup.send("Contact details are restricted to trip leaders.", ephemeral=True)
        return
    try:
        ev = await resolve_event(interaction, event)
        if ev is None:
            return
        people, members = await asyncio.gather(wix.guests(ev["id"]), membership_or_none())
    except Exception as e:
        await interaction.followup.send(f"Couldn't load the data: `{e}`", ephemeral=True)
        return
    if not people:
        await interaction.followup.send(f"Nobody is booked on **{ev['title']}** yet.", ephemeral=True)
        return
    head = f"**{ev['title']}** ({ev['start'][:10]}) — {len(people)} attending\n"
    if show == "csv":
        import csv, io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["Name", "Email", "Phone", "Member account", "Active membership"])
        for p in people:
            active = "" if members is None or not p["member_id"] else (
                "yes" if p["member_id"] in members else "no")
            w.writerow([p["name"], p["email"], p["phone"], "yes" if p["member_id"] else "no", active])
        fname = "".join(c if c.isalnum() else "_" for c in ev["title"])[:50] + "_attendees.csv"
        await interaction.followup.send(head, ephemeral=True, file=discord.File(
            io.BytesIO(buf.getvalue().encode()), filename=fname))
        return
    if show == "emails":
        emails = [p["email"] for p in people if p["email"]]
        missing = [p["name"] for p in people if not p["email"]]
        text = head + "```\n" + ", ".join(emails) + "\n```"
        if missing:
            text += "\nNo email: " + ", ".join(missing)
    elif show == "phones":
        text = head + "\n".join(f"• {p['name']} — {p['phone'] or '_no phone given_'}" for p in people)
    elif show == "names":
        text = head + "\n".join(f"• {p['name']}" for p in people)
    else:
        with_email = sum(bool(p["email"]) for p in people)
        with_phone = sum(bool(p["phone"]) for p in people)
        text = (head + f"📧 {with_email} gave an email · 📱 {with_phone} gave a phone number\n\n"
                + "\n".join(f"• {p['name']}{member_flag(p, members)}" for p in people)
                + "\n\n" + membership_summary(people, members))
    for chunk in chunk_text(text):
        await interaction.followup.send(chunk, ephemeral=True)


# ---------- /tasks: to-do table from the latest committee minutes (Google Drive) ----------

_execs_cache: tuple[datetime, list] | None = None


async def cached_execs() -> list[meetings.Exec]:
    global _execs_cache
    if _execs_cache and (datetime.now(TZ) - _execs_cache[0]).total_seconds() < 600:
        return _execs_cache[1]
    execs = await meetings.fetch_execs()
    _execs_cache = (datetime.now(TZ), execs)
    return execs


def _is_exec_name(name: str) -> bool:
    return bool(_execs_cache) and any(e.name == name for e in _execs_cache[1])


def _task_line(t: meetings.Task, owner: str | None, md: bool) -> str:
    others = [o.split()[0] if _is_exec_name(o) else o
              for o in t.owners if o != owner and o != meetings.EVERYONE]
    extra = []
    if meetings.EVERYONE in t.owners and owner != meetings.EVERYONE:
        extra.append("whole exec")
    if others:
        extra.append("with " + ", ".join(others))
    line = f"• {t.text}" + (f" ({'; '.join(extra)})" if extra else "")
    if t.comment:
        line += f" — _{t.comment}_" if md else f" – {t.comment}"
    return line


def tasks_overview(m: meetings.Meeting, ts: list[meetings.Task], execs: list[meetings.Exec]) -> str:
    when = m.day.strftime("%-d %b %Y") if m.day else m.title
    out = [f"**📋 Tasks from the committee meeting on {when}**", f"<{m.url}>"]
    if not ts:
        return "\n".join(out + ["", "The to-do table in these minutes is empty."])
    roles = {e.name: e.role for e in execs}
    owners = [meetings.EVERYONE] + [e.name for e in execs]
    owners += sorted({o for t in ts for o in t.owners} - set(owners))
    for o in owners:
        mine = [t for t in ts if o in t.owners]
        if not mine:
            continue
        head = (f"**{o}**" + (f" · {roles[o]}" if o in roles else "")
                + ("" if o in roles or o == meetings.EVERYONE else " _(not on the 2027 exec list)_"))
        out.append("\n" + head + "\n" + "\n".join(_task_line(t, o, True) for t in mine))
    idle = [e.first for e in execs if not any(e.name in t.owners for t in ts)]
    if idle:
        out.append("\n_No individual tasks: " + ", ".join(idle) + "_")
    return "\n".join(out)


def tasks_message(m: meetings.Meeting, ts: list[meetings.Task], who: str) -> str:
    """Plain text for pasting into Messenger: no Discord markdown."""
    when = m.day.strftime("%-d %b") if m.day else "the last meeting"
    mine = [t for t in ts if who in t.owners]
    shared = [t for t in ts if meetings.EVERYONE in t.owners and who not in t.owners]
    first = who.split()[0]
    if not mine and not shared:
        return f"Hi {first}! Nothing assigned to you from the committee meeting on {when}. 🎉"
    lines = [f"Hi {first}! Here's what's on your plate from the committee meeting on {when}:"]
    if mine:
        lines += [""] + [_task_line(t, who, False) for t in mine]
    if shared:
        lines += ["", "For the whole exec:" if mine else "Nothing just for you, but for the whole exec:"]
        lines += [_task_line(t, meetings.EVERYONE, False) for t in shared]
    lines += ["", f"Minutes: {m.url}"]
    return "\n".join(lines)


async def tasks_name_autocomplete(interaction: discord.Interaction, current: str):
    if not meetings.enabled():
        return []
    try:
        execs = await asyncio.wait_for(cached_execs(), 2.5)
    except Exception:
        return []
    q = current.lower()
    return [app_commands.Choice(name=f"{e.name} ({e.role})"[:100], value=e.name)
            for e in execs if q in e.name.lower() or q in e.role.lower()][:25]


@bot.tree.command(name="tasks", description="To-dos from the latest committee minutes (only you see it)")
@app_commands.describe(name="Optional: one person — gives a message you can paste into Messenger")
@app_commands.autocomplete(name=tasks_name_autocomplete)
async def tasks_cmd(interaction: discord.Interaction, name: str = ""):
    await interaction.response.defer(ephemeral=True)
    if not meetings.enabled():
        await interaction.followup.send("Google Drive isn't configured (GOOGLE_SERVICE_ACCOUNT_FILE).", ephemeral=True)
        return
    try:
        execs, m = await asyncio.gather(cached_execs(), meetings.latest_meeting())
    except Exception as e:
        await interaction.followup.send(f"Couldn't read the minutes / exec list: `{e}`", ephemeral=True)
        return
    if m is None:
        await interaction.followup.send("Couldn't find any committee minutes in the meetings folder.", ephemeral=True)
        return
    ts = meetings.tasks(m, execs)
    if not name.strip():
        for chunk in chunk_text(tasks_overview(m, ts, execs)):
            await interaction.followup.send(chunk, ephemeral=True, suppress_embeds=True)
        return
    people = list(dict.fromkeys([e.name for e in execs]
                                + [o for t in ts for o in t.owners if o != meetings.EVERYONE]))
    best = max(people, key=lambda p: max(wix.name_score(name, p),
                                         1.0 if name.strip().lower() == p.split()[0].lower() else 0))
    if wix.name_score(name, best) < wix.MATCH_THRESHOLD and name.strip().lower() != best.split()[0].lower():
        await interaction.followup.send(f"Couldn't match “{name}” to an exec member or anyone in the minutes.",
                                        ephemeral=True)
        return
    for chunk in chunk_text(tasks_message(m, ts, best)):
        await interaction.followup.send(chunk, ephemeral=True, suppress_embeds=True)


# ---------- /help (built from the command tree, so new commands show up automatically) ----------

HELP_SECTIONS = [
    ("🗓️ Trips (from the activities sheet)", ["events", "trip", "readiness", "oncall", "paperwork", "digest", "kp"]),
    ("🟩 Green tape", ["greentape pending", "greentape checklist", "greentape trip"]),
    ("🎟️ Wix bookings", ["roster", "attendees"]),
    ("📋 Committee", ["tasks"]),
]


def help_text() -> str:
    cmds = {}
    for c in bot.tree.get_commands():
        for sub in (c.commands if isinstance(c, app_commands.Group) else [c]):
            if sub.qualified_name == "help":
                continue
            args = " ".join(f"<{p.name}>" if p.required else f"[{p.name}]" for p in sub.parameters)
            cmds[sub.qualified_name] = f"`/{sub.qualified_name}{' ' + args if args else ''}` — {sub.description}"
    out = ["**UQMC Bot commands**", "_`<x>` required · `[x]` optional_"]
    for title, names in HELP_SECTIONS:
        lines = [cmds.pop(n) for n in names if n in cmds]
        if lines:
            out.append(f"\n**{title}**\n" + "\n".join(lines))
    if cmds:
        out.append("\n**Other**\n" + "\n".join(cmds.values()))
    out.append("\n**Automatic:** live trip board (pinned) · weekly trip digest · weekly KP roster · sheet change alerts")
    return "\n".join(out)


@bot.tree.command(name="help", description="List the bot's commands")
async def help_cmd(interaction: discord.Interaction):
    await interaction.response.send_message(help_text(), ephemeral=True)


@bot.tree.command(description="Post the trip status digest (default: next 4 weeks)")
@app_commands.describe(weeks="How many weeks ahead (default 4)")
async def digest(interaction: discord.Interaction, weeks: app_commands.Range[int, 1, 12] = DIGEST_WEEKS):
    await interaction.response.defer()
    acts = await load_or_report(interaction)
    if acts is None:
        return
    embeds = build_digest(acts, today_local(), weeks)
    for i in range(0, len(embeds), 10):  # max 10 embeds per message
        await interaction.followup.send(embeds=embeds[i:i + 10])


# ---------- scheduled jobs ----------

def _channel(channel_id: str):
    ch = bot.get_channel(int(channel_id))
    if ch is None:
        print(f"Channel {channel_id} not found (is the bot in it / can it see it?)")
    return ch


async def _post(channel, text: str):
    for chunk in chunk_text(text):
        await channel.send(chunk)


@tasks.loop(time=time(hour=DIGEST_HOUR, tzinfo=TZ))
async def weekly_digest():
    """Mondays: every trip in the next 4 weeks with leader, on-call and paperwork status."""
    today = today_local()
    if today.weekday() != 0:
        return
    channel = _channel(DIGEST_CHANNEL_ID)
    if channel is None:
        return
    try:
        acts = await sheets.fetch_activities()
    except Exception as e:
        print(f"Digest failed to read sheet: {e}")
        return
    embeds = build_digest(acts, today)
    for i in range(0, len(embeds), 10):
        await channel.send(embeds=embeds[i:i + 10])


@tasks.loop(time=time(hour=DIGEST_HOUR, tzinfo=TZ))
async def weekly_kp():
    """Mondays: who is on KP this week."""
    today = today_local()
    if today.weekday() != 0:
        return
    channel = _channel(KP_CHANNEL_ID)
    if channel is None:
        return
    try:
        entries = await sheets.fetch_kp(today)
    except Exception as e:
        print(f"Weekly KP failed to read the KP Roster: {e}")
        return
    await channel.send(kp_report(entries, today, "this week"))


def load_snapshot() -> list[sheets.Activity] | None:
    try:
        return [sheets.Activity.from_dict(d) for d in json.loads(STATE_FILE.read_text())]
    except (FileNotFoundError, ValueError, TypeError, KeyError):
        return None


def save_snapshot(acts: list[sheets.Activity]):
    STATE_FILE.write_text(json.dumps([a.to_dict() for a in acts]))


# ---------- live trip board: one message, edited in place whenever the sheet (or the date) changes ----------

def calendar_embeds(acts: list[sheets.Activity], today: date) -> list[discord.Embed]:
    """Same content as the digest. Shrinks the window if it won't fit one message
    (max 10 embeds, 6000 chars in total)."""
    for weeks in range(CALENDAR_WEEKS, 0, -1):
        embeds = build_digest(acts, today, weeks, prefix="📅 UQMC trip board")
        if len(embeds) <= 10 and sum(len(e) for e in embeds) <= 5900:
            break
    embeds[-1].set_footer(text="Live — updates automatically when the sheet changes · last change")
    embeds[-1].timestamp = datetime.now(TZ)
    return embeds


def _load_calendar_state() -> dict:
    try:
        return json.loads(CALENDAR_STATE.read_text())
    except (FileNotFoundError, ValueError):
        return {}


async def refresh_calendar(acts: list[sheets.Activity]):
    """Edit the board message if its content changed; post (and try to pin) a new one if it's gone."""
    if not CALENDAR_CHANNEL_ID:
        return
    channel = _channel(CALENDAR_CHANNEL_ID)
    if channel is None:
        return
    embeds = calendar_embeds(acts, today_local())
    key = "\n".join((e.title or "") + (e.description or "") for e in embeds)
    state = _load_calendar_state()
    try:
        msg = None
        if state.get("channel") == channel.id and state.get("message"):
            if state.get("content") == key:
                return  # nothing changed — don't touch the message
            try:
                msg = await channel.fetch_message(state["message"])
            except discord.NotFound:
                msg = None
        if msg is not None:
            await msg.edit(embeds=embeds)
        else:
            msg = await channel.send(embeds=embeds)
            try:
                await msg.pin()
            except discord.HTTPException:
                print("Trip board: couldn't pin (bot needs Manage Messages / Pin Messages)")
        CALENDAR_STATE.write_text(json.dumps({"channel": channel.id, "message": msg.id, "content": key}))
    except discord.HTTPException as e:
        print(f"Trip board couldn't update: {e}")


@tasks.loop(minutes=5)
async def change_watch():
    try:
        new = await sheets.fetch_activities()
    except Exception as e:
        print(f"Change watch failed to read sheet: {e}")
        return
    await refresh_calendar(new)
    old = load_snapshot()
    if old is None:  # first run: record a baseline, don't announce everything as "new"
        save_snapshot(new)
        return
    if len(new) < max(1, len(old) // 2):  # looks like a bad/partial read, not a real edit
        print("Change watch: sheet looks truncated, ignoring this read")
        return
    if new == old:
        return
    msgs = checks.diff_activities(old, new, today_local())
    if msgs:
        channel = _channel(ALERT_CHANNEL_ID) if ALERT_CHANNEL_ID else None
        if channel is None:
            return
        shown = msgs[:12]
        text = "**Sheet updated**\n" + "\n".join(shown)
        if len(msgs) > len(shown):
            text += f"\n…and {len(msgs) - len(shown)} more changes — check the sheet."
        try:
            await _post(channel, text)
        except discord.HTTPException as e:
            print(f"Change watch couldn't post: {e}")
            return  # keep old snapshot so we retry next time
    save_snapshot(new)


@weekly_digest.before_loop
@weekly_kp.before_loop
@change_watch.before_loop
async def _wait_ready():
    await bot.wait_until_ready()


@bot.event
async def on_ready():
    print(f"Logged in as {bot.user} ({bot.user.id})")


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"])
