"""Chunk 428: the rules that turn the facts of one delivery number into the row the finder's overlay
draws: its lines, its packages, its photos and the three steps the logs can prove. No database:
the facts are plain dicts, as delivery_lookup.py reads them.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from app.services.teams import delivery_one as one

NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
LINK = "https://store.file.core.windows.net/share/PackingPhotos/"


def _fact(method, hours_ago, **more):
    base = {"at": NOW - timedelta(hours=hours_ago), "method": method, "status": "success", "kind": None,
            "site_id": "BRI", "company": "915", "item": None, "place": None, "quantity": None, "user": "PK1",
            **{key: None for key in one.ATTRIBUTES}}
    return {**base, **more}


def _pick(hours_ago, line, item, quantity, package, **more):
    return _fact(one.PICK, hours_ago, kind="pick", order="900", line=line, item=item, quantity=Decimal(quantity),
                 package=package, **more)


def _facts():
    """Delivery 35130 of Brighton: two lines in two packages; only the first package was load-scanned."""
    return [
        _fact(one.NEW_PACKAGE, 31, customer="Customer A", route="R04", departure="20261230", packaging="CARBOX",
              answer="35130/1-1", employee="Pat Picker"),
        _fact(one.NEW_PACKAGE, 30.5, customer="Customer A", route="R04", departure="20261230", packaging="CARBOX",
              answer="35130/1-2", employee="Pat Picker"),
        _pick(30.9, "10", "102660", "3", "35130/1-1", place="C12", employee="Pat Picker"),
        _pick(30.4, "20", "101934", "2", "35130/1-2", place="C14", employee="Pat Picker"),
        _fact(one.PHOTO, 30.3, package="35130/1-2", file="35130_1-2_20261229_054200.jpg", employee="Pat Picker",
              answer=LINK + "35130_1-2_20261229_054200.jpg"),
        _fact(one.LOAD, 6, package="35130/1-1", dock="BRI03", employee="Lee Loader", user="LD1"),
    ]


def _row(facts=None, **more):
    return one.row_of("35130", "BRI", facts if facts is not None else _facts(), names={"102660": "Mushroom closed cup"},
                      units={("915", "102660"): "KG"}, now=NOW, tz=timezone.utc, late_hours=24, **more)


def test_a_delivery_with_one_package_never_load_scanned_is_one_line_short():
    row = _row()
    assert (row["found"], row["state"], row["is_never_loaded"]) == (True, "mismatch", False)
    assert (row["customer"], row["route"], row["day"]) == ("Customer A", "R04", "2026-12-30")
    assert row["orders"] == ["900"]
    first, second = row["lines"]
    assert (first["name"], first["unit"], first["picked"], first["loaded"], first["state"]) == (
        "Mushroom closed cup", "KG", "3", "3", "loaded")
    # an item the lookups do not name goes by its number, as on the page's list
    assert (second["name"], second["picked"], second["loaded"], second["state"]) == ("101934", "2", "0", "missing")
    assert (first["places"], first["pickers"], first["packages"]) == (["C12"], ["Pat Picker"], ["35130/1-1"])


def test_each_package_says_what_became_of_it():
    loaded, missing = _row()["packages"]
    assert (loaded["package"], loaded["packaging"], loaded["lines"], loaded["state"]) == ("35130/1-1", "CARBOX", 1, "loaded")
    assert (loaded["loaded_by"], loaded["dock"], loaded["made_by"]) == ("Lee Loader", "BRI03", "Pat Picker")
    assert loaded["loaded_at"] == (NOW - timedelta(hours=6)).isoformat()
    assert (missing["package"], missing["state"], missing["loaded_at"], missing["photos"]) == ("35130/1-2", "missing", None, 1)


def test_the_steps_the_logs_can_prove():
    steps = _row()["steps"]
    assert steps["picked"] == {"first": (NOW - timedelta(hours=30.9)).isoformat(), "last": (NOW - timedelta(hours=30.4)).isoformat(),
                               "lines": 2, "pickers": 1, "attempts": 0}
    assert (steps["packed"]["packages"], steps["packed"]["first"]) == (2, (NOW - timedelta(hours=31)).isoformat())
    assert (steps["loaded"]["packages"], steps["loaded"]["of"]) == (1, 2)


def test_a_photo_carries_its_link_and_where_it_is_kept():
    (photo,) = _row()["photos"]
    assert photo == {"file": "35130_1-2_20261229_054200.jpg", "package": "35130/1-2", "by": "Pat Picker",
                     "at": (NOW - timedelta(hours=30.3)).isoformat(), "store": "file_share",
                     "link": LINK + "35130_1-2_20261229_054200.jpg"}


def test_where_a_photo_is_kept_is_read_from_the_servers_answer():
    assert one.store_of("https://x.file.core.windows.net/s/a.jpg") == "file_share"
    assert one.store_of(r"C:\PackingPhotos\a.jpg") == "folder"
    assert one.store_of("https://example.org/a.jpg") == "web"
    assert one.store_of(None) is None and one.store_of("OK") is None


def test_a_line_picked_twice_is_one_line_with_both_places_and_pickers():
    facts = [_pick(5, "10", "110002", "10", "P1", place="A02E", employee="Pat Picker"),
             _pick(2, "10", "110002", "14", "P2", place="JIT", employee="Sam Second", user="PK2")]
    (line,) = _row(facts)["lines"]
    assert (line["picked"], line["places"], line["pickers"], line["packages"]) == ("24", ["A02E", "JIT"],
                                                                                    ["Pat Picker", "Sam Second"], ["P1", "P2"])
    # nothing is load-scanned yet and the last pick is two hours old: it waits, it is not missing
    assert (line["state"], _row(facts)["state"]) == ("waiting", "waiting")


def test_a_try_without_quantity_is_counted_as_a_try_not_as_a_line():
    facts = [_pick(3, "10", "102611", "2", "P1"),
             _fact(one.PICK, 2, kind="attempt", order="900", line="10", item="102611", quantity=Decimal(0), package="P1")]
    row = _row(facts)
    assert (len(row["lines"]), row["steps"]["picked"]["attempts"]) == (1, 1)


def test_packages_are_in_the_order_a_person_counts_them():
    facts = [_pick(3, str(n), "1", "1", f"35130/1-{n}") for n in (10, 2, 1)]
    assert [p["package"] for p in _row(facts)["packages"]] == ["35130/1-1", "35130/1-2", "35130/1-10"]


def test_a_site_that_never_picked_the_number_has_no_row():
    assert _row([_fact(one.PHOTO, 3, file="x.jpg")]) is None
    assert one.row_of("35130", "LON", _facts(), names={}, units={}, now=NOW, tz=timezone.utc, late_hours=24) is None


def test_the_sites_that_picked_a_number_come_newest_first():
    facts = [_pick(9, "10", "1", "1", "P1"), _pick(2, "10", "1", "1", "P1", site_id="LON"),
             _fact(one.LOAD, 1, package="P1", site_id="BIC")]
    assert one.sites_holding(facts) == ["LON", "BRI"]


def test_an_accepted_label_wins_over_a_refused_one_and_the_latest_over_an_earlier():
    facts = [_pick(3, "10", "1", "1", "P1"),
             _fact(one.LABEL, 2, customer="Old name", route="R01", departure="20261229"),
             _fact(one.LABEL, 1, customer="Customer A", route="R04", departure="20261230"),
             _fact(one.NEW_PACKAGE, 0.5, status="soft", customer="Refused name", route="R09", departure="20261231")]
    row = _row(facts)
    assert (row["customer"], row["route"], row["day"]) == ("Customer A", "R04", "2026-12-30")
    assert one.departure_day("20261230") == date(2026, 12, 30) and one.departure_day("soon") is None


def test_a_long_delivery_keeps_what_fits_and_says_how_much_more_there_is():
    facts = [_pick(3, str(n), "1", "1", "P1") for n in range(5)]
    row = _row(facts, max_lines=3)
    assert (len(row["lines"]), row["lines_more"]) == (3, 2)
