"""Chunk 427: a lighter pass of the Floor rows, started when there is something new.

Measured before it: a round came every 71 seconds, a minute of waiting and eleven seconds of work,
and each pass named a month of scans again and rebuilt last night's rows, which cannot change. A
pass now starts when new lines were folded, builds only what can have changed, holds the largest
row back to once a minute, and says in the log where its time went.
"""
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.config.database import async_session
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.services.floor import rows
from app.services.floor.scans import NameKeeper, Scan
from app.services.floor.window import RollingWindow
from app.services.teams import floor_pacing, floor_page
from app.services.teams.mirror import ChangeTracker, InMemoryMirrorWriter
from tests.test_floor_page_chunk426 import ALPHA, FLOORS, NOW, _answer, _balance, _events, _pick, _rows, _store
from tests.test_floor_page_chunk426 import nothing_left_behind  # noqa: F401
from tests.test_sweeps_company_chunk286 import CC, clean  # noqa: F401


# ---- what a read changed -------------------------------------------------------------------------

@dataclass(frozen=True)
class Line:
    at: int
    what: str = ""


def _window(stored: list[Line]) -> tuple[RollingWindow, object]:
    """A window over a list that stands in for the log tables, and the read it is given."""
    async def read(since: datetime, until: datetime) -> list[Line]:
        return [line for line in stored if since.timestamp() <= line.at < until.timestamp()]

    return RollingWindow(keep=timedelta(days=2), step=timedelta(days=1)), read


AT = datetime(2026, 12, 18, 3, 0, tzinfo=timezone.utc)
T = int(AT.timestamp())


async def test_a_window_says_from_which_moment_its_records_changed():
    stored = [Line(T - 7200, "a"), Line(T - 600, "b")]
    window, read = _window(stored)
    await window.up_to(AT, read)
    assert window.changed_from == T - 7200, "the first read brings everything"
    await window.up_to(AT + timedelta(seconds=10), read)
    assert window.changed_from is None, "the same lines again are no change"
    stored.append(Line(T + 15, "c"))
    await window.up_to(AT + timedelta(seconds=20), read)
    assert window.changed_from == T + 15
    # a line that arrives late, and one that is stitched anew, change what stood at their moment
    stored.append(Line(T - 300, "late"))
    await window.up_to(AT + timedelta(seconds=30), read)
    assert window.changed_from == T - 300
    stored[1] = Line(T - 600, "b, stitched again")
    await window.up_to(AT + timedelta(seconds=40), read)
    assert window.changed_from == T - 600
    stored.remove(Line(T + 15, "c"))
    await window.up_to(AT + timedelta(seconds=50), read)
    assert window.changed_from == T + 15, "a line that is gone is a change too"


async def test_a_window_with_nothing_to_read_has_no_change():
    window, read = _window([])
    await window.up_to(AT, read)
    assert window.changed_from is None


# ---- names ---------------------------------------------------------------------------------------

def test_a_pass_names_only_the_scans_that_are_new():
    keeper = NameKeeper()
    old = [Scan(1, "pick", who="AREED"), Scan(2, "load", who="AREED", name="Ann Reed"), Scan(3, "pick", who="NOBODY")]
    first = keeper.named(old)
    assert [scan.who for scan in first] == ["Ann Reed", "Ann Reed", "NOBODY"]
    newer = [*old, Scan(4, "pick", who="AREED")]
    second = keeper.named(newer)
    assert [scan.who for scan in second] == ["Ann Reed", "Ann Reed", "NOBODY", "Ann Reed"]
    # the scans named before are the very same objects: nothing was built again for them
    assert all(now is before for now, before in zip(second, first))


def test_a_name_seen_for_the_first_time_reaches_the_persons_earlier_scans():
    keeper = NameKeeper()
    old = [Scan(1, "pick", who="TOM")]
    assert [scan.who for scan in keeper.named(old)] == ["TOM"]
    newer = [*old, Scan(2, "load", who="TOM", name="Tom Hall")]
    assert [scan.who for scan in keeper.named(newer)] == ["Tom Hall", "Tom Hall"]


# ---- what a pass builds --------------------------------------------------------------------------

def _counted(monkeypatch) -> dict[str, int]:
    """How often each heavy builder ran."""
    calls = {"facts_row": 0, "orders_row": 0}
    for name in calls:
        def around(*args, _inner=getattr(rows, name), _name=name, **kwargs):
            calls[_name] += 1
            return _inner(*args, **kwargs)
        monkeypatch.setattr(rows, name, around)
    return calls


def _without_time(built: dict) -> dict:
    return {row_type: {key: value for key, value in row.items() if key != "as_of"} for row_type, row in built.items()}


async def test_inside_a_night_a_pass_rebuilds_tonights_rows_only(monkeypatch):
    line = {"RIDI": "90001", "PLSX": "1", "RIDN": "o1", "RIDL": "1", "RIDX": "0", "ITNO": "10", "TRQT": "5.000",
            "STAT": "40", "WHSL": "A01A", "UNMS": "EA"}
    await _answer("GetSummarisedBalanceDetails", "LstSumQty", 30, [_balance(20)])
    await _answer("ListPickLinesByUser", "SelPickDetail", 2.5, [line])
    await _store(_pick(20), _pick(2))
    calls = _counted(monkeypatch)
    await _rows()
    assert calls == {"facts_row": 1, "orders_row": 2}
    # a pick two minutes ago: tonight's rows can change, last night's and the facts cannot
    await _store(_pick(0.03))
    later = await _rows(NOW + timedelta(seconds=5))
    assert calls == {"facts_row": 1, "orders_row": 3}
    assert len(_events(later["site_floor_tonight"])) == 2
    # what was kept is what a pass from nothing would build
    monkeypatch.setattr(floor_page, "_MEMORIES", {})
    assert _without_time(await _rows(NOW + timedelta(seconds=5))) == _without_time(later)


async def test_a_pass_that_read_nothing_new_builds_no_heavy_row(monkeypatch):
    await _store(_pick(2))
    calls = _counted(monkeypatch)
    first = await _rows()
    again = await _rows(NOW + timedelta(seconds=5))
    assert calls == {"facts_row": 1, "orders_row": 2}
    assert _without_time(again) == _without_time(first)


async def test_a_late_line_of_last_night_rebuilds_what_depends_on_it(monkeypatch):
    await _store(_pick(2))
    calls = _counted(monkeypatch)
    await _rows()
    # a line of last night that arrives hours late is found by the hourly look further back
    await _store(_pick(20, place="B02A"))
    later = await _rows(NOW + timedelta(minutes=61))
    assert calls == {"facts_row": 2, "orders_row": 4}
    assert [event["place"] for event in _events(later["site_floor_last_night"])] == ["B02A"]
    assert [place[0] for place in later["site_floor"]["nights"]["tonight"]["places"]] == ["B02A"]


async def test_a_new_night_builds_everything_for_its_own_nights(monkeypatch):
    await _store(_pick(2))
    calls = _counted(monkeypatch)
    await _rows()
    tomorrow = await _rows(NOW + timedelta(days=1))
    assert calls == {"facts_row": 2, "orders_row": 4}
    assert len(_events(tomorrow["site_floor_last_night"])) == 1 and not _events(tomorrow["site_floor_tonight"])


async def test_a_pass_that_failed_leaves_nothing_stale_behind(monkeypatch):
    await _store(_pick(2))
    await _rows()
    await _store(_pick(20, place="B02A"))
    real = rows.night_row

    def broken(*_args, **_kwargs):
        raise RuntimeError("no")

    monkeypatch.setattr(rows, "night_row", broken)
    try:
        await _rows(NOW + timedelta(minutes=61))
    except RuntimeError:
        pass
    monkeypatch.setattr(rows, "night_row", real)
    # the failed pass had read the late line; the next one reads nothing new and must still show it
    after = await _rows(NOW + timedelta(minutes=62))
    assert [place[0] for place in after["site_floor"]["nights"]["tonight"]["places"]] == ["B02A"]


# ---- writing -------------------------------------------------------------------------------------

def _built(orders: int, scans: int = 1) -> dict[str, dict]:
    return {
        "site_floor": {"as_of": "t", "nights": {}},
        "site_floor_tonight": {"as_of": "t", "events": [[n] for n in range(scans)]},
        "site_floor_orders": {"as_of": "t", "lines": [[n] for n in range(orders)]},
    }


async def test_the_orders_row_is_written_at_most_once_a_minute_and_the_scans_every_pass():
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)
    write = lambda built, now: floor_page.write_rows(mirror, tracker, CC, ALPHA, "701", built, now=now)  # noqa: E731
    lines = lambda: len(mirror.items[(f"EYE#{CC}", "CO#701#SITE#AAA#FLOORORDERS")].payload_json)  # noqa: E731

    await write(_built(orders=1), 1000.0)
    assert mirror.put_count == 3, "a row never written goes out at once"
    first = lines()
    await write(_built(orders=2, scans=2), 1030.0)
    assert mirror.put_count == 4 and lines() == first, "the scans went out, the orders wait their minute"
    await write(_built(orders=3, scans=3), 1061.0)
    assert mirror.put_count == 6 and lines() > first, "and then go out as they are by then"


async def test_a_sweep_says_in_the_log_where_its_time_went(monkeypatch, caplog):
    await _store(_pick(2))
    mirror, tracker = InMemoryMirrorWriter(), ChangeTracker(max_age_seconds=1800)

    async def at_night(db, code, site, **more):
        return await real(db, code, site, now=NOW, **more)

    real = floor_page.compute
    monkeypatch.setattr(floor_page, "compute", at_night)
    with caplog.at_level(logging.INFO, logger=floor_page.logger.name):
        assert await floor_page.sweep_once(mirror, floors=FLOORS, only=[CC], tracker=tracker) == [f"{CC}:AAA"]
    line = next(record.getMessage() for record in caplog.records if record.getMessage().startswith("teams.floor_round"))
    assert all(f"{part}=" in line for part in ("sites", "rows", "read_s", "build_s", "write_s")), line
    assert "sites=1 rows=6" in line, "five rows of the two nights and the list of nights (chunk 430)"


# ---- when the next pass starts -------------------------------------------------------------------

class Clock:
    """A clock that moves only when the loop waits, so the tests take no time."""

    def __init__(self, marks_at: dict[float, dict] | None = None, *, fails: bool = False,
                 stops_at: float | None = None):
        self.now, self.looks, self._marks_at, self._fails, self._stops_at = 0.0, 0, marks_at or {}, fails, stops_at

    def clock(self) -> float:
        return self.now

    async def pause(self, seconds: float) -> bool:
        self.now += seconds
        return self._stops_at is not None and self.now >= self._stops_at

    async def read_marks(self) -> dict:
        self.looks += 1
        if self._fails:
            raise RuntimeError("database away")
        due = [marks for at, marks in sorted(self._marks_at.items()) if at <= self.now]
        return due[-1] if due else {"acme": 1}


async def _waited(clock: Clock, seen: dict | None = {"acme": 1}) -> float:  # noqa: B006 - never changed
    await floor_pacing.wait_for_next_pass(seen, began=0.0, read_marks=clock.read_marks, pause=clock.pause,
                                          clock=clock.clock, shortest=5.0, longest=60.0, watch=2.0)
    return clock.now


async def test_new_lines_start_the_next_pass_at_the_next_look():
    assert await _waited(Clock({11.0: {"acme": 2}})) == 12.0


async def test_new_lines_never_start_a_pass_sooner_than_the_shortest_gap():
    assert await _waited(Clock({1.0: {"acme": 2}})) == 5.0


async def test_a_quiet_floor_is_read_again_after_the_longest_wait_only():
    clock = Clock()
    assert await _waited(clock) == 60.0
    assert clock.looks == 29, "one cheap look every two seconds, and none once the pass is due"


async def test_a_mark_that_cannot_be_read_falls_back_to_the_longest_wait():
    assert await _waited(Clock(fails=True)) == 60.0
    # nor when it could not be read before the pass: nothing to compare with is no news
    assert await _waited(Clock({1.0: {"acme": 2}}), seen=None) == 60.0


async def test_a_consumer_that_stops_does_not_wait_for_the_next_pass():
    assert await _waited(Clock(stops_at=4.0)) == 4.0


async def test_the_mark_of_a_customer_moves_with_every_fold_of_new_lines():
    assert await floor_pacing.newest_marks([CC]) == {}
    async with async_session() as db:
        db.add(AnalyticsTenantState(id=uuid.uuid4(), customer_code=CC, revision=4))
        await db.commit()
    try:
        assert await floor_pacing.newest_marks([CC, "nobody-at-all"]) == {CC: 4}
        assert await floor_pacing.newest_marks([]) == {}
    finally:
        async with async_session() as db:
            await db.execute(AnalyticsTenantState.__table__.delete().where(AnalyticsTenantState.customer_code == CC))
            await db.commit()
