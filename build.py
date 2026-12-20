#!/usr/bin/env python3
"""Render v3/index.html (self-contained: inline CSS/JS, no external requests) from data/dashboard.json.

The weekly calendar is a fixed Sunday-Saturday week starting at meta.week_start. The page is rebuilt
Saturday night for the following week. By default week_start is the upcoming Sunday (or today if
today is Sunday); --week-start overrides it and the value used is written back to meta.week_start.
When the page is viewed before week_start, a small "Rest of this week" strip shows the remaining days.
The inline script highlights today and dims past days based on the viewing date (America/Denver).

Template: template_v3.html + v3_sprite.svg. v1 and v2 were retired (Oct 2026); the root index.html and
v2/index.html are static redirects to v3/ and are not touched by this script.
Exits 3 (without writing) if any term from data/private_hide.txt appears in the rendered HTML.

Usage: python3 build.py [--json data/dashboard.json] [--out v3/index.html] [--week-start YYYY-MM-DD]
                        [--no-stamp] [--now ISO] [--skip-byu-refresh]
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import html
import json
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

from youth_skip import youth_skipped

HERE = Path(__file__).resolve().parent
RANGE_DAYS = 24
DOW = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# ------------------------------------------------------------------ helpers

def esc(s) -> str:
    return html.escape(str(s or ""), quote=True)


def d(s: str) -> dt.date:
    return dt.date.fromisoformat(s)


def fmt_time(hhmm: str | None) -> str:
    if not hhmm:
        return ""
    h, m = map(int, hhmm.split(":"))
    ap = "AM" if h < 12 else "PM"
    h12 = h % 12 or 12
    return f"{h12}:{m:02d} {ap}"


def covers(ev: dict, day: dt.date) -> bool:
    start = d(ev["date"])
    end = d(ev.get("end_date") or ev["date"])
    return start <= day <= end


# ------------------------------------------------------------------ model

def upcoming_sunday(day: dt.date) -> dt.date:
    """Sunday -> same day; Monday..Saturday -> the next Sunday."""
    return day + dt.timedelta(days=(6 - day.weekday()) % 7)


class Model:
    def __init__(self, data: dict, now: dt.datetime, week_start: dt.date | None = None):
        self.data = data
        # Private hide list (not committed): any event/todo mentioning a listed term is left off the pages.
        _hp = Path(__file__).resolve().parent / "data" / "private_hide.txt"
        _terms = [l.strip().lower() for l in _hp.read_text().splitlines() if l.strip() and not l.startswith("#")] if _hp.exists() else []
        if _terms:
            _hit = lambda o: any(t in json.dumps(o, ensure_ascii=False).lower() for t in _terms)
            data["events"] = [e for e in data.get("events", []) if not _hit(e)]
            data["todos"] = [t for t in data.get("todos", []) or [] if not _hit(t)]
            _y = data.get("youth") or {}
            if _y.get("activities"):
                _y["activities"] = [a for a in _y["activities"] if not _hit(a)]
            _b = (data.get("sports") or {}).get("byu") or {}
            if _b.get("games"):
                _b["games"] = [g for g in _b["games"] if not _hit({k: v for k, v in g.items() if k != "venue"})]  # venue is never shown
        self.now = now
        self.today = now.date()
        self.meta = data.get("meta", {})
        self.people = data.get("people", {})
        self.kids = data.get("kids", [])
        self.events = [e for e in data.get("events", []) if e.get("date")]
        self.week_start = week_start or upcoming_sunday(self.today)
        self.week_end = self.week_start + dt.timedelta(days=6)
        self.later_days = int(self.meta.get("later_days", 8))
        self.first = min(self.today, self.week_start) - dt.timedelta(days=1)
        self.last = max(self.today + dt.timedelta(days=RANGE_DAYS),
                        self.week_end + dt.timedelta(days=self.later_days + 7))

    def days(self):
        day = self.first
        while day <= self.last:
            yield day
            day += dt.timedelta(days=1)

    def events_on(self, day: dt.date) -> list[dict]:
        return [e for e in self.events if covers(e, day)]

    def flags_on(self, day: dt.date) -> dict[str, dict[str, str]]:
        """{flag: {kid: reason_title}} -- first reason wins per kid."""
        out: dict[str, dict[str, str]] = {"no_school": {}, "half_day": {}}
        for e in self.events_on(day):
            f = e.get("flag")
            if f in out:
                for w in e.get("who", []):
                    out[f].setdefault(w, e.get("title", ""))
        # a kid with no school isn't also on a half day
        for k in list(out["half_day"]):
            if k in out["no_school"]:
                del out["half_day"][k]
        return out

    def routine_items(self, day: dt.date) -> list[dict]:
        items = []
        flags = self.flags_on(day)
        for kid in self.kids:
            r = kid.get("routine")
            if not r or DOW[day.weekday()] not in r.get("days", []):
                continue
            if kid["id"] in flags["no_school"]:
                continue
            items.append({
                "id": f"routine-{kid['id']}-{day}", "date": day.isoformat(),
                "start": r.get("start"), "end": r.get("end"),
                "title": r.get("title", "In person"), "note": r.get("note", ""),
                "who": [kid["id"]], "kind": "routine", "priority": "normal",
            })
        return items

    def kid_status(self, kid: dict, day: dt.date) -> tuple[str, str]:
        """(css-class, text) describing the kid's school day."""
        flags = self.flags_on(day)
        kid_id = kid["id"]
        if kid_id in flags["no_school"]:
            reason = flags["no_school"][kid_id]
            reason = "" if reason.lower().startswith("no school") and "\u2014" not in reason else reason
            reason = re.sub(r"^no school\s*\u2014\s*", "", reason, flags=re.I)
            return "off", "No school" + (f" \u00b7 {reason}" if reason else "")
        if day.weekday() >= 5:
            return "weekend", "Weekend"
        if kid_id in flags["half_day"]:
            return "half", "Half day \u00b7 out at 12 PM"
        r = kid.get("routine")
        if r:
            if DOW[day.weekday()] in r.get("days", []):
                return "inperson", f"In person {fmt_time(r.get('start'))}\u2013{fmt_time(r.get('end'))}"
            return "online", r.get("online_title", "Online")
        return "school", "School day"


# ------------------------------------------------------------------ rendering helpers

ABSORB_RE = re.compile(r"^(term|quarter|q)\s*\d+\s+ends$", re.I)


# trims for compact labels: drop parenthetical/after-comma detail
SHORT_RE = re.compile(r"\s*(\(.*?\)|,.*)$")


YOUTH_GROUP_ORDER = {"all_youth": 0, "all_ym": 1, "teachers": 2, "deacons": 3, "priests": 4, "yw": 5}


def youth_activities(m: Model) -> list[dict]:
    """Effective youth list: sheet/manual items win; ward-site items only fill dates the sheet doesn't cover
    (and never duplicate a sheet title within 3 weeks). Each item gets a 'who' list of our boys."""
    y = m.data.get("youth", {}) or {}
    quorums = y.get("quorums") or {"luke": "teachers", "wyatt": "deacons"}
    acts = [a for a in (y.get("activities") or []) if a.get("date") and not youth_skipped(a)]
    primary = [a for a in acts if a.get("source") != "site"]
    site = [a for a in acts if a.get("source") == "site"]
    pdates = {a["date"] for a in primary}
    norm = lambda t: re.sub(r"[^a-z0-9]", "", (t or "").lower())
    out = list(primary)
    for a in site:
        if a["date"] in pdates:
            continue
        if any(norm(a.get("title")) == norm(p.get("title")) and abs((d(a["date"]) - d(p["date"])).days) <= 21
               for p in primary):
            continue
        out.append(a)
    res = []
    for a in out:
        g = a.get("group", "all_youth")
        if g in ("all_youth", "all_ym"):
            who = [k for k in quorums]                       # both boys
        else:
            who = [k for k, q in quorums.items() if q == g]
        if not who:
            continue                                         # priests / YW: not our boys
        res.append(dict(a, who=who))
    res.sort(key=lambda a: (a["date"], YOUTH_GROUP_ORDER.get(a.get("group"), 9), a.get("start") or ""))
    return res


def rem_to_var(css: str) -> str:
    """Sizes are authored in rem; turn them into per-page units so each page can auto-fit on its own."""
    return re.sub(r"(-?\d*\.?\d+)rem\b", lambda mo: f"calc(var(--fs) * {mo.group(1)})", css)


# ------------------------------------------------------------------ v3 (two soft pages)
# v3/index.html: pastel rounded cards, bigger icons, less chrome. Page 1 "Today" = a colour-coded card per kid
# (today's items + a small Tomorrow box; youth folded in and tagged YM / All youth), parents strip,
# Come Follow Me (today's scripture from come_follow_me.daily) + Strength of Youth (today's tip).
# No standalone Young Men card. Page 2 "This week" = 10 large day tiles starting today
# (up to 6 items each, youth included and tagged). Everything is rendered for the
# whole date range and the inline script picks today/tomorrow/the 10 tiles from the viewing date
# (America/Denver).

V3_ICON_RULES = [
    (r"\bno school\b|cancel", "x"), (r"\bbreak\b", "leaf"), (r"half day", "clock"),
    (r"pre-?ride", "mtn"), (r"race|final|tournament|championship|\bgame\b|\bmeet\b", "trophy"),
    (r"\bmtb\b|bike|cycling", "bike"), (r"\bact\b|pre-act|test|exam|quiz", "pencil"),
    (r"service|help", "heart"), (r"flight|\bfly\b|airport", "plane"),
    (r"lunch|dinner|breakfast|meal|treat", "food"),
    (r"read|assembly|book|fireside|devotional|scripture|seminary|church|sacrament", "book"),
    (r"conference|youth|festival|party|dance|activity", "users"),
    (r"campus|in person|tour|mtc|temple|visit", "pin"), (r"term|quarter|semester|grades", "cap"),
    (r"online", "laptop"), (r"apparel|shirt|uniform|dress", "shirt"), (r"picture|photo|retake", "spark"),
]


def v3_icon(text: str, default: str = "spark") -> str:
    t = (text or "").lower()
    for rx, name in V3_ICON_RULES:
        if re.search(rx, t):
            return name
    return default


def ic(name: str) -> str:
    return f'<svg class="ic"><use href="#i-{name}"/></svg>'


def v3_trip_label(title: str) -> str:
    """Away-day tag: just the state, e.g. 'Arizona' / 'California' (keeps hotel/park names off the wall)."""
    t = title or ""
    if re.search(r",\s*AZ\b|arizona|phoenix", t, re.I):
        return "Arizona"
    if re.search(r",\s*CA\b|california", t, re.I):
        return "California"
    return SHORT_RE.sub("", t)


def v3_short(title: str) -> str:
    t = re.sub(r"\s*\u00b7\s*spirit apparel( day)?$", "", title or "", flags=re.I)
    t = re.sub(r"^k-\d+\s+", "", t, flags=re.I)
    t = SHORT_RE.sub("", t)
    return t[:1].upper() + t[1:]


def short_time(hhmm: str | None) -> str:
    if not hhmm:
        return ""
    h, mi = map(int, hhmm.split(":"))
    return f"{h % 12 or 12}:{mi:02d}"


def ordinal(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


def v3_dots(m: Model, who: list[str]) -> str:
    order = [k["id"] for k in m.kids] + ["parents", "family"]
    who = sorted(set(who), key=lambda w: order.index(w) if w in order else 99)
    return '<span class="dots">' + "".join(f'<i class="p-{esc(w)}"></i>' for w in who) + "</span>"


def v3_events(m: Model, day: dt.date) -> list[dict]:
    """Calendar items for a day (no trips, no low priority, no no-school flags); half-day flags keep only
    their extra detail ('K-5 Service Day' -> 'Service Day'); 'Term N ends' folded into a same-day half day."""
    half = m.flags_on(day)["half_day"]
    out = []
    for e in m.events_on(day):
        if e.get("kind") == "trip" or e.get("flag") == "no_school" or e.get("priority") == "low":
            continue
        if e.get("flag") == "half_day":
            rest = re.sub(r"^(k-5 )?half day\s*(\u00b7|\u2014|-)?\s*", "", e.get("title", ""), flags=re.I)
            rest = re.sub(r"\s*\u00b7\s*spirit apparel( day)?$", "", rest, flags=re.I)
            if not rest or re.fullmatch(r"spirit apparel( day)?", rest, re.I):
                continue
            e = dict(e, title=rest[:1].upper() + rest[1:], flag=None)
        if ABSORB_RE.match(e.get("title", "")) and half and set(e.get("who", [])) <= set(half):
            continue
        out.append(e)
    out.sort(key=lambda e: (e.get("start") is not None, e.get("start") or "",
                            {"high": 0, "normal": 1, "low": 2}.get(e.get("priority", "normal"), 1)))
    return out


def v3_youth_on(yacts: list[dict], day: dt.date) -> list[dict]:
    return [a for a in yacts if a["date"] == day.isoformat() and a.get("kind") != "none"]


def v3_ym_label(a: dict) -> str:
    """Short tag so a youth item reads as Young Men (or all-youth), not a school event."""
    return "All youth" if a.get("group") == "all_youth" else "YM"


def v3_ym_tent(a: dict) -> str:
    title = a.get("title") or ""
    return "?" if a.get("tentative") and not title.endswith("?") else ""


def v3_it(icon: str, title: str, small: str = "", cls: str = "", tag: str = "") -> str:
    sm = f"<small>{esc(small)}</small>" if small else ""
    tag_html = f'<span class="ymtag">{esc(tag)}</span> ' if tag else ""
    return (f'<div class="it{(" " + cls) if cls else ""}"><span class="bub">{ic(icon)}</span>'
            f'<span class="itx"><span class="itt">{tag_html}{esc(title)}</span>{sm}</span></div>')


def v3_kid_today(m: Model, kid: dict, day: dt.date, yacts: list[dict]) -> str:
    kid_id, parts = kid["id"], []
    cls, text = m.kid_status(kid, day)
    r = kid.get("routine") or {}
    if cls == "off":
        reason = re.sub(r"^No school( \u00b7 )?", "", text)
        parts.append(v3_it("leaf" if "break" in reason.lower() else "x", "No school", reason, "st-off"))
    elif cls == "half":
        absorbed = [e["title"] for e in m.events_on(day) if not e.get("flag") and ABSORB_RE.match(e.get("title", ""))
                    and kid_id in e.get("who", [])]
        parts.append(v3_it("clock", "Half day", " \u00b7 ".join(["Out at 12 PM"] + absorbed), "st-half"))
    elif cls == "inperson":
        place = "Lehi campus" if "lehi" in (r.get("title", "") + kid.get("campus", "")).lower() else "In person"
        parts.append(v3_it("pin", place, f'{short_time(r.get("start"))} \u2013 {short_time(r.get("end"))}', "st-in"))
        note = r.get("note") or ""
        if note:
            a, _, b = note.partition(" + ")
            parts.append(v3_it(v3_icon(note, "pack"), a, f"+ {b}" if b else ""))
    elif cls == "online":
        parts.append(v3_it("laptop", "Online day", r.get("online_title", "")))
    elif cls == "school":
        parts.append(v3_it("pack", "School day"))
    for e in v3_events(m, day):
        who = e.get("who", [])
        if kid_id not in who and "family" not in who:
            continue
        title = e.get("title", "")
        mo = re.match(r"^(.*?)\s*\(([^()]*)\)$", title)
        small_bits = []
        if e.get("start"):
            small_bits.append(fmt_time(e["start"]))
        if mo:
            title = mo.group(1)
            small_bits.append(mo.group(2)[:1].upper() + mo.group(2)[1:])
        elif e.get("note"):
            small_bits.append(re.split(r"[;(]", e["note"])[0].strip())
        if e.get("end_date") and e["end_date"] != e["date"]:
            s, en = d(e["date"]), d(e["end_date"])
            small_bits.append(f"day {(day - s).days + 1} of {(en - s).days + 1}")
        title = re.sub(r"\s*\u00b7\s*spirit apparel( day)?$", "", title, flags=re.I)
        parts.append(v3_it("plane" if e.get("kind") == "flight" else v3_icon(title), title, " \u00b7 ".join(small_bits)))
    for a in v3_youth_on(yacts, day):
        if kid_id not in a.get("who", []):
            continue
        when = fmt_time(a["start"]) if a.get("start") else ""
        parts.append(v3_it(v3_icon(a.get("title"), "users"), (a.get("title") or "") + v3_ym_tent(a),
                           when, "yth", v3_ym_label(a)))
    if not parts:
        parts.append(v3_it("sun", "Free day", "Nothing scheduled", "free"))
    return "".join(parts)


def v3_kid_tomorrow(m: Model, kid: dict, day: dt.date, yacts: list[dict]) -> str:
    kid_id, bits = kid["id"], []
    cls, text = m.kid_status(kid, day)
    if cls == "off":
        bits.append('<span class="no">No school</span>')
    elif cls == "half":
        bits.append('<span class="hf">Half day</span>')
    elif cls == "inperson":
        bits.append("Lehi campus" if "lehi" in ((kid.get("routine") or {}).get("title", "")).lower() else "In person")
    elif cls == "online":
        bits.append("Online day")
    for e in v3_events(m, day):
        who = e.get("who", [])
        if kid_id in who or "family" in who:
            t = short_time(e.get("start"))
            bits.append(esc(v3_short(e.get("title", ""))) + (f" {t}" if t else ""))
    for a in v3_youth_on(yacts, day):
        if kid_id in a.get("who", []):
            bits.append(f'<span class="ymtag">{esc(v3_ym_label(a))}</span> {esc(v3_short(a.get("title") or "") + v3_ym_tent(a))}')
    if not bits:
        bits.append("School day" if cls == "school" else "Nothing scheduled")
    return " \u00b7 ".join(bits)


def render_v3_kids(m: Model) -> str:
    yacts = youth_activities(m)
    y = m.data.get("youth") or {}
    quorums = y.get("quorums") or {}
    cards = []
    for kid in m.kids:
        q = quorums.get(kid["id"])
        sub = f'{ordinal(kid.get("grade"))} \u00b7 {q.title()}' if q else f'{ordinal(kid.get("grade"))} grade'
        today = "".join(f'<div class="items" data-d0="{day.isoformat()}">{v3_kid_today(m, kid, day, yacts)}</div>'
                        for day in m.days())
        tmrw = "".join(f'<span class="tm" data-d1="{day.isoformat()}">{v3_kid_tomorrow(m, kid, day, yacts)}</span>'
                       for day in m.days())
        cards.append(f'<div class="kid p-{esc(kid["id"])}"><div class="top"><div class="av">{esc(kid["name"][:1])}</div>'
                     f'<div><div class="nm">{esc(kid["name"])}</div><div class="gr">{esc(sub)}</div></div></div>'
                     f'{today}<div class="tmrw"><b>Tomorrow</b>{tmrw}</div></div>')
    return "".join(cards)


def render_v3_parents(m: Model) -> str:
    """Slim lavender strip for parent/family-only items (flights, trips). Hidden by JS when today and tomorrow are empty."""
    kid_ids = {k["id"] for k in m.kids}
    out = []
    for day in m.days():
        bits, trips_key, only_trips = [], [], True
        for e in m.events_on(day):
            if e.get("kind") == "trip":
                trips_key.append(v3_trip_label(e.get("title")))
                bits.append(f'<span class="pb away">{ic("bag")}{esc(v3_trip_label(e.get("title")))}</span>')
        for e in v3_events(m, day):
            if set(e.get("who", [])) & kid_ids or "family" in e.get("who", []):
                continue
            t = fmt_time(e.get("start"))
            only_trips = False
            icon = "plane" if e.get("kind") == "flight" else v3_icon(e.get("title"), "cal")
            bits.append(f'<span class="pb">{ic(icon)}{esc(v3_short(e.get("title")))}{f"<small>{esc(t)}</small>" if t else ""}</span>')
        if bits:
            out.append(f'<span class="pday" data-date="{day.isoformat()}" data-trips="{esc("|".join(trips_key))}"'
                       f'{" data-only-trips" if only_trips else ""}><b class="pd"></b>{"".join(bits)}</span>')
    return "".join(out)


def v3_dow(k) -> str:
    return str(k or "")[:3].title()


# FSY topic -> emoji for the kid-friendly landscape cards (first keyword match wins)
FSY_TOPIC_EMOJI = [(("body", "health"), "\U0001F4AA"), (("sabbath", "temple", "worship"), "\u26EA"),
    (("media", "music", "phone", "screen"), "\U0001F4F1"), (("friend", "relationship", "dating"), "\U0001F91D"),
    (("language", "word", "speak"), "\U0001F5E3\uFE0F"), (("dress", "modest", "appearance"), "\U0001F455"),
    (("honest", "integrity"), "\u2705"), (("work", "self-reliance", "education"), "\U0001F6E0\uFE0F"),
    (("family",), "\U0001F3E1"), (("pray", "spirit", "jesus", "christ"), "\U0001F31F"),
    (("repent", "agency", "choose", "choice"), "\U0001F9ED")]


def fsy_emoji(topic: str) -> str:
    t = (topic or "").lower()
    return next((e for keys, e in FSY_TOPIC_EMOJI if any(k in t for k in keys)), "\U0001F31F")


def _em(s: str, on: bool) -> str:
    return f'<i class="em">{s}</i>' if on else ""


def _v3_prayer(m, emoji: bool = False) -> str:
    """'Prayer: <boy>' line. Rotates weekly (Sunday start) through meta.prayer_rotation.order from anchor_sunday;
    the iPad works out the current week client-side so it advances without a rebuild."""
    pr = (m.meta.get("prayer_rotation") or {})
    order = [k for k in (pr.get("order") or []) if k]
    if not order or not pr.get("anchor_sunday"):
        return ""
    names = {k.get("id"): k.get("name") for k in m.kids if isinstance(k, dict)}
    spans = "".join(f'<b class="pr-n p-{esc(k)}" data-i="{i}">{esc(names.get(k) or k.title())}</b>' for i, k in enumerate(order))
    return (f'<div class="prayer" data-anchor="{esc(pr["anchor_sunday"])}" data-n="{len(order)}">'
            f'<span class="pr-l">{_em("\U0001F64F", emoji)}Prayer:</span> {spans}</div>')


def render_v3_spirit(m: Model, emoji: bool = False) -> str:
    """CFM: week's lesson title + reading, then TODAY's scripture/thought from come_follow_me.daily (one element per
    weekday with data-dow; JS shows the one matching the iPad's date). Falls back to the featured question when no
    daily queue is loaded. FSY: chapter + today's tip (large) and tomorrow's tip from daily_by_weekday.
    emoji=True (live landscape): kid-friendly emoji accents (mockup A) instead of the line-icon bubbles."""
    sp = m.data.get("spiritual", {}) or {}
    cfm = sp.get("come_follow_me", {}) or {}
    fsy = sp.get("strength_of_youth", {}) or {}
    pending_cfm = cfm.get("status") == "pending" or not cfm.get("reading")
    qs = cfm.get("questions") or []
    fi = cfm.get("featured_question", 0)
    q = qs[fi] if isinstance(fi, int) and 0 <= fi < len(qs) else (qs[0] if qs else "")
    ref = ""
    mo = re.match(r"^(.*?)\s*\(([^()]*)\)\s*$", q)
    if mo:
        q, ref = mo.group(1), mo.group(2)
    dates = cfm.get("dates_label") or ""
    dates_s = f" \u00b7 {esc(dates)}" if dates else ""
    daily = [x for x in (cfm.get("daily") or []) if isinstance(x, dict) and x.get("dow")] if not pending_cfm else []
    fallback = (f'<div class="sq">{_em("\U0001F4AC", emoji)}{" " if emoji else ""}{esc(q)}{f" <i>{esc(ref)}</i>" if ref else ""}</div>' if q else "")
    cfd = ""
    if daily:
        boxes = []
        for x in daily:
            quote = (x.get("quote") or "").strip()
            body = (f'<div class="cq">\u201c{esc(quote)}\u201d</div>' if quote else "") + \
                   (f'<div class="ct">{esc(x.get("thought"))}</div>' if x.get("thought") else "")
            sref = esc(x.get("scripture") or "")
            boxes.append(f'<div class="tbox cfd" data-dow="{esc(v3_dow(x["dow"]))}"><div class="tk">'
                         f'{_em("\u2728", emoji) + "Scripture of the day" if emoji else "Today"}'
                         f'{f" <span>{sref}</span>" if sref else ""}</div>{body}</div>')
        # no item for today's weekday -> show the featured question instead
        cfd = "".join(boxes) + (f'<div class="cfd-none">{fallback}</div>' if fallback else "")
    cfm_badge = _em("\U0001F4D6", emoji) or f'<span class="bub">{ic("book")}</span>'
    fsy_badge = _em("\U0001F6E1\uFE0F", emoji) or f'<span class="bub">{ic("star")}</span>'
    cfm_html = (f'<div class="sc cfm{" pending" if pending_cfm else ""}">'
                f'<div class="sk">{cfm_badge}Come, Follow Me{dates_s}</div>'
                f'<div class="stt">{esc(cfm.get("title") or CFM_WAIT)}</div>'
                + (f'<div class="srd">{_em("\U0001F4DA", emoji)}{esc(cfm.get("reading"))}</div>' if cfm.get("reading") else "")
                + _v3_prayer(m, emoji)
                + (cfd or fallback) + "</div>")
    pending_fsy = fsy.get("status") == "pending" or not fsy.get("topic")
    topic = fsy.get("topic") or "This month\u2019s chapter is on its way"
    chap = ""
    mo = re.match(r"^(ch(?:apter)?\.?\s*\d+)\s*:\s*(.+)$", topic, re.I)
    if mo:
        chap, topic = mo.group(1), mo.group(2)
    tipmap = fsy.get("daily_by_weekday") or {}
    tips = ""
    if tipmap and not pending_fsy:
        t0 = "".join(f'<span class="tip" data-dow="{esc(v3_dow(k))}">{esc(v)}</span>' for k, v in tipmap.items())
        tips = (f'<div class="tbox t-today"><div class="tk">{_em("\U0001F3AF", emoji)}Try today</div><div class="ft">{t0}</div></div>'
                f'<div class="sq t-tmrw"><b>{_em("\U0001F51C", emoji)}Tomorrow</b>{t0}</div>')
    elif fsy.get("daily_application"):
        tips = f'<div class="tbox"><div class="tk">{_em("\U0001F3AF", emoji)}Try today</div><div class="ft">{esc(fsy["daily_application"])}</div></div>'
    sub = " \u00b7 ".join(x for x in (chap, fsy.get("label")) if x)
    fsy_html = (f'<div class="sc fsy{" pending" if pending_fsy else ""}">'
                f'<div class="sk">{fsy_badge}Strength of Youth</div>'
                f'<div class="stt">{_em(fsy_emoji(topic), emoji and not pending_fsy)}{esc(topic)}</div>'
                + (f'<div class="srd">{esc(sub)}</div>' if sub else "") + f'{tips}</div>')
    return cfm_html + fsy_html


def render_land_spirit(m: Model) -> str:
    """Compact CFM + FSY cards for the wall page (landscape): kicker, this week's title and ONE overview line.
    Tapping a card still opens its deep-dive popup (build_study.py). The 'Prayer:' rotation (and its hidden
    long-press egg) stays on the CFM overview line. Same data as render_v3_spirit, so the Saturday refresh fills it."""
    sp = m.data.get("spiritual", {}) or {}
    cfm = sp.get("come_follow_me", {}) or {}
    fsy = sp.get("strength_of_youth", {}) or {}
    pending_cfm = cfm.get("status") == "pending" or not cfm.get("reading")
    dates = cfm.get("dates_label") or ""
    dates_s = f" \u00b7 {esc(dates)}" if dates else ""
    line = (f'<span class="srd">{_em("\U0001F4DA", True)}{esc(cfm.get("reading"))}</span>' if cfm.get("reading") else "") + _v3_prayer(m, True)
    cfm_html = (f'<div class="sc cfm mini{" pending" if pending_cfm else ""}">'
                f'<div class="sk">{_em("\U0001F4D6", True)}Come, Follow Me{dates_s}</div>'
                f'<div class="stt">{esc(cfm.get("title") or CFM_WAIT)}</div>'
                f'<div class="sline">{line}</div></div>')
    pending_fsy = fsy.get("status") == "pending" or not fsy.get("topic")
    topic = fsy.get("topic") or "This month\u2019s chapter is on its way"
    chap = ""
    mo = re.match(r"^(ch(?:apter)?\.?\s*\d+)\s*:\s*(.+)$", topic, re.I)
    if mo:
        chap, topic = mo.group(1), mo.group(2)
    month = re.sub(r"\s*chapter$", "", fsy.get("label") or "", flags=re.I)
    focus = (fsy.get("focus") or "").strip() if not pending_fsy else ""
    one = " \u00b7 ".join(x for x in (chap, focus or month) if x)
    fsy_html = (f'<div class="sc fsy mini{" pending" if pending_fsy else ""}">'
                f'<div class="sk">{_em("\U0001F6E1\uFE0F", True)}Strength of Youth{f" \u00b7 {esc(month)}" if month else ""}</div>'
                f'<div class="stt">{_em(fsy_emoji(topic), not pending_fsy)}{esc(topic)}</div>'
                + (f'<div class="sline"><span class="srd">{esc(one)}</span></div>' if one else "") + "</div>")
    return cfm_html + fsy_html


def v3_tile(m: Model, day: dt.date, yacts: list[dict]) -> str:
    kid_ids = [k["id"] for k in m.kids]
    flags = m.flags_on(day)
    ents = []                                      # (sort key, html)
    big = None
    if day.weekday() < 5:
        groups: dict[str, list[str]] = {}
        for k, reason in flags["no_school"].items():
            groups.setdefault(reason, []).append(k)
        allbrk = set(flags["no_school"]) >= set(kid_ids) and any("break" in r.lower() for r in groups)
        for reason, kids in groups.items():
            brk = "break" in reason.lower()
            label = "Fall break" if brk and "fall" in reason.lower() else ("Break" if brk else "No school")
            if allbrk:
                big = label if brk else big
            ents.append(((0, ""), f'<div class="e {"p-leaf" if brk else "p-red"}"><span class="bub">{ic("leaf" if brk else "x")}</span>'
                                  f'<span class="et"><span class="el">{esc(label)}</span>{v3_dots(m, kids)}</span></div>'))
        if allbrk and big is None:
            big = "No school"
        if flags["half_day"]:
            ents.append(((0, ""), f'<div class="e p-all"><span class="bub">{ic("clock")}</span>'
                                  f'<span class="et"><span class="el">Half day</span>{v3_dots(m, list(flags["half_day"]))}</span></div>'))
    items = list(v3_events(m, day))
    items += m.routine_items(day)
    for e in items:
        who = e.get("who", [])
        if e.get("kind") == "routine":
            label = "Lehi day" if "lehi" in e.get("title", "").lower() else "In person"
            icon = "pin"
        else:
            label = v3_short(e.get("title", ""))
            icon = "plane" if e.get("kind") == "flight" else v3_icon(e.get("title"))
        small = short_time(e.get("start"))
        if not small and e.get("priority") == "high" and e.get("source") not in ("ahs_feed",) and e.get("note"):
            n = re.split(r"[;(,]", e["note"])[0].strip()
            small = re.sub(r"^starts moved\s+", "", n, flags=re.I)
        if len(who) == 1 and who[0] in kid_ids + ["parents"]:
            pc, dots = f"p-{who[0]}", ""
        else:
            pc, dots = "p-all", v3_dots(m, who)
        ents.append(((1, e.get("start") or ""), f'<div class="e {pc}"><span class="bub">{ic(icon)}</span><span class="et"><span class="el">{esc(label)}</span>'
                    f'{f"<small>{esc(small)}</small>" if small else ""}{dots}</span></div>'))
    for a in v3_youth_on(yacts, day):
        who = a.get("who", [])
        pc, dots = (f"p-{who[0]}", "") if len(who) == 1 else ("p-all", v3_dots(m, who))
        label = v3_short(a.get("title") or "") + v3_ym_tent(a)
        small = short_time(a.get("start"))
        tag = v3_ym_label(a)
        detail = " \u00b7 ".join(x for x in (tag, small) if x)
        ents.append(((1, a.get("start") or "99"), f'<div class="e {pc} yth"><span class="bub">{ic(v3_icon(a.get("title"), "users"))}</span>'
                    f'<span class="et"><span class="el">{esc(label)}</span>'
                    f'<small class="ymtag">{esc(detail)}</small>{dots}</span></div>'))
    ents.sort(key=lambda x: x[0])
    byu = v3_byu_tile_items(m, day)                # lowest priority: listed last, first to fall under "+N more"
    trips = [e for e in m.events_on(day) if e.get("kind") == "trip"]
    trips.sort(key=lambda e: e["date"])
    away = (f'<div class="away">{ic("bag")}{esc(v3_trip_label(trips[-1].get("title")))}</div>' if trips else "")
    cls = "day"
    if big and len(ents) <= 1:
        body = f'<div class="big {"p-leaf" if "break" in big.lower() else "p-red"}">{ic("leaf" if "break" in big.lower() else "x")}{esc(big)}</div>'
        if byu:
            body += f'<div class="ev byu-only">{"".join(h for _, h in byu)}</div>'
    elif ents or byu:
        ents += byu
        MAX = 6                                    # v3 page 2 tiles (youth included, tagged YM / All youth)
        hs = [h for _, h in ents]
        more = f'<div class="more">+{len(hs) - MAX} more</div>' if len(hs) > MAX else ""
        body = f'<div class="ev">{"".join(hs[:MAX if len(hs) > MAX else len(hs)])}{more}</div>'
    else:
        body = '<div class="quiet">Nothing yet</div>'
    if big:
        cls += " brk"
    if day.weekday() >= 5:
        cls += " wkend"
    return (f'<div class="{cls}" data-date="{day.isoformat()}"><div class="dw" data-dow="{DOW[day.weekday()]}">{DOW[day.weekday()]}</div>'
            f'<div class="dn">{day.day}</div>{body}{away}</div>')


# ------------------------------------------------------------------ BYU games (sports.byu.games, from fetch_byu.py)
# Low-key: a navy "BYU" pill + ball icon. Page 2 tiles list them after every family/school/YM item, so the
# "+N more" cap drops them first; page 1 shows today's/tomorrow's in a slim line under the motto.

BYU_ICON = {"football": "fball", "mbb": "bball"}


def byu_games_on(m: Model, day: dt.date) -> list[dict]:
    games = ((m.data.get("sports") or {}).get("byu") or {}).get("games") or []
    out = [g for g in games if g.get("date") == day.isoformat() and g.get("opponent")]
    return sorted(out, key=lambda g: g.get("start") or "99")


def byu_opp(g: dict) -> str:
    """Opponent name, with its current poll rank ("No. 6 Utah") for unplayed games when fetch_byu.py tagged one."""
    rk = g.get("opp_rank")
    return f'No. {int(rk)} {g["opponent"]}' if rk and not g.get("result") else g["opponent"]


def byu_matchup(g: dict) -> str:
    return f'{"@" if g.get("home_away") == "away" else "vs"} {byu_opp(g)}'


def byu_when(g: dict) -> str:
    bits = [fmt_time(g.get("start")) if g.get("start") else "TBA"]
    if g.get("tv"):
        bits.append(g["tv"])
    if g.get("note"):
        bits.append("Exh." if g["note"].lower().startswith("exhib") else g["note"])
    return " \u00b7 ".join(bits)


def v3_byu_tile_items(m: Model, day: dt.date) -> list[tuple]:
    out = []
    for g in byu_games_on(m, day):
        out.append(((2, g.get("start") or "99"),
                    f'<div class="e byu"><span class="bub">{ic(BYU_ICON.get(g.get("sport"), "trophy"))}</span><span class="et">'
                    f'<span class="el"><span class="byutag">BYU</span>{esc(byu_matchup(g))}</span>'
                    f'<small>{esc(byu_when(g))}</small></span></div>'))
    return out


def render_v3_byu_line(m: Model) -> str:
    """One chip per game for every rendered day; JS shows only today's and tomorrow's (label filled in by JS)."""
    tz = ZoneInfo(m.meta.get("timezone", "America/Denver"))
    out = []
    for day in m.days():
        for g in byu_games_on(m, day):
            attrs = f' data-date="{day.isoformat()}"'
            if g.get("start"):
                h, mi = map(int, g["start"].split(":"))
                st = dt.datetime.combine(day, dt.time(h, mi), tz)
                attrs += f' data-end="{(st + dt.timedelta(hours=3, minutes=30)).isoformat()}"'
                if h >= 17:
                    attrs += " data-night"
            out.append(f'<span class="bg"{attrs}>{ic(BYU_ICON.get(g.get("sport"), "trophy"))}<b class="bd"></b>'
                       f'<span class="byutag">BYU</span>{esc(byu_matchup(g))} <small>{esc(byu_when(g))}</small></span>')
    return "".join(out)


# ------------------------------------------------------------------ hidden grades card (data.grades)
# Not shown on the normal page: a display:none overlay opened by a quick triple-tap on the motto (see template JS).

GDASH = "\u2014"


def grade_cls(pct) -> str:
    """green >= 93 (exactly 93 is green), yellow 80 to < 93, red < 80; blank / 0.0 placeholder courses are neutral gray."""
    if not isinstance(pct, (int, float)) or pct <= 0:
        return "gn0"
    return "ga" if pct >= 93 else ("gb" if pct >= 80 else "gc")


def pct_txt(pct: float) -> str:
    """As the school shows it: 100, 98.2, 97.71 (no padded zeros)."""
    return f"{pct:.2f}".rstrip("0").rstrip(".")


def render_v3_grades(m: Model) -> str:
    g = m.data.get("grades") or {}
    cols = []
    for kid in m.kids:
        k = g.get(kid["id"]) or {}
        courses = [c for c in (k.get("courses") or []) if isinstance(c.get("pct"), (int, float)) or c.get("pct") in (None, "")]
        empty = k.get("connected") is False or not any(isinstance(c.get("pct"), (int, float)) for c in courses)
        if empty:
            body = '<div class="gnone">Not connected yet</div>'
        else:
            courses.sort(key=lambda c: -(c["pct"] if isinstance(c.get("pct"), (int, float)) else -1))
            rows = "".join(f'<div class="grow"><span class="gn">{esc(c.get("short") or c.get("name"))}</span>'
                           f'<span class="gp {grade_cls(c.get("pct"))}">{pct_txt(c["pct"]) + "%" if isinstance(c.get("pct"), (int, float)) else GDASH}</span></div>' for c in courses)
            src = {"canvas": "Canvas", "veracross": "Veracross"}.get(k.get("source"), k.get("source") or "")
            asof = ""
            if k.get("as_of"):
                a = d(k["as_of"])
                asof = f"as of {a:%b} {a.day}"
            foot = " \u00b7 ".join(x for x in (src, asof) if x)
            body = f'<div class="glist">{rows}</div>' + (f'<div class="gsrc">{esc(foot)}</div>' if foot else "")
        cols.append(f'<div class="gcol{" gempty" if empty else ""} p-{esc(kid["id"])}"><div class="gk"><span class="av">{esc(kid["name"][:1])}</span>'
                    f'{esc(kid["name"])}</div>{body}</div>')
    return "".join(cols)


CFM_WAIT = "This week\u2019s lesson is on its way"
V3_SPRITE = HERE / "v3_sprite.svg"


# ---------------------------------------------------------------- weekly adventure picks
ADV_DIR = HERE / "data" / "adventures"
ADV_LISTS = {"weekend": "weekend_adventures.csv", "evening": "evening_adventures.csv"}
ADV_HISTORY = 20
_MON = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_SEASON = {"spring": (3, 5), "summer": (6, 8), "fall": (9, 11), "autumn": (9, 11), "winter": (12, 2),
           "school year": (8, 5), "labor day": (8, 9)}


def hide_terms() -> list[str]:
    hp = HERE / "data" / "private_hide.txt"
    if not hp.exists():
        return []
    return [l.strip().lower() for l in hp.read_text().splitlines() if l.strip() and not l.startswith("#")]


def _mrange(a: int, b: int) -> set[int]:
    return {(a - 1 + k) % 12 + 1 for k in range((b - a) % 12 + 1)}


def season_months(text: str) -> set[int]:
    """'Jun-Oct', 'Nov-Mar' (wraps), 'Apr-Jun, Sep-Oct', 'Year-round', 'Summer', 'Fall-Spring', 'July', ...
    Parenthetical notes are ignored. Anything unparseable counts as year-round."""
    allm = set(range(1, 13))
    t = re.sub(r"\([^)]*\)", " ", (text or "").lower())
    if not t.strip() or "year-round" in t or "year round" in t:
        return allm
    out: set[int] = set()
    for part in re.split(r"[,/;&]| and ", t):
        toks = []  # (start, end) per recognised word, in order
        for mo in re.finditer(r"school year|labor day|spring|summer|fall|autumn|winter|[a-z]+", part):
            w = mo.group(0)
            if w in _SEASON:
                toks.append(_SEASON[w])
            elif w[:3] in _MON and (len(w) == 3 or w.startswith(("june", "july", "sept")) or w in (
                    "january", "february", "march", "april", "august", "september", "october", "november", "december")):
                toks.append((_MON[w[:3]], _MON[w[:3]]))
        if not toks:
            continue
        if len(toks) >= 2 and "-" in part:
            out |= _mrange(toks[0][0], toks[-1][1])
        else:
            for a, b in toks:
                out |= _mrange(a, b)
    return out or allm


def pick_adventures(data: dict, week_start: dt.date) -> dict | None:
    """One weekend + one evening adventure for the Sun-Sat week, in season, not on the hide list, not among the
    last ADV_HISTORY picks. Deterministic per week (seeded by week_start); re-running the same week keeps the picks.
    Stored in data['adventures']['this_week']; history in data['meta']['adventure_history']."""
    import csv, random
    terms = hide_terms()
    hidden = lambda row: any(t in json.dumps(row, ensure_ascii=False).lower() for t in terms)
    adv = data.setdefault("adventures", {})
    cur = adv.get("this_week") or {}
    hist = data.setdefault("meta", {}).setdefault("adventure_history", {})
    ws = week_start.isoformat()
    month_for = {"weekend": (week_start + dt.timedelta(days=6)).month,  # the Saturday
                 "evening": (week_start + dt.timedelta(days=3)).month}  # mid-week
    new = {"week_start": ws}
    for kind, fn in ADV_LISTS.items():
        f = ADV_DIR / fn
        if not f.exists():
            continue
        rows = [{k.strip(): (v or "").strip() for k, v in r.items() if k} for r in csv.DictReader(f.open(newline=""))]
        keep = cur.get(kind) if cur.get("week_start") == ws else None
        if keep and not hidden(keep):
            new[kind] = keep
            continue
        h = hist.setdefault(kind, [])
        ok = [r for r in rows if r.get("Name") and not hidden(r)
              and month_for[kind] in season_months(r.get("Best Season(s)", ""))]
        cand = [r for r in ok if r["Name"] not in h] or ok
        if not cand:
            continue
        r = random.Random(f"{ws}:{kind}").choice(cand)
        new[kind] = r
        h.append(r["Name"])
        del h[:-ADV_HISTORY]
    adv["this_week"] = new
    return new


def _short_drive(s: str) -> str:
    s = (s or "").strip()
    s = re.sub(r"\bminutes?\b", "min", s)
    s = re.sub(r"\bhours?\b|\bhrs?\b", "hr", s)
    return s


def adventure_candidates() -> dict:
    """Rows for the on-page '🎲 idea' buttons: hide-filtered, minimal fields, months pre-parsed (m)."""
    import csv
    terms = hide_terms()
    out = {}
    for kind, fn in ADV_LISTS.items():
        f = ADV_DIR / fn
        rows = []
        if f.exists():
            for r in csv.DictReader(f.open(newline="")):
                r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
                if not r.get("Name") or any(t in json.dumps(r, ensure_ascii=False).lower() for t in terms):
                    continue
                rows.append({"n": r["Name"], "d": r.get("Description", ""), "l": r.get("Location", ""),
                             "t": _short_drive(r.get("Drive Time from Highland", "")), "c": r.get("Cost Tier", ""),
                             "s": r.get("Best Season(s)", ""), "x": r.get("Reservation / Fee / Notes", ""),
                             "m": sorted(season_months(r.get("Best Season(s)", "")))})
        out[kind] = rows
    return out


def render_meals(data: dict, today: dt.date) -> str:
    """Meal planner card (landscape); build_meals.block() fills it in and adds the planner popup."""
    return ('<button class="meal" id="mlcard" type="button" aria-label="Meal planner"><span class="me">\U0001F37D\uFE0F</span>'
            '<span class="mt"><b>Tonight: Tap to plan</b><small>Meal planner</small></span></button>')


def render_v3_adventures(m: Model) -> str:
    """Two buttons at the bottom of page 2; tapping one shows a random in-season idea in a popup (JS)."""
    data = adventure_candidates()
    if not any(data.values()):
        return ""
    js = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    btn = lambda kind, lab: (f'<button class="ab {kind}" type="button" data-kind="{kind}"'
                             f'{"" if data.get(kind) else " disabled"}><span class="ae">\U0001F3B2</span>{lab}</button>')
    return ('<div class="adv" id="adv">' + btn("evening", "Evening idea") + btn("weekend", "Weekend idea") + "</div>"
            f'<script type="application/json" id="advdata">{js}</script>')


# ------------------------------------------------------------------ BYU easter-egg popup (tap the faded Y)
# Football + men's basketball only: record / polls / standing, recent results, next games. Data: sports.byu
# (fetch_byu.py, refreshed on each build.py and by run.sh). Optional sports.byu.fight_song = {"src","title","credit"}: played on open
# and the popup stays up for the song; without it (or if play() is rejected) it auto-closes after 30 s.
def byu_live_polls(s: dict, gs: list[dict], today: dt.date) -> list[dict]:
    """BYU's poll ranks that are still current. A rank is dropped (no number shown, never guessed) when it is more than
    9 days old while the season is under way, or -- football, one game a week -- when the poll was published before
    BYU's latest game (it can't reflect that result yet; the new AP/Coaches poll comes out the next day).
    fetch_byu.py brings the number back as soon as the new poll is out. Unranked = no entry = no chip."""
    last = max((g["date"] for g in gs if g.get("result") and g.get("note") != "Exhibition"), default="")
    football = any(g.get("sport") == "football" for g in gs)
    out = []
    for p in s.get("polls") or []:
        rk = p.get("rank")
        if not isinstance(rk, int) or not 0 < rk <= 25:
            continue
        asof = p.get("as_of") or ""
        # AP/Coaches update the day after a game; hide last week's number until then. CFP is weekly on
        # Tuesdays and stays the official rank until the next release, even if a game has been played since.
        if football and p.get("poll") != "CFP" and last and (not asof or asof <= last):
            continue
        if last and asof and (today - d(asof)).days > 9:
            continue
        out.append(p)
    return out


# ------------------------------------------------------------------ CFP bracket mode (BYU "Y" popup)
# data/cfp_bracket.json -> "display_mode": "cfp_bracket" shows the College Football Playoff bracket in the BYU popup
# instead of the BYU football/basketball schedule; "schedule" (or no file) shows the schedule exactly as before.
# The file is separate from dashboard.json, so fetch_byu refreshes never touch it.
CFP_ROUNDS = (("first", "First Round"), ("quarter", "Quarterfinals"), ("semi", "Semifinals"), ("final", "Championship"))


def load_cfp_bracket() -> dict | None:
    p = HERE / "data" / "cfp_bracket.json"
    try:
        c = json.loads(p.read_text())
    except FileNotFoundError:
        return None
    except Exception as e:
        print(f"[build] data/cfp_bracket.json unreadable ({e}); showing the BYU schedule", file=sys.stderr)
        return None
    return c if c.get("display_mode") == "cfp_bracket" else None


CFP_LOGO_SVG = ('<svg class="cf-logo" viewBox="0 0 64 64" role="img" aria-label="College Football Playoff">'
    '<defs><linearGradient id="cfpg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#F2D27A"/><stop offset=".5" stop-color="#C9A24A"/><stop offset="1" stop-color="#9C7726"/></linearGradient></defs>'
    '<path d="M32 2 58 11v19c0 15-10.6 26.6-26 32C16.6 56.6 6 45 6 30V11z" fill="url(#cfpg)" stroke="#0B1F3A" stroke-width="2.2" stroke-linejoin="round"/>'
    '<path d="M32 6.5 53.8 14v16c0 12.6-8.8 22.6-21.8 27.6C18.9 52.6 10.2 42.6 10.2 30V14z" fill="#0B1F3A"/>'
    '<g transform="rotate(-28 32 24)"><ellipse cx="32" cy="24" rx="15" ry="9" fill="#8B4A22" stroke="#F2D27A" stroke-width="1.4"/>'
    '<path d="M22.5 24h19" stroke="#fff" stroke-width="1.3"/><path d="M28 21.6v4.8M31 21.6v4.8M34 21.6v4.8M37 21.6v4.8" stroke="#fff" stroke-width="1.2"/></g>'
    '<text x="32" y="50" text-anchor="middle" font-family="Arial Black, Arial, sans-serif" font-weight="900" font-size="15" fill="#F2D27A" letter-spacing=".5">CFP</text>'
    '</svg>')


def render_cfp_bracket(c: dict, bb_html: str = "") -> str:
    games = {g["id"]: g for g in c.get("games") or []}
    byu_path = set(c.get("byu_path") or [])

    def is_byu(t: dict) -> bool:
        return (t or {}).get("team") == "BYU"

    def side(g: dict, k: str) -> tuple[dict | None, str]:
        """Resolved team for side k of game g, or (None, placeholder text) if not decided yet."""
        t = g.get(k) or {}
        if t.get("team"):
            return t, ""
        src = games.get(t.get("from") or "")
        if src:
            if src.get("status") == "final" and src.get("winner") in ("a", "b"):
                w = src.get(src["winner"]) or {}
                if w.get("team"):
                    return w, ""
            if src.get("round") == "first":
                names = [f'{x.get("seed")} {x.get("team")}' for x in (src.get("a") or {}, src.get("b") or {}) if x.get("team")]
                return None, " / ".join(names) if names else "TBD"
            return None, f'{src.get("label", "TBD")} winner'
        return None, "TBD"

    def team_row(g: dict, k: str) -> str:
        t, ph = side(g, k)
        final = g.get("status") == "final"
        if t is None:
            return f'<div class="cf-t tbd"><span class="cf-s"></span><span class="cf-n">{esc(ph)}</span></div>'
        won = final and g.get("winner") == k
        lost = final and g.get("winner") in ("a", "b") and not won
        cls = "cf-t" + (" byu" if is_byu(t) else "") + (" won" if won else "") + (" lost" if lost else "")
        sc = t.get("score")
        mark = '<span class="cf-w">&#10003;</span>' if won else ""
        return (f'<div class="{cls}"><span class="cf-s">{esc(t.get("seed", ""))}</span>'
                f'<span class="cf-n">{esc(t.get("team", ""))}</span>{mark}'
                f'<span class="cf-p">{esc(sc) if sc is not None and g.get("status") in ("final", "live") else ""}</span></div>')

    def card(g: dict) -> str:
        st = g.get("status")
        meta = f'{g.get("when", "")}' + (f' &middot; {esc(g.get("time"))}' if g.get("time") and st != "final" else "")
        tag = ""
        if st == "final":
            tag = '<span class="cf-tag fin">Final</span>'
        elif st == "live":
            tag = '<span class="cf-tag live">Live</span>'
        byu_in = any(is_byu(side(g, k)[0] or {}) for k in "ab")
        cls = "cf-g" + (" path" if g["id"] in byu_path else "") + (" byug" if byu_in else "")
        if byu_in and st == "final" and is_byu(side(g, g.get("winner") or "")[0] or {}):
            cls += " byuwin"
        return (f'<div class="{cls}" data-g="{esc(g["id"])}"><div class="cf-m"><span class="cf-b">{esc(g.get("venue") if g.get("round") == "first" and g.get("venue") else g.get("label", ""))}</span>{tag}'
                f'<span class="cf-d">{meta}</span></div>{team_row(g, "a")}{team_row(g, "b")}</div>')

    cols = []
    for rk, rname in CFP_ROUNDS:
        gs = [g for g in c.get("games") or [] if g.get("round") == rk]
        cols.append(f'<div class="cf-col cf-{rk}"><div class="cf-rh">{esc(rname)}</div>'
                    f'<div class="cf-gs">{"".join(card(g) for g in gs)}</div></div>')

    # BYU banner: latest BYU result + BYU's next game
    banner = ""
    byu_games = [games[i] for i in c.get("byu_path") or [] if i in games]
    last = next_ = None
    alive = True
    for g in byu_games:
        if g.get("status") == "final":
            last = g
            w = side(g, g.get("winner") or "")[0] or {}
            alive = is_byu(w)
        elif next_ is None:
            next_ = g
    parts = []
    if last:
        wk = last.get("winner")
        w, l = (side(last, wk)[0] or {}, side(last, "b" if wk == "a" else "a")[0] or {})
        if is_byu(w):
            parts.append(f'<div class="cf-ban win"><span class="cf-chk">&#10003;</span><div><small>{esc(last.get("label", ""))} &middot; {esc(last.get("when", ""))}</small>'
                         f'<b>BYU wins! <span class="cf-sc">{esc(w.get("score", ""))}&ndash;{esc(l.get("score", ""))}</span></b>'
                         f'<span class="cf-opp">No. {esc(w.get("seed", ""))} BYU def. No. {esc(l.get("seed", ""))} {esc(l.get("team", ""))}</span></div></div>')
        else:
            parts.append(f'<div class="cf-ban"><div><small>{esc(last.get("label", ""))} &middot; {esc(last.get("when", ""))}</small>'
                         f'<b>{esc(w.get("team", ""))} {esc(w.get("score", ""))}, BYU {esc(l.get("score", ""))}</b></div></div>')
    if next_ and alive:
        opp = [side(next_, k) for k in "ab"]
        o = next((t for t, _ in opp if t and not is_byu(t)), None)
        oph = next((ph for t, ph in opp if not t), "")
        o_s = f'vs No. {esc(o.get("seed"))} {esc(o.get("team"))}' if o else f'vs {esc(oph or "TBD")}'
        parts.append(f'<div class="cf-ban next"><div><small>Next for BYU &middot; {esc(next_.get("label", ""))}</small>'
                     f'<b>{o_s}</b><span class="cf-opp">{esc(next_.get("when", ""))} &middot; {esc(next_.get("time", ""))}'
                     f'{" &middot; " + esc(next_["tv"]) if next_.get("tv") else ""}{" &middot; " + esc(next_["venue"]) if next_.get("venue") else ""}</span></div></div>')
    if not alive:
        parts.append('<div class="cf-ban next"><div><small>Season complete</small><b>Go Cougs!</b></div></div>')
    seeds = "".join(f'<span class="cf-seed{" byu" if s.get("team") == "BYU" else ""}"><i>{esc(s.get("seed"))}</i>{esc(s.get("team"))}</span>'
                    for s in c.get("seeds") or [])
    banner = (f'<div class="cf-top"><div class="cf-title">{CFP_LOGO_SVG}<div class="cf-tt"><b>{esc(c.get("title", "College Football Playoff"))}</b>'
              f'<span>{esc(c.get("season", ""))} bracket</span></div></div>{"".join(parts)}</div>')
    feeds = {g["id"]: [g[k]["from"] for k in "ab" if (g.get(k) or {}).get("from")] for g in c.get("games") or []}
    feeds_attr = esc(json.dumps(feeds, separators=(",", ":")))
    main = (f'<div class="cf-main">{banner}<div class="cf-br" data-feeds="{feeds_attr}"><svg class="cf-links" aria-hidden="true"></svg>{"".join(cols)}</div>'
            f'<div class="cf-seeds"><small>Seeds</small>{seeds}</div></div>')
    if bb_html:
        return f'<div class="bp-body cfp with-bb">{main}<aside class="cf-side">{bb_html}</aside></div>'
    return f'<div class="bp-body cfp">{main}</div>'


CFP_CSS = """
#byupop .bp-body.cfp{display:flex;flex-direction:column;gap:1.3vmin;padding:1.5vmin 2vmin 1.2vmin;font-size:clamp(13px,1.75vmin,22px)}
#byupop .cf-top{display:flex;align-items:stretch;gap:1.2vmin}
#byupop .cf-title{display:flex;flex-direction:row;align-items:center;gap:.55em;padding-right:.6vmin;min-width:0}
#byupop .cf-tt{display:flex;flex-direction:column;justify-content:center;min-width:0}
#byupop .cf-logo{flex:none;width:2.7em;height:2.7em;display:block}
#byupop .cf-title b{font-size:1.35em;font-weight:900;color:#002E5D;line-height:1.1}
#byupop .cf-tt span{color:#5A6B85;font-weight:700;font-size:.85em}
#byupop .cf-ban{flex:1 1 0;display:flex;align-items:center;gap:.8em;border-radius:1.2vmin;padding:.55em .9em;background:#F1F5FA;border:.2vmin solid #D6E0EC;min-width:0}
#byupop .cf-ban>div{display:flex;flex-direction:column;min-width:0}
#byupop .cf-ban small{font-size:.68em;font-weight:800;letter-spacing:.08em;text-transform:uppercase;opacity:.85}
#byupop .cf-ban b{font-size:1.25em;font-weight:900;line-height:1.15}
#byupop .cf-ban .cf-opp{font-size:.82em;font-weight:700;opacity:.92}
#byupop .cf-ban.win{background:#002E5D;color:#fff;border-color:#002E5D}
#byupop .cf-ban.next{background:#EAF2FC;border-color:#0062B8;color:#002E5D}
#byupop .cf-chk{flex:none;width:1.9em;height:1.9em;border-radius:50%;background:#fff;color:#002E5D;display:flex;align-items:center;justify-content:center;font-weight:900;font-size:1.15em}
#byupop .cf-br{position:relative;display:grid;grid-template-columns:1.08fr 1.18fr 1.02fr .98fr;gap:4.2vmin}
#byupop .cf-col{position:relative;z-index:1;display:flex;flex-direction:column;min-width:0}
#byupop .cf-rh{font-size:.72em;font-weight:900;letter-spacing:.1em;text-transform:uppercase;color:#0062B8;text-align:center;padding-bottom:.35em;border-bottom:.3vmin solid #0062B8;margin-bottom:.6vmin}
#byupop .cf-gs{flex:1;display:flex;flex-direction:column;justify-content:space-around;gap:.7vmin}
#byupop .cf-g{position:relative;background:#fff;border:.2vmin solid #D6E0EC;border-radius:1vmin;overflow:visible;box-shadow:0 .2vmin .6vmin rgba(0,46,93,.06)}
#byupop .cf-g.path{border-color:#0062B8;border-width:.3vmin;background:#F5F9FE}
#byupop .cf-g.byuwin{border-color:#002E5D;background:#EAF2FC}
#byupop .cf-m{display:flex;align-items:baseline;gap:.45em;padding:.25em .6em;background:#F1F5FA;font-size:.7em;color:#3A4A63;border-radius:.8vmin .8vmin 0 0}
#byupop .cf-g.path .cf-m{background:#DCE9F8}
#byupop .cf-b{font-weight:900;color:#002E5D;white-space:nowrap}
#byupop .cf-d{margin-left:auto;white-space:nowrap;font-weight:700}
#byupop .cf-tag{font-weight:900;font-size:.9em;border-radius:.4em;padding:0 .4em;background:#D6E0EC;color:#002E5D}
#byupop .cf-tag.live{background:#9A2B2B;color:#fff}
#byupop .cf-t{display:flex;align-items:center;gap:.5em;padding:.22em .6em;font-weight:700;border-top:1px solid #E8EEF5}
#byupop .cf-s{flex:none;width:1.5em;text-align:center;font-size:.78em;font-weight:900;color:#5A6B85;background:#EEF2F7;border-radius:.35em}
#byupop .cf-n{flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#byupop .cf-p{font-weight:900;min-width:1.3em;text-align:right}
#byupop .cf-w{color:#0B7A3B;font-weight:900}
#byupop .cf-t.won{font-weight:900;color:#0B1F3A}
#byupop .cf-t.lost{color:#7A879B;font-weight:600}
#byupop .cf-t.byu{background:#002E5D;color:#fff;font-weight:900}
#byupop .cf-t.byu .cf-s{background:#fff;color:#002E5D}
#byupop .cf-t.byu .cf-w{color:#FFD34D}
#byupop .cf-t.tbd .cf-n{color:#7A879B;font-weight:600;font-style:italic;font-size:.86em}
#byupop .cf-seeds{display:flex;flex-wrap:wrap;align-items:center;gap:.4em;font-size:.72em}
#byupop .cf-seeds small{font-weight:900;letter-spacing:.08em;text-transform:uppercase;color:#5A6B85;margin-right:.2em}
#byupop .cf-seed{display:inline-flex;align-items:center;gap:.3em;background:#F1F5FA;border-radius:1em;padding:.08em .6em .08em .15em;font-weight:700;color:#3A4A63}
#byupop .cf-seed i{font-style:normal;font-weight:900;background:#D6E0EC;color:#002E5D;border-radius:1em;min-width:1.6em;text-align:center}
#byupop .cf-seed.byu{background:#002E5D;color:#fff}
#byupop .cf-seed.byu i{background:#fff;color:#002E5D}
#byupop .cf-links{position:absolute;inset:0;width:100%;height:100%;z-index:0;pointer-events:none;overflow:visible}
#byupop .cf-links .lk{fill:none;stroke:#8FA4C0;stroke-width:3;stroke-linejoin:round}
#byupop .cf-links .lk.byu{stroke:#0062B8;stroke-width:4}
#byupop.cfp-on .bp-card{width:min(96vw,1680px);font-size:clamp(16px,1.55vmin,30px)}
#byupop .bp-body.cfp{font-size:1em}
#byupop .cf-m{flex-wrap:wrap;row-gap:0}
#byupop .cf-final .cf-g{border-width:.3vmin}

/* CFP mode keeps the BYU Men's Basketball column beside the bracket */
#byupop .bp-body.cfp.with-bb{display:grid;grid-template-columns:minmax(0,1fr) minmax(230px,23.5%);gap:1.6vmin;align-items:stretch}
#byupop .cf-main{display:flex;flex-direction:column;gap:1.3vmin;min-width:0}
#byupop .cf-side{min-width:0;border-left:.25vmin solid #D6E0EC;padding-left:1.6vmin;font-size:.86em}
#byupop .cf-side .bp-list li{padding:.28em 0}
#byupop .with-bb .cf-br{gap:2.6vmin}
#byupop .with-bb .cf-title b{font-size:1.2em}
#byupop .with-bb .cf-m{gap:.3em .45em}
#byupop .with-bb .cf-final .cf-m .cf-b{flex-basis:100%}
#byupop .cf-t.tbd .cf-n{white-space:normal;overflow:visible;text-overflow:clip;line-height:1.12}
@media (orientation:portrait){#byupop .bp-body.cfp.with-bb{grid-template-columns:1fr}#byupop .cf-side{border-left:0;border-top:.25vmin solid #D6E0EC;padding-left:0;padding-top:1vmin}}
@media (orientation:portrait){#byupop .cf-links{display:none}#byupop .cf-br{grid-template-columns:1fr 1fr}#byupop .cf-g::after{display:none}#byupop .cf-top{flex-wrap:wrap}}
"""


CFP_LINKS_JS = '''<script>(function(){
  var br=document.querySelector('#byupop .cf-br'); if(!br) return;
  var svg=br.querySelector('.cf-links'), feeds={}; try{feeds=JSON.parse(br.getAttribute('data-feeds')||'{}');}catch(e){}
  var NS='http://www.w3.org/2000/svg';
  function draw(){
    if(!br.offsetWidth) return;
    while(svg.firstChild) svg.removeChild(svg.firstChild);
    if(getComputedStyle(svg).display==='none') return;
    var R=br.getBoundingClientRect(), els={};
    svg.setAttribute('viewBox','0 0 '+R.width+' '+R.height); svg.setAttribute('width',R.width); svg.setAttribute('height',R.height);
    br.querySelectorAll('.cf-g[data-g]').forEach(function(e){els[e.getAttribute('data-g')]=e;});
    Object.keys(feeds).forEach(function(to){
      var t=els[to]; if(!t) return;
      var tb=t.getBoundingClientRect(), tx=tb.left-R.left, ty=tb.top-R.top+tb.height/2;
      feeds[to].forEach(function(f){
        var s=els[f]; if(!s) return;
        var sb=s.getBoundingClientRect(), sx=sb.right-R.left, sy=sb.top-R.top+sb.height/2, mx=(sx+tx)/2;
        var path=document.createElementNS(NS,'path');
        path.setAttribute('d','M'+sx+' '+sy+'H'+mx+'V'+ty+'H'+tx);
        var byu=s.classList.contains('path')&&t.classList.contains('path');
        path.setAttribute('class', byu?'lk byu':'lk');
        svg.appendChild(path);
      });
    });
  }
  window.cfpDrawLinks=draw;
  var pop=document.getElementById('byupop');
  if(pop && window.MutationObserver){ new MutationObserver(draw).observe(pop,{attributes:true,attributeFilter:['class']}); }
  window.addEventListener('resize',draw); setTimeout(draw,50); setTimeout(draw,600);
})();</script>'''


def render_byu_pop(data: dict, now: dt.datetime) -> str:
    byu = (data.get("sports") or {}).get("byu") or {}
    games = byu.get("games") or []
    cfp = load_cfp_bracket()
    if not games and not cfp:
        return ""
    today = now.astimezone(ZoneInfo("America/Denver")).date()
    summ = byu.get("summary") or {}

    def when(g):
        dd = d(g["date"])
        return f'{DOW[dd.weekday()][:3]} {dd:%b} {dd.day} · {fmt_time(g.get("start")) + " MT" if g.get("start") else "TBA"}'

    def opp(g):
        return ("vs " if g.get("home_away") == "home" else "at " if g.get("home_away") == "away" else "vs ") + byu_opp(g)

    def ha(g):
        return {"home": "Home", "away": "Away", "neutral": "Neutral"}.get(g.get("home_away"), "")

    def played(g):
        # Finals only; a leftover score on a future/scheduled game is ignored.
        try:
            import fetch_byu
            if fetch_byu.espn_says_final(g) is True:
                return True
            if fetch_byu.espn_says_final(g) is False or fetch_byu.game_is_future(g, now):
                return False
            return bool(g.get("result"))
        except Exception:
            return bool(g.get("result")) and g.get("date", "") <= today.isoformat()

    def upcoming(g):
        if played(g):
            return False
        try:
            import fetch_byu
            return fetch_byu.game_is_future(g, now)
        except Exception:
            return d(g["date"]) >= today

    cols = []
    for sp, name in (("football", "Football"), ("mbb", "Men's Basketball")):
        gs = [g for g in games if g.get("sport") == sp]
        past = [g for g in gs if played(g)][-3:][::-1]
        nxt = [g for g in gs if upcoming(g)][:4]
        s = summ.get(sp) or {}
        chips = [f'<span class="bp-chip">#{int(p["rank"])} {esc(p["poll"])}</span>' for p in byu_live_polls(s, gs, today)]
        facts = []
        if s.get("record"):
            facts.append(f'<b>{esc(s["record"])}</b>')
        if s.get("conf_record"):
            facts.append(f'{esc(s["conf_record"])} conf')
        if s.get("standing"):
            facts.append(esc(s["standing"]))
        if not s.get("record") and sp == "mbb" and not past:
            facts.append("Season opens soon")
        rows_p = "".join(
            f'<li><span class="bp-r {"w" if g["result"].startswith("W") else "l"}">{esc(g["result"])}</span>'
            f'<span class="bp-o">{esc(opp(g))}{" <i>Exh.</i>" if g.get("note") == "Exhibition" else ""}</span>'
            f'<span class="bp-d">{esc(DOW[d(g["date"]).weekday()][:3])} {d(g["date"]):%b} {d(g["date"]).day}</span></li>' for g in past)
        rows_n = "".join(
            f'<li><span class="bp-o">{esc(opp(g))}{" <i>Exh.</i>" if g.get("note") == "Exhibition" else ""}</span>'
            f'<span class="bp-d">{esc(when(g))}</span>'
            f'<span class="bp-m">{esc(ha(g))}{" · " + esc(g["tv"]) if g.get("tv") else ""}</span></li>' for g in nxt)
        cols.append(f'<section class="bp-col"><h3>{name}</h3>'
                    f'<div class="bp-facts">{" · ".join(facts)}</div>'
                    + (f'<div class="bp-chips">{"".join(chips)}</div>' if chips else "")
                    + (f'<h4>Recent</h4><ul class="bp-list">{rows_p}</ul>' if rows_p else "")
                    + (f'<h4>Up next</h4><ul class="bp-list nx">{rows_n}</ul>' if rows_n else "")
                    + '</section>')
    upd = (cfp.get("updated") if cfp else None) or byu.get("updated")
    upd_s = ""
    if upd:
        u = dt.datetime.fromisoformat(upd).astimezone(ZoneInfo("America/Denver"))
        upd_s = f'Updated {u:%b} {u.day}, {u.year}'
    song = byu.get("fight_song") or {}
    # cloudflare_only: the MP3 is gitignored and only uploaded by deploy_cloudflare.sh, which fills data-song from
    # data-song-cf in its staging copy; GitHub Pages gets data-song="" (30 s auto-close, no audio).
    src = "" if song.get("cloudflare_only") else (song.get("src") or "")
    cf_src = song.get("src") or "" if song.get("cloudflare_only") else ""
    return f'''<style>
#byupop{{position:fixed;inset:0;z-index:30;display:none;align-items:center;justify-content:center;padding:2.5vmin;background:rgba(0,20,45,.55)}}
#byupop.on{{display:flex}}
#byupop .bp-card{{position:relative;width:min(96vw,1240px);max-height:94vh;overflow:auto;background:#fff;border-radius:2vmin;box-shadow:0 1.5vmin 6vmin rgba(0,0,0,.4);
  font-family:inherit;color:#0B1F3A;font-size:clamp(16px,2.05vmin,26px);line-height:1.3;border-top:1.1vmin solid #0062B8}}
#byupop .bp-hd{{display:flex;align-items:center;gap:1.6vmin;background:#002E5D;color:#fff;padding:1.6vmin 2.4vmin;padding-right:9vmin}}
#byupop .bp-hd svg{{width:4.6vmin;height:4.6vmin;min-width:28px;min-height:28px;flex:none}}
#byupop .bp-hd b{{font-size:1.55em;font-weight:900;letter-spacing:.02em}}
#byupop .bp-hd span{{opacity:.85;font-size:.9em;margin-left:auto;white-space:nowrap}}
#byupop .bp-x{{position:absolute;top:.6vmin;right:.8vmin;width:max(48px,7vmin);height:max(48px,7vmin);border:0;border-radius:50%;background:#0062B8;color:#fff;
  font-size:max(26px,4vmin);line-height:1;cursor:pointer;display:flex;align-items:center;justify-content:center}}
#byupop .bp-body{{display:grid;grid-template-columns:1fr 1fr;gap:2.4vmin;padding:2vmin 2.4vmin 1.2vmin}}
#byupop .bp-col{{min-width:0}}
#byupop h3{{margin:0 0 .3em;font-size:1.3em;color:#002E5D;border-bottom:.35vmin solid #0062B8;padding-bottom:.2em}}
#byupop h4{{margin:.6em 0 .2em;font-size:max(12px,.8em);text-transform:uppercase;letter-spacing:.08em;color:#0062B8}}
#byupop .bp-facts{{font-size:1.05em}}
#byupop .bp-facts b{{font-size:1.25em;color:#002E5D}}
#byupop .bp-chips{{display:flex;flex-wrap:wrap;gap:.4em;margin-top:.4em}}
#byupop .bp-chip{{background:#002E5D;color:#fff;border-radius:1em;padding:.15em .7em;font-weight:800;font-size:.9em}}
#byupop .bp-list{{list-style:none;margin:0;padding:0}}
#byupop .bp-list li{{display:flex;flex-wrap:wrap;align-items:baseline;gap:0 .6em;padding:.32em 0;border-bottom:1px solid #E3EAF3}}
#byupop .bp-o{{font-weight:700;flex:1 1 auto;min-width:0}}
#byupop .bp-o i{{font-style:normal;font-weight:600;font-size:max(12px,.75em);color:#5A6B85}}
#byupop .bp-d{{color:#3A4A63;white-space:nowrap}}
#byupop .nx .bp-d{{flex-basis:100%;order:3;font-size:.92em}}
#byupop .bp-m{{color:#0062B8;font-weight:700;font-size:.9em;white-space:nowrap}}
#byupop .bp-r{{font-weight:900;min-width:4.6em}}
#byupop .bp-r.w{{color:#0062B8}} #byupop .bp-r.l{{color:#9A2B2B}}
#byupop .bp-ft{{padding:.6vmin 2.4vmin 1.6vmin;color:#5A6B85;font-size:.8em;display:flex;justify-content:space-between;gap:1em}}
@media (orientation:portrait){{#byupop .bp-card{{font-size:clamp(14px,2.6vmin,30px)}}#byupop .bp-body{{grid-template-columns:1fr}}}}
@media (max-height:620px) and (orientation:landscape){{#byupop .bp-card{{font-size:15px}}#byupop .nx li:nth-child(4){{display:none}}#byupop .bp-list li{{padding:.2em 0}}#byupop .bp-hd{{padding-top:1vmin;padding-bottom:1vmin}}}}
body.byupop-on #cougs{{z-index:40}}
</style>
<style>{CFP_CSS}</style>
<div id="byupop"{' class="cfp-on"' if cfp else ''} aria-hidden="true" data-song="{esc(src)}" data-song-cf="{esc(cf_src)}"><div class="bp-card" role="dialog" aria-label="BYU Cougars">
<button class="bp-x" id="bpx" type="button" aria-label="Close">&times;</button>
<div class="bp-hd"><svg viewBox="0 0 32 32" aria-hidden="true"><path fill="#fff" d="M2 4h12v4.2h-2.6L16 15.6l4.6-7.4H18V4h12v4.2h-2.2L19.6 20v4h3v4H9.4v-4h3v-4L4.2 8.2H2z"/></svg><b>BYU Cougars</b><span>Go Cougs!</span></div>
{render_cfp_bracket(cfp, cols[1] if len(cols) > 1 else "") if cfp else '<div class="bp-body">' + "".join(cols) + '</div>'}
<div class="bp-ft"><span>{esc(upd_s)}</span><span>{esc(song.get("credit") or "")}</span></div>
</div></div>
{CFP_LINKS_JS if cfp else ''}<script>(function(){{
  var pop=document.getElementById('byupop'),y=document.getElementById('yegg');if(!pop||!y)return;
  var t=0,au=null,src=pop.getAttribute('data-song');
  // Root-relative (/assets/...) so the MP3 resolves the same from /landscape, /landscape/ or /landscape/index.html.
  function songUrl(s){{try{{return new URL(s,location.href).pathname;}}catch(e){{return s;}}}}
  // Setting currentTime before the media has loaded throws InvalidStateError on some mobile browsers; skip it until then.
  function rewind(a){{try{{if(a.readyState>0)a.currentTime=0;}}catch(e){{}}}}
  function close(){{pop.classList.remove('on');document.body.classList.remove('byupop-on');pop.setAttribute('aria-hidden','true');clearTimeout(t);
    if(au){{try{{au.pause();}}catch(e){{}}rewind(au);}}}}
  function arm(ms){{clearTimeout(t);t=setTimeout(close,ms);}}
  function open(){{pop.classList.add('on');document.body.classList.add('byupop-on');pop.setAttribute('aria-hidden','false');pop.querySelector('.bp-card').scrollTop=0;arm(30000);
    if(src){{try{{if(!au){{au=new Audio(songUrl(src));au.preload='auto';}}rewind(au);
      au.onloadedmetadata=function(){{if(!au.paused&&isFinite(au.duration)&&au.duration>3)arm(au.duration*1000+1500);}};
      au.onended=function(){{arm(1500);}};au.onerror=function(){{arm(30000);}};
      var p=au.play();if(p&&p.then)p.then(function(){{if(isFinite(au.duration)&&au.duration>3)arm((au.duration-au.currentTime)*1000+1500);}},function(){{arm(30000);}});
    }}catch(e){{arm(30000);}}}}}}
  y.addEventListener('click',function(){{if(!pop.classList.contains('on'))open();}});
  document.getElementById('bpx').addEventListener('click',function(e){{e.stopPropagation();close();}});
  pop.addEventListener('click',function(e){{e.stopPropagation();if(e.target===pop)close();}});
  pop.addEventListener('pointerdown',function(e){{e.stopPropagation();}});
}})();</script>
'''


def build_v3(data: dict, now: dt.datetime, week_start: dt.date | None = None, template: str = "template_v3.html", features=True, themes=None) -> str:
    m = Model(data, now, week_start)
    meta = m.meta
    last = meta.get("last_updated") or now.isoformat(timespec="seconds")
    last_dt = dt.datetime.fromisoformat(last).astimezone(ZoneInfo(meta.get("timezone", "America/Denver")))
    last_label = f"{DOW[last_dt.weekday()]} {last_dt:%b} {last_dt.day} \u00b7 {fmt_time(last_dt.strftime('%H:%M'))}"
    yacts = youth_activities(m)
    tpl = (HERE / template).read_text()
    i, j = tpl.index("<style>"), tpl.index("</style>")
    tpl = tpl[:i] + rem_to_var(tpl[i:j]) + tpl[j:]
    repl = {
        "TITLE": esc(f'{meta.get("family_name", "Family")} \u00b7 Dashboard'),
        "FAMILY": esc(meta.get("family_name", "Family")),
        "MOTTO": (f'<div class="motto">{esc(meta.get("motto"))}</div>' if meta.get("motto") else ""),
        "TZ": esc(meta.get("timezone", "America/Denver")),
        "LAST_ISO": esc(last_dt.isoformat()),
        "LAST_LABEL": esc(last_label),
        "STALE_DAYS": esc(meta.get("stale_after_days", 8)),
        "WEEK_START": m.week_start.isoformat(),
        "BUILD_DATE": m.today.isoformat(),
        "SPRITE": V3_SPRITE.read_text().strip(),
        "KIDS": render_v3_kids(m),
        "PARENTS": render_v3_parents(m),
        "SPIRIT": (render_land_spirit(m) if template == "template_landscape.html" else render_v3_spirit(m)),
        "TILES": "".join(v3_tile(m, day, yacts) for day in m.days()),
        "BYU_TODAY": render_v3_byu_line(m),
        "GRADES": render_v3_grades(m),
        "ADVENTURES": render_v3_adventures(m),
        "MEALS": render_meals(data, m.today),
        "ROTATE_SECONDS": esc(meta.get("v3_rotate_seconds", meta.get("v2_rotate_seconds", 30))),
    }
    out = tpl
    for k, v in repl.items():
        out = out.replace("{{" + k + "}}", str(v))
    if template == "template_landscape.html" and data.get("chores"):   # chores panel (mockup A), live landscape only
        import build_chores_mockups as _chores
        out = out.replace("</body>", _chores.block(data, "a", live=True) + "</body>", 1)
    if template == "template_landscape.html":   # meal planner v1 (live landscape only)
        import build_meals as _meals
        out = out.replace("</body>", _meals.block(data) + "</body>", 1)
    if template == "template_landscape.html":   # CFM / FSY study popups (live landscape only)
        import build_study as _study
        out = out.replace("</body>", _study.block(data) + "</body>", 1)
    if template == "template_landscape.html" and features:   # weather (p1+p2), trivia/joke (p2), gratitude board (p3)
        import build_features as _feat
        _fun = json.loads((HERE / "data" / "daily_fun.json").read_text())
        out = _feat.transform(out, _fun, prod=True)
    import build_theme as _theme
    if template in ("template_v3.html", "template_landscape.html") and (_theme.LIVE if themes is None else themes):
        out = _theme.apply(out)   # monthly colour theme, picked in the browser (off until Matt approves the 12 previews)
    if 'id="yegg"' in out:
        out = out.replace("</body>", render_byu_pop(data, now) + "</body>", 1)
    # page version = hash of everything else on the page; the iPad compares it with the published copy and reloads
    out = out.replace("{{VERSION}}", hashlib.sha256(out.encode()).hexdigest()[:12])
    left = re.findall(r"\{\{[A-Z_0-9]+\}\}", out)
    if left:
        raise SystemExit(f"unfilled v3 template slots: {left}")
    return out


def private_leaks(text: str) -> list[str]:
    """Hide-list terms (data/private_hide.txt) that appear in rendered output -- must be empty before publishing."""
    hp = HERE / "data" / "private_hide.txt"
    if not hp.exists():
        return []
    terms = [l.strip().lower() for l in hp.read_text().splitlines() if l.strip() and not l.startswith("#")]
    import html as _html
    low = text.lower() + "\n" + _html.unescape(text).lower()
    return [t for t in terms if t in low]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", default=str(HERE / "data" / "dashboard.json"))
    ap.add_argument("--out", "--out-v3", dest="out", default=str(HERE / "v3" / "index.html"),
                    help="where to write the v3 dashboard")
    ap.add_argument("--no-stamp", action="store_true", help="don't update meta.last_updated")
    ap.add_argument("--now", help="override build time (ISO) for testing")
    ap.add_argument("--week-start", help="Sunday (YYYY-MM-DD) that starts the calendar week; default: upcoming Sunday")
    ap.add_argument("--no-landscape", action="store_true", help="skip landscape/ (the wall-display page)")
    ap.add_argument("--skip-byu-refresh", action="store_true",
                    help="don't call fetch_byu.refresh (default: refresh unless --now is set)")
    args = ap.parse_args()

    path = Path(args.json)
    # Pick up midweek basketball finals, Sunday AP/Coaches, and Tuesday CFP ranks. Fail soft: a network
    # error keeps the last good sports.byu data and the page is still built. Skipped for --now so a
    # historical/test build is not overwritten with live scores.
    if not args.skip_byu_refresh and not args.now:
        try:
            import fetch_byu
            rc = fetch_byu.refresh(path)
            if rc:
                print(f"[build] fetch_byu exited {rc}; building with best available BYU data", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[build] BYU refresh failed ({e}); using existing sports.byu data", file=sys.stderr)
    data = json.loads(path.read_text())
    tz = ZoneInfo(data.get("meta", {}).get("timezone", "America/Denver"))
    now = dt.datetime.fromisoformat(args.now).astimezone(tz) if args.now else dt.datetime.now(tz)
    # Fail soft: a result on a future game (or one ESPN has not marked final) is dropped so the
    # popup never lists the next game as already played. The page still builds; we do not revert
    # the whole sports.byu blob because a previous file may be the source of the bad score.
    try:
        import fetch_byu
        dropped = fetch_byu.drop_invalid_results(((data.get("sports") or {}).get("byu") or {}).get("games") or [], now)
        if dropped:
            print("[build] BYU sanity: dropped result(s) on future/non-final games: "
                  + ", ".join(f"{x.get('sport')} {x.get('date')} {x.get('opponent')} {x.get('result')} ({x.get('_drop_reason')})"
                              for x in dropped), file=sys.stderr)
    except Exception as e:  # noqa: BLE001
        print(f"[build] BYU sanity check failed ({e}); continuing", file=sys.stderr)
    if args.week_start:
        week_start = dt.date.fromisoformat(args.week_start)
        if week_start.weekday() != 6:
            print(f"[build] WARNING: --week-start {week_start} is not a Sunday", file=sys.stderr)
    else:
        week_start = upcoming_sunday(now.date())
    data.setdefault("meta", {})["week_start"] = week_start.isoformat()
    try:
        tw = pick_adventures(data, week_start)
        print(f"[build] adventures {week_start}: " + " | ".join(f"{k}={(tw or {}).get(k, {}).get('Name')}" for k in ADV_LISTS))
    except Exception as e:  # fail soft: keep last week's strip rather than breaking the build
        print(f"[build] WARNING: adventure picker failed: {e}", file=sys.stderr)
    if not args.no_stamp:
        data["meta"]["last_updated"] = now.isoformat(timespec="seconds")
    # always persist (week_start may change even with --no-stamp)
    if path:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        tmp.replace(path)
    out3 = Path(args.out)
    data_pristine = copy.deepcopy(data)
    html3 = build_v3(data, now, week_start)
    leaks = private_leaks(html3)
    if leaks:
        print(f"[build] ERROR: v3 output mentions hidden terms {leaks}; not writing {out3}", file=sys.stderr)
        return 3
    # landscape mockups (1920x1080): same data, same hide-leak check; only written when --out is the default v3 path
    land = []
    if not args.no_landscape:
        # landscape/ is the final wall-display page; landscape-a/ and landscape-b/ are static redirects to it (not rebuilt)
        for name, tpl in (("", "template_landscape.html"),):
            if not (HERE / tpl).exists():
                continue
            h = build_v3(copy.deepcopy(data_pristine), now, week_start, template=tpl)
            lk = private_leaks(h)
            if lk:
                print(f"[build] ERROR: landscape{'-' + name if name else ''} output mentions hidden terms {lk}; not writing", file=sys.stderr)
                return 3
            land.append((HERE / ("landscape-" + name if name else "landscape") / "index.html", h))
    out3.parent.mkdir(parents=True, exist_ok=True)
    out3.write_text(html3)
    print(f"[build] wrote {out3} (last_updated {data['meta'].get('last_updated')})")
    for o, h in land:
        o.parent.mkdir(parents=True, exist_ok=True)
        o.write_text(h)
        print(f"[build] wrote {o}")
        ver = re.search(r'<body[^>]* data-ver="([0-9a-f]{12})"', h)
        if ver:   # tiny file the wall page polls every 10 min instead of re-downloading the whole page
            (o.parent / "ver.txt").write_text(ver.group(1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
