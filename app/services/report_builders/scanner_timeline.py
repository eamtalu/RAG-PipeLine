"""Chunk 371: the Scanners page's timelines, worked out from handheld events.

Pure: no database, no clock. `scanners_page.py` and the handheld offline builder
(`handheld_offline.py`, chunk 423) read the events and call `build`; the tests pin the rules here.

- A scanner is on from the first to the last line of each run of the app (a session).
- A person is signed in from the first to the last line of a session that names them; a line with
  no person (the sign-in screen) is on time, not signed-in time.
- A scanner is cut off from the WMS during a run of calls that got no answer (no network, the
  server name not found, a timeout), inside one app run. A call the WMS answered, even with an
  error, ends the run, and so does the end of the app run: time switched off is not a cut-off.
- Three or more scanners cut off at the same moment is a site-wide outage; fewer is local.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Mapping

#: How many scanners cut off at once make a site-wide outage rather than a local problem.
SITE_WIDE_AT = 3


@dataclass(frozen=True)
class Event:
    """One handheld line as the page needs it."""

    device: str
    session: str
    at: datetime
    user: str | None
    warehouse: str | None
    is_call: bool
    is_cut: bool
    #: a sign-in (session.login): someone starts work, so a gap never runs across it, even
    #: when the same person signs in again (review of chunk 423)
    is_sign_in: bool = False


def _span(start: datetime, end: datetime) -> dict:
    return {"from": start.isoformat(), "to": end.isoformat()}


def _minutes_covered(spans: list[tuple[datetime, datetime]]) -> int:
    """Minutes inside at least one span, so two people on one scanner are not counted twice.

    >>> from datetime import datetime as d
    >>> _minutes_covered([(d(2026, 1, 1, 9), d(2026, 1, 1, 10)), (d(2026, 1, 1, 9, 30), d(2026, 1, 1, 11))])
    120
    >>> _minutes_covered([])
    0
    """
    total, reach = 0.0, None
    for start, end in sorted(spans):
        if reach is not None and start < reach:
            start = reach
        if end > start:
            total += (end - start).total_seconds()
        reach = max(reach, end) if reach is not None else end
    return round(total / 60)


def _cuts(lines: list[Event], location: str | None = None) -> list[dict]:
    """The runs of unanswered calls of one app run, in time order; `lines` are all its lines in
    time order. A run ends at an answered call, and also where the person changes: a sign-out
    (a line with no person) or another person's line, because the time between is not one
    person's lost work (review of chunk 423).

    (ok, cut, cut, ok) -> one cut of 2, recovered ; (cut) -> one cut of 1, not recovered ;
    (P1 cut, sign-out, P2 cut, P2 ok) -> two cuts of 1 ; (P1 cut, P1 signs in again, P1 cut)
    -> two cuts of 1
    """
    found: list[dict] = []
    run: list[Event] = []

    def close(is_recovered: bool) -> None:
        if run:
            found.append({**_span(run[0].at, run[-1].at), "failed": len(run),
                          "is_recovered": is_recovered,
                          # where the scanner was when it lost the WMS: its own calls' warehouse,
                          # else the warehouse its app run signed in at (review of chunk 423)
                          "warehouse": next((x.warehouse for x in run if x.warehouse), location)})
            run.clear()

    for line in lines:
        if run and (line.user != run[0].user or line.is_sign_in):
            close(False)
        if line.is_call and line.is_cut:
            run.append(line)
        elif line.is_call:
            close(True)
    close(False)
    return found


def sweep(gaps: list[tuple[str, datetime, datetime]],
          at_least: int) -> tuple[list[tuple[datetime, datetime, tuple[str, ...]]], int]:
    """One location's stretches when `at_least` distinct scanners were cut off together, and the
    most distinct scanners cut off at one moment. A start sorts before an end at one moment, so
    touching gaps overlap; one scanner's two touching gaps count it once (review of chunk 423).
    Shared by the Scanners page and the handheld offline builder, so both agree.

    (A 09:00-10:00, B 09:50-10:10, C 09:55-10:05; 3) -> ([(09:55, 10:00, (A, B, C))], 3) ;
    (H07 twice touching at 10:00, H02; 3) -> ([], 2)
    """
    marks = sorted([(a, 0, device) for device, a, _b in gaps]
                   + [(b, 1, device) for device, _a, b in gaps])
    active: dict[str, int] = {}
    found: list[tuple[datetime, datetime, tuple[str, ...]]] = []
    opened: datetime | None = None
    seen: set[str] = set()
    most = 0
    for at, kind, device in marks:
        if kind == 0:
            active[device] = active.get(device, 0) + 1
        most = max(most, len(active))
        if len(active) >= at_least:
            opened = opened or at
            seen.update(active)
        if kind == 1:
            active[device] -= 1
            if not active[device]:
                del active[device]
        if opened is not None and len(active) < at_least:
            found.append((opened, at, tuple(sorted(seen))))
            opened, seen = None, set()
    return found, most


def gaps_by_location(scanners: list[dict],
                     site_of: Mapping[str, str] | None) -> dict[str, list[tuple[str, datetime, datetime]]]:
    """Every cut with its scanner, grouped where it happened: the configured site of the cut's
    warehouse, or the code itself when no one site lists it. A cut whose location is unknown
    is in no group, because an unknown place proves no two scanners were together.

    ([H07 cut at BRX, H02 cut at BRI], {"BRI": "BRI", "BRX": "BRI"}) -> {"BRI": [H07, H02]}
    """
    groups: dict[str, list[tuple[str, datetime, datetime]]] = {}
    for scanner in scanners:
        for cut in scanner["cuts"]:
            key = site_key(cut.get("warehouse"), site_of)
            if key is not None:
                groups.setdefault(key, []).append(
                    (scanner["device"], datetime.fromisoformat(cut["from"]),
                     datetime.fromisoformat(cut["to"])))
    return groups


def site_key(warehouse: str | None, site_of: Mapping[str, str] | None) -> str | None:
    """The key a warehouse code counts under for outages: "site:<id>" for its configured site,
    "warehouse:<code>" for a code no one site lists; the two never meet, so an ambiguous BRI
    never joins site BRI (review of chunk 423). With no configuration a code is its own site.

    >>> site_key("BRX", {"BRI": "BRI", "BRX": "BRI"}), site_key("WH9", {}), site_key(None, None)
    ('site:BRI', 'warehouse:WH9', None)
    >>> site_key("AAA", None)
    'site:AAA'
    """
    if not warehouse:
        return None
    if site_of is None:
        return f"site:{warehouse}"
    return f"site:{site_of[warehouse]}" if warehouse in site_of else f"warehouse:{warehouse}"


def is_site(key: str) -> bool:
    """Whether a location key is a configured site. ("site:BRI") -> True ; ("warehouse:WH1") -> False"""
    return key.startswith("site:")


def place_of(key: str) -> str:
    """The site id or warehouse code a key names. ("site:BRI") -> "BRI" """
    return key.split(":", 1)[1]


def _length(cut: dict) -> float:
    return (datetime.fromisoformat(cut["to"]) - datetime.fromisoformat(cut["from"])).total_seconds()


def build(events: list[Event], *, start: datetime, end: datetime, site_wide_at: int = SITE_WIDE_AT,
          site_of: Mapping[str, str] | None = None) -> dict:
    """The page's summary and one row per scanner, for the events of one window.

    (DEV1 cut off 10:00-10:20, DEV2 fine) -> {"summary": {"scanners_cut_off": 1, ...},
    "scanners": [DEV1 with its cut, DEV2]} ; ([]) -> an empty page with a zero summary
    """
    # Step 1: Group the lines by scanner and app run, in time order, because every rule below
    # reads one scanner's lines in the order they happened
    by_device: dict[str, list[Event]] = {}
    for event in sorted(events, key=lambda e: (e.device, e.at)):
        by_device.setdefault(event.device, []).append(event)

    scanners: list[dict] = []
    cuts_by_device: dict[str, list[dict]] = {}
    people: set[str] = set()
    for device, lines in by_device.items():
        # Step 2: On time per app run, and signed-in time per person within a run, so the bars
        # leave the gaps between runs empty
        sessions: dict[str, list[Event]] = {}
        for line in lines:
            sessions.setdefault(line.session, []).append(line)
        on = sorted((run[0].at, run[-1].at) for run in sessions.values())
        signed: list[tuple[datetime, datetime, str]] = []
        for run in sessions.values():
            named: dict[str, list[datetime]] = {}
            for line in run:
                if line.user:
                    named.setdefault(line.user, []).append(line.at)
            signed += [(times[0], times[-1], user) for user, times in named.items()]
        signed.sort()
        users = list(dict.fromkeys(user for _s, _e, user in signed))
        people.update(users)
        # Step 3: The cut-offs from the calls alone, because a sign-in or a crash line says
        # nothing about whether the WMS answered; one app run at a time, so the hours a scanner
        # was switched off or logged out between runs are never a cut-off (owner, 23 Dec 2026)
        calls = [line for line in lines if line.is_call]
        cuts = sorted((cut for run in sessions.values()
                       for cut in _cuts(run, next((x.warehouse for x in run if x.warehouse), None))),
                      key=lambda cut: cut["from"])
        cuts_by_device[device] = cuts
        site = next((line.warehouse for line in reversed(lines) if line.warehouse), None)
        scanners.append({
            "device": device, "users": users, "site": site,
            "on": [_span(a, b) for a, b in on],
            "signed_in": [{"user": user, **_span(a, b)} for a, b, user in signed],
            "signed_in_minutes": _minutes_covered([(a, b) for a, b, _u in signed]),
            "calls": len(calls), "failed": sum(cut["failed"] for cut in cuts),
            "cuts": cuts, "last_at": lines[-1].at.isoformat(),
        })

    # Step 4: The scanners cut off longest first, then the latest used, so the page opens on what
    # needs a look
    scanners.sort(key=lambda s: (-max((_length(c) for c in s["cuts"]), default=-1),
                                 -s["failed"], _reverse(s["last_at"])))
    # three scanners are an outage only at one site: the cuts are grouped by the configured site
    # of the warehouse each was at (review of chunk 423), the same grouping as the builder's
    most = max((sweep(gaps, site_wide_at)[1]
                for key, gaps in gaps_by_location(scanners, site_of).items()
                if is_site(key)), default=0)
    # a scanner cut off where no one site is known is still a scanner cut off
    if most == 0 and any(s["cuts"] for s in scanners):
        most = 1
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat(),
                   "hours": round((end - start).total_seconds() / 3600)},
        "summary": {
            "scanners_on": len(scanners), "people_signed_in": len(people),
            "nobody_signed_in": sum(1 for s in scanners if not s["signed_in"]),
            "scanners_cut_off": sum(1 for s in scanners if s["cuts"]),
            "most_cut_off_at_once": most, "is_site_wide_outage": most >= site_wide_at,
        },
        "scanners": scanners,
    }


def _reverse(text: str) -> tuple[int, ...]:
    """A sort key that puts later ISO times first.

    >>> sorted(["2026-01-01T09:00:00", "2026-01-01T10:00:00"], key=_reverse)[0]
    '2026-01-01T10:00:00'
    """
    return tuple(-ord(ch) for ch in text)
