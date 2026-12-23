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


def _cuts(calls: list[Event]) -> list[dict]:
    """The runs of unanswered calls of one scanner, in time order; `calls` are its calls in time order.

    (ok, cut, cut, ok) -> one cut of 2, recovered ; (cut) -> one cut of 1, not recovered
    """
    found: list[dict] = []
    run: list[Event] = []
    for call in [*calls, None]:
        if call is not None and call.is_cut:
            run.append(call)
            continue
        if run:
            found.append({**_span(run[0].at, run[-1].at), "failed": len(run), "is_recovered": call is not None})
            run = []
    return found


def _most_at_once(cuts_by_device: dict[str, list[dict]]) -> int:
    """The most scanners cut off at the same moment; a cut that ends when another starts overlaps it.

    ({"A": [10:00-10:20], "B": [10:20-10:30]}) -> 2 ; ({"A": [10:00-10:05], "B": [10:10]}) -> 1
    """
    marks: list[tuple[str, int]] = []
    for cuts in cuts_by_device.values():
        for cut in cuts:
            marks.append((cut["from"], 0))  # a start sorts before an end at the same moment
            marks.append((cut["to"], 1))
    most = now = 0
    for _at, kind in sorted(marks):
        now += 1 if kind == 0 else -1
        most = max(most, now)
    return most


def _length(cut: dict) -> float:
    return (datetime.fromisoformat(cut["to"]) - datetime.fromisoformat(cut["from"])).total_seconds()


def build(events: list[Event], *, start: datetime, end: datetime, site_wide_at: int = SITE_WIDE_AT) -> dict:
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
                       for cut in _cuts([line for line in run if line.is_call])),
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
    most = _most_at_once(cuts_by_device)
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
