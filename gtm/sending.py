"""When and how fast a campaign sends: spacing between emails, a sending window that suits where its
leads are, and daily volume planned from each inbox's real limit in Instantly.

* Spacing: each inbox waits EMAIL_GAP_MIN minutes plus up to RANDOM_WAIT_MAX random minutes between
  two emails (9-15 minutes), so sending looks like a person working through their inbox.
* Window: each lead's location gives its time zone. The window is the stretch of the day that falls in
  working hours for the most leads; leads outside it are reported, never silently mistimed.
* Volume: Instantly caps each inbox per day across all campaigns. A campaign takes its fair share of
  each inbox (the cap split between the live campaigns that use it), never more than the Guardian
  allows, and the window is kept long enough for an inbox's whole day at the spacing above.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

EMAIL_GAP_MIN = 9          # minutes an inbox waits between two emails, at least
RANDOM_WAIT_MAX = 6        # extra random minutes on top: 9-15 minutes in all
AVG_GAP_MIN = EMAIL_GAP_MIN + RANDOM_WAIT_MAX / 2
MIN_WINDOW_MIN = 120       # never squeeze sending into less than two hours
GAP_SETTINGS = {"email_gap": EMAIL_GAP_MIN, "random_wait_max": RANDOM_WAIT_MAX}

# --------------------------------------------------------------------------- location -> time zone
_US_STATES = {
    "America/New_York": "connecticut ct delaware de district of columbia dc florida fl georgia ga maine me "
                        "maryland md massachusetts ma michigan mi new hampshire nh new jersey nj new york ny "
                        "north carolina nc ohio oh pennsylvania pa rhode island ri south carolina sc vermont vt "
                        "virginia va west virginia wv indiana in kentucky ky",
    "America/Chicago": "alabama al arkansas ar illinois il iowa ia kansas ks louisiana la minnesota mn "
                       "mississippi ms missouri mo nebraska ne north dakota nd oklahoma ok south dakota sd "
                       "tennessee tn texas tx wisconsin wi",
    "America/Denver": "colorado co idaho id montana mt new mexico nm utah ut wyoming wy",
    "America/Phoenix": "arizona az",
    "America/Los_Angeles": "california ca nevada nv oregon or washington wa",
    "America/Anchorage": "alaska ak",
    "Pacific/Honolulu": "hawaii hi",
}
_STATE_NAMES = ["district of columbia", "new hampshire", "new jersey", "new york", "north carolina",
                "rhode island", "south carolina", "west virginia", "north dakota", "south dakota",
                "new mexico"]


def _states() -> dict[str, str]:
    out: dict[str, str] = {}
    for tz, text in _US_STATES.items():
        for name in _STATE_NAMES:                      # two-word names first, so "new york" stays whole
            if f" {name} " in f" {text} ":
                out[name] = tz
                text = f" {text} ".replace(f" {name} ", " ")
        for word in text.split():
            out[word] = tz
    return out


US_STATE_TZ = _states()

CA_PROVINCES = {"ontario": "America/Toronto", "on": "America/Toronto", "quebec": "America/Toronto",
                "québec": "America/Toronto", "qc": "America/Toronto", "british columbia": "America/Vancouver",
                "bc": "America/Vancouver", "alberta": "America/Edmonton", "ab": "America/Edmonton",
                "manitoba": "America/Winnipeg", "mb": "America/Winnipeg", "saskatchewan": "America/Regina",
                "sk": "America/Regina", "nova scotia": "America/Halifax", "ns": "America/Halifax",
                "new brunswick": "America/Halifax", "nb": "America/Halifax",
                "newfoundland and labrador": "America/St_Johns"}
AU_STATES = {"new south wales": "Australia/Sydney", "nsw": "Australia/Sydney", "victoria": "Australia/Sydney",
             "vic": "Australia/Sydney", "australian capital territory": "Australia/Sydney",
             "queensland": "Australia/Brisbane", "qld": "Australia/Brisbane",
             "western australia": "Australia/Perth", "wa": "Australia/Perth",
             "south australia": "Australia/Adelaide", "sa": "Australia/Adelaide",
             "northern territory": "Australia/Darwin", "tasmania": "Australia/Sydney"}

# Cities and metro areas, for locations that name no state ("Greater Boston", "San Francisco Bay Area").
CITY_TZ = {
    **dict.fromkeys(["new york", "new york city", "nyc", "boston", "philadelphia", "washington", "washington dc",
                     "washington dc-baltimore", "baltimore", "atlanta", "miami", "miami-fort lauderdale",
                     "orlando", "tampa", "tampa bay", "charlotte", "raleigh", "raleigh-durham",
                     "raleigh-durham-chapel hill", "pittsburgh", "cleveland", "columbus", "cincinnati",
                     "detroit", "grand rapids", "indianapolis", "buffalo", "hartford", "providence",
                     "richmond", "jacksonville", "toronto", "montreal", "ottawa"], "America/New_York"),
    **dict.fromkeys(["chicago", "dallas", "dallas-fort worth", "houston", "austin", "san antonio",
                     "minneapolis", "minneapolis-st. paul", "st. louis", "kansas city", "nashville",
                     "new orleans", "milwaukee", "memphis", "oklahoma city", "omaha", "winnipeg"],
                    "America/Chicago"),
    **dict.fromkeys(["denver", "boulder", "salt lake city", "albuquerque", "boise", "calgary", "edmonton"],
                    "America/Denver"),
    **dict.fromkeys(["phoenix", "tucson", "scottsdale"], "America/Phoenix"),
    **dict.fromkeys(["san francisco", "san francisco bay", "silicon valley", "san jose", "oakland",
                     "los angeles", "san diego", "sacramento", "seattle", "portland", "las vegas",
                     "orange county", "vancouver"], "America/Los_Angeles"),
    **dict.fromkeys(["london", "manchester", "birmingham", "leeds", "glasgow", "edinburgh", "bristol",
                     "liverpool", "cardiff", "belfast"], "Europe/London"),
    "dublin": "Europe/Dublin", "sydney": "Australia/Sydney", "melbourne": "Australia/Sydney",
    "brisbane": "Australia/Brisbane", "perth": "Australia/Perth", "singapore": "Asia/Singapore",
    "dubai": "Asia/Dubai", "bangalore": "Asia/Kolkata", "bengaluru": "Asia/Kolkata", "mumbai": "Asia/Kolkata",
}

COUNTRY_TZ = {
    **dict.fromkeys(["united kingdom", "uk", "great britain", "england", "scotland", "wales",
                     "northern ireland"], "Europe/London"),
    "ireland": "Europe/Dublin", "portugal": "Europe/Lisbon",
    **dict.fromkeys(["germany", "france", "netherlands", "the netherlands", "belgium", "spain", "italy",
                     "switzerland", "austria", "sweden", "norway", "denmark", "poland", "czechia",
                     "czech republic", "hungary", "luxembourg", "croatia", "serbia", "slovakia", "slovenia"],
                    "Europe/Berlin"),
    **dict.fromkeys(["finland", "greece", "romania", "bulgaria", "estonia", "latvia", "lithuania", "ukraine",
                     "cyprus"], "Europe/Helsinki"),
    "turkey": "Europe/Istanbul", "türkiye": "Europe/Istanbul", "israel": "Asia/Jerusalem",
    "united arab emirates": "Asia/Dubai", "uae": "Asia/Dubai", "saudi arabia": "Asia/Riyadh",
    "qatar": "Asia/Riyadh", "india": "Asia/Kolkata", "pakistan": "Asia/Karachi", "singapore": "Asia/Singapore",
    "malaysia": "Asia/Singapore", "philippines": "Asia/Manila", "hong kong": "Asia/Hong_Kong",
    "china": "Asia/Shanghai", "japan": "Asia/Tokyo", "south korea": "Asia/Seoul", "new zealand": "Pacific/Auckland",
    "south africa": "Africa/Johannesburg", "nigeria": "Africa/Lagos", "kenya": "Africa/Nairobi",
    "egypt": "Africa/Cairo", "brazil": "America/Sao_Paulo", "mexico": "America/Mexico_City",
    "argentina": "America/Argentina/Buenos_Aires", "colombia": "America/Bogota", "chile": "America/Santiago",
    "united states": "", "usa": "", "us": "", "united states of america": "",
    "canada": "America/Toronto", "australia": "Australia/Sydney",
}
_MULTI_ZONE = {"united states", "usa", "us", "united states of america", "canada", "australia"}
_TRIM = re.compile(r"^(greater )|( (metropolitan|metro) area| area| metroplex| region| bay area)$")


def _city(part: str) -> str | None:
    name = part
    for _ in range(2):
        name = _TRIM.sub("", name).strip()
    return CITY_TZ.get(name) or CITY_TZ.get(name.split(",")[0].strip())


def zone_for(location: str) -> str | None:
    """IANA time zone for a lead's location ("Leeds, England, United Kingdom", "Greater Boston",
    "Austin, Texas Metropolitan Area"), or None when it can't be told."""
    loc = (location or "").strip().lower()
    if not loc:
        return None
    parts = [p.strip() for p in loc.split(",") if p.strip()]
    country = parts[-1] if parts[-1] in COUNTRY_TZ else None
    if country and country not in _MULTI_ZONE:
        return COUNTRY_TZ[country]
    us = country in (None, "united states", "usa", "us", "united states of america")
    for p in reversed(parts):                    # state or province, most specific last but one
        state = p.removesuffix("metropolitan area").strip()     # "Austin, Texas Metropolitan Area"
        if us and (p in US_STATE_TZ or state in US_STATE_TZ):
            return US_STATE_TZ.get(p) or US_STATE_TZ[state]
        if country in (None, "canada") and p in CA_PROVINCES:
            return CA_PROVINCES[p]
        if country in (None, "australia") and p in AU_STATES:
            return AU_STATES[p]
    for p in parts:
        if (tz := _city(p)):
            return tz
    if country:
        return COUNTRY_TZ[country] or None
    return None


# --------------------------------------------------------------------------- Instantly's zone names
# Instantly takes a fixed list of zone names. Each real zone maps to the listed one that keeps the same
# clock changes, so the window stays right all year. US and Canadian Pacific time has no listed zone
# with the same changes except Eastern, so Pacific windows are written in Eastern time (always 3 hours on).
INSTANTLY_ZONE = {
    **dict.fromkeys(["America/New_York", "America/Toronto", "America/Detroit", "America/Los_Angeles",
                     "America/Vancouver"], "America/Detroit"),
    **dict.fromkeys(["America/Chicago", "America/Winnipeg"], "America/Chicago"),
    **dict.fromkeys(["America/Denver", "America/Edmonton", "America/Boise"], "America/Boise"),
    "America/Phoenix": "America/Creston", "America/Regina": "America/Regina",
    "America/Halifax": "America/Glace_Bay", "America/St_Johns": "America/St_Johns",
    "America/Anchorage": "America/Anchorage", "Pacific/Honolulu": "Etc/GMT+10",
    **dict.fromkeys(["Europe/London", "Europe/Dublin", "Europe/Lisbon"], "Europe/Isle_of_Man"),
    "Europe/Berlin": "Europe/Belgrade", "Europe/Helsinki": "Europe/Helsinki", "Europe/Istanbul": "Europe/Istanbul",
    "Asia/Jerusalem": "Asia/Jerusalem", "Asia/Dubai": "Asia/Dubai", "Asia/Riyadh": "Asia/Aden",
    "Asia/Kolkata": "Asia/Kolkata", "Asia/Karachi": "Asia/Karachi", "Asia/Singapore": "Asia/Brunei",
    "Asia/Manila": "Asia/Taipei", "Asia/Hong_Kong": "Asia/Hong_Kong", "Asia/Shanghai": "Asia/Hong_Kong",
    "Asia/Tokyo": "Asia/Pyongyang", "Asia/Seoul": "Asia/Pyongyang", "Australia/Sydney": "Australia/Melbourne",
    "Australia/Brisbane": "Australia/Brisbane", "Australia/Perth": "Australia/Perth",
    "Australia/Adelaide": "Australia/Adelaide", "Australia/Darwin": "Australia/Darwin",
    "Pacific/Auckland": "Pacific/Auckland", "Africa/Johannesburg": "Africa/Blantyre",
    "Africa/Lagos": "Africa/Algiers", "Africa/Nairobi": "Africa/Addis_Ababa", "Africa/Cairo": "Africa/Cairo",
    "America/Sao_Paulo": "America/Sao_Paulo", "America/Mexico_City": "America/Bahia_Banderas",
    "America/Argentina/Buenos_Aires": "America/Argentina/La_Rioja", "America/Bogota": "America/Bogota",
    "America/Santiago": "America/Santiago",
}

ZONE_LABEL = {"America/New_York": "US Eastern", "America/Toronto": "US Eastern", "America/Chicago": "US Central",
              "America/Winnipeg": "US Central", "America/Denver": "US Mountain", "America/Edmonton": "US Mountain",
              "America/Phoenix": "Arizona", "America/Los_Angeles": "US Pacific", "America/Vancouver": "US Pacific",
              "America/Anchorage": "Alaska", "Pacific/Honolulu": "Hawaii", "Europe/London": "UK",
              "Europe/Dublin": "Ireland", "Europe/Berlin": "Central Europe", "Europe/Helsinki": "Eastern Europe",
              "Asia/Kolkata": "India", "Asia/Dubai": "UAE", "Australia/Sydney": "Australia East",
              "Asia/Singapore": "Singapore"}


def label(tz: str) -> str:
    return ZONE_LABEL.get(tz, tz.split("/")[-1].replace("_", " "))


# --------------------------------------------------------------------------- the sending window
@dataclass
class Schedule:
    timezone: str                 # Instantly's zone name the window is written in
    start: str                    # "HH:MM"
    end: str
    covered: int = 0              # leads whose working hours hold the whole window
    total: int = 0                # leads with a known time zone
    zones: dict[str, int] = field(default_factory=dict)       # label -> leads
    outside: dict[str, int] = field(default_factory=dict)     # label -> leads sent outside their hours

    def as_dict(self) -> dict:
        return {"timezone": self.timezone, "from": self.start, "to": self.end}

    def summary(self) -> str:
        where = ", ".join(f"{n} {z}" for z, n in sorted(self.zones.items(), key=lambda kv: -kv[1]))
        text = f"sends {self.start}-{self.end} {label_instantly(self.timezone)} time for leads in {where}"
        if self.outside:
            off = ", ".join(f"{n} in {z}" for z, n in sorted(self.outside.items(), key=lambda kv: -kv[1]))
            text += f"; {off} get emails outside their working hours (a separate campaign would suit them)"
        return text


def label_instantly(tz: str) -> str:
    named = {"America/Detroit": "US Eastern", "Europe/Isle_of_Man": "UK", "America/Chicago": "US Central",
             "America/Boise": "US Mountain", "America/Creston": "Arizona", "Europe/Belgrade": "Central Europe",
             "Australia/Melbourne": "Australia East", "Asia/Brunei": "Singapore"}
    return named.get(tz, tz.split("/")[-1].replace("_", " "))


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _next_weekday(today: date) -> date:
    d = today
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def _utc_window(tz: str, day: date, start: str, end: str) -> tuple[int, int]:
    """Local working hours on `day` as minutes from that day's 00:00 UTC."""
    z, base = ZoneInfo(tz), datetime.combine(day, time(0), tzinfo=UTC)

    def at(hhmm: str) -> int:
        local = datetime.combine(day, time(*divmod(_minutes(hhmm), 60)), tzinfo=z)
        return int((local - base).total_seconds() // 60)
    return at(start), at(end)


def plan_schedule(locations: list[str], *, window: str = "09:00-17:00", min_minutes: int = MIN_WINDOW_MIN,
                  today: date | None = None) -> Schedule | None:
    """The sending window that falls in working hours (`window`, local time) for the most leads, at least
    `min_minutes` long and as long as those leads' working hours allow. None when no lead's location
    gives a time zone."""
    zones = Counter(z for z in (zone_for(loc) for loc in locations) if z)
    if not zones:
        return None
    start, end = (w.strip() for w in window.split("-"))
    length = max(30, min(min_minutes, _minutes(end) - _minutes(start)))
    day = _next_weekday(today or datetime.now(UTC).date())
    spans = {tz: _utc_window(tz, day, start, end) for tz in zones}

    best: tuple[int, int, list[str]] | None = None          # (covered, dominant share, zones covered)
    lo, hi = min(s for s, _ in spans.values()), max(e for _, e in spans.values())
    for s in range(lo, hi - length + 1, 30):
        inside = [tz for tz, (zs, ze) in spans.items() if zs <= s and s + length <= ze]
        if not inside:
            continue
        key = (sum(zones[tz] for tz in inside), max(zones[tz] for tz in inside))
        if best is None or key > best[:2]:
            best = (*key, inside)
    assert best is not None                     # every zone's own window is at least `length` long
    inside = best[2]
    s, e = max(spans[tz][0] for tz in inside), min(spans[tz][1] for tz in inside)

    main = max(inside, key=lambda tz: zones[tz])
    anchor = INSTANTLY_ZONE.get(main, "America/Detroit")
    base = datetime.combine(day, time(0), tzinfo=UTC)
    a, b = ((base + timedelta(minutes=m)).astimezone(ZoneInfo(anchor)) for m in (s, e))
    if a.date() != b.date() and b.time() != time(0):        # crosses the anchor's midnight: keep the main zone's day
        s, e = spans[main]
        a, b = ((base + timedelta(minutes=m)).astimezone(ZoneInfo(anchor)) for m in (s, e))
    by_label: Counter = Counter()
    outside: Counter = Counter()
    for tz, n in zones.items():
        by_label[label(tz)] += n
        if tz not in inside:
            outside[label(tz)] += n
    return Schedule(anchor, a.strftime("%H:%M"), "23:59" if b.time() == time(0) else b.strftime("%H:%M"),
                    covered=sum(zones[tz] for tz in inside), total=sum(zones.values()),
                    zones=dict(by_label), outside=dict(outside))


# --------------------------------------------------------------------------- daily volume
@dataclass
class Capacity:
    per_inbox: dict[str, int]      # this campaign's emails a day from each inbox
    caps: dict[str, int]           # each inbox's own daily limit in Instantly (all campaigns together)
    shared: dict[str, int]         # live campaigns using each inbox, this one included

    @property
    def total(self) -> int:
        return sum(self.per_inbox.values())

    def cap_total(self, ceiling: int) -> None:
        """Scale the shares down so the campaign sends at most `ceiling` a day in all."""
        while self.total > max(0, ceiling):
            busiest = max(self.per_inbox, key=lambda e: (self.per_inbox[e], e))
            self.per_inbox[busiest] -= 1

    @property
    def window_minutes(self) -> int:
        """Long enough for the busiest inbox's whole day at the average spacing."""
        busiest = max(self.caps.values(), default=0)
        return max(MIN_WINDOW_MIN, int(busiest * AVG_GAP_MIN))

    def summary(self) -> str:
        if not self.per_inbox:
            return "no inboxes to send from"
        caps = sorted(set(self.caps.values()))
        cap_text = f"{caps[0]}" if len(caps) == 1 else f"{caps[0]}-{caps[-1]}"
        most = max(self.shared.values(), default=1)
        shared = f", shared with {most - 1} other campaign{'s' if most > 2 else ''}" if most > 1 else ""
        return (f"{self.total} emails a day from {len(self.per_inbox)} inboxes (Instantly limits each to "
                f"{cap_text} a day{shared})")


def plan_capacity(senders: list[str], accounts: list, per_inbox_limit: int,
                  shared: dict[str, int] | None = None) -> Capacity:
    """Each inbox gives this campaign its fair share of its real daily limit: the limit split between the
    live campaigns using it, never above `per_inbox_limit` (what the Guardian allows)."""
    by_email = {a.email.lower(): a for a in accounts}
    shared = shared or {}
    per, caps, uses = {}, {}, {}
    for email in (s.lower() for s in senders):
        acct = by_email.get(email)
        cap = acct.daily_limit if acct is not None and acct.daily_limit else per_inbox_limit
        n = max(1, shared.get(email, 1))
        per[email] = max(0, min(per_inbox_limit, cap // n if cap >= n else 1 if cap else 0))
        caps[email], uses[email] = cap, n
    return Capacity(per, caps, uses)
