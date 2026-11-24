"""Pure logic: paperwork status, readiness gaps and sheet change detection (no Discord)."""
from collections import defaultdict
from datetime import date

from sheets import Activity


def is_live(a: Activity, today: date) -> bool:
    """Still to happen and not cancelled/rained out (those have an Outcome)."""
    return a.end >= today and not a.outcome


def _done(value: str) -> bool:
    v = value.strip().lower()
    return v.startswith("yes") or v == "n/a"


def paperwork_missing(a: Activity) -> list[str]:
    steps = [("AP & RA drafted", a.ap_drafted),
             ("AP & RA submitted", a.ap_submitted),
             ("external review", a.ext_review),
             ("website event drafted", a.web_drafted),
             ("published", a.published)]
    if a.category.lower() == "social":  # socials don't need AP & RA / external review
        steps = steps[3:]
    return [label for label, v in steps if not _done(v)]


def readiness_gaps(a: Activity) -> list[str]:
    if a.category.lower() == "social":
        return []
    gaps = []
    if not a.leaders:
        gaps.append("no leader assigned")
    if not a.on_call:
        gaps.append("no on-call person")
    if not a.groupchat:
        gaps.append("no carpool/group chat link")
    return gaps


def _field_changes(old: Activity, new: Activity, today: date) -> list[str]:
    msgs = []
    if new.end < today:
        return msgs
    label = f"**{new.trip}** ({new.date_str()})"
    if old.outcome != new.outcome and new.outcome.lower() != "ran":
        msgs.append(f"⚠️ {label}: outcome now “{new.outcome}”" if new.outcome
                    else f"✅ {label}: outcome “{old.outcome}” cleared")
    if old.leaders != new.leaders:
        msgs.append(f"👥 {label}: leaders {', '.join(old.leaders) or 'none'} → "
                    f"{', '.join(new.leaders) or 'none'}")
    if old.paperwork_resp != new.paperwork_resp:
        msgs.append(f"📝 {label}: paperwork responsibility "
                    f"{old.paperwork_resp or 'unassigned'} → {new.paperwork_resp or 'unassigned'}")
    if (old.on_call, old.on_call_phone) != (new.on_call, new.on_call_phone):
        msgs.append(f"📞 {label}: on-call {old.on_call or 'unassigned'} → "
                    f"{new.on_call or 'unassigned'}")
    return msgs


def diff_activities(old: list[Activity], new: list[Activity], today: date) -> list[str]:
    """Human-readable list of meaningful changes between two sheet snapshots."""
    by_old, by_new = defaultdict(list), defaultdict(list)
    for a in old:
        by_old[a.trip].append(a)
    for a in new:
        by_new[a.trip].append(a)

    msgs = []
    for trip in sorted(set(by_old) | set(by_new)):
        n = list(by_new.get(trip, []))
        o_rest = []
        for x in by_old.get(trip, []):
            match = next((y for y in n if (y.start, y.end) == (x.start, x.end)), None)
            if match:
                n.remove(match)
                msgs += _field_changes(x, match, today)
            else:
                o_rest.append(x)
        o_rest.sort(key=lambda a: a.start)
        n.sort(key=lambda a: a.start)
        pairs = min(len(o_rest), len(n))
        for x, y in zip(o_rest[:pairs], n[:pairs]):
            if max(x.end, y.end) >= today:
                msgs.append(f"📅 **{trip}** rescheduled: {x.date_str()} → {y.date_str()}")
                msgs += _field_changes(x, y, today)
        for y in n[pairs:]:
            if y.end >= today:
                msgs.append(f"🆕 **{trip}** added: {y.date_str()} ({y.category})")
        for x in o_rest[pairs:]:
            if x.end >= today:
                msgs.append(f"🗑️ **{trip}** removed from the sheet: {x.date_str()}")
    return msgs
