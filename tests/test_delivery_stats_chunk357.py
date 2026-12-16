"""Chunk 357: the rules of the Deliveries page (picked versus delivered), with no database in them.

A line is followed Picked -> Loaded -> Delivered -> Accepted. Today only the first two have a
source, so the later steps are None ("not known"), never a number; where a line went missing is the
first step whose quantity drops. The door cases are pinned with figures a proof of delivery feed
would give, so the rule is ready for it.
"""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from app.services.teams import delivery_stats as ds

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)


def _pick(delivery, line, item, qty, package, *, hours_ago=30, site="BRI", order="900"):
    return {"site_id": site, "company": "701", "delivery": delivery, "order": order, "line": line, "item": item,
            "quantity": D(qty), "package": package, "at": NOW - timedelta(hours=hours_ago)}


# ==================================================== where a line went missing

def test_a_line_lost_at_load_one_lost_at_the_door_and_one_refused():
    assert ds.first_drop(D(4), D(2), None, None) == "load"          # 2 of 4 never load-scanned
    assert ds.first_drop(D(4), D(4), D(3), D(3)) == "delivered"     # handed over 3 of 4
    assert ds.first_drop(D(4), D(4), D(4), D(2)) == "accepted"      # 2 refused at the door
    assert ds.first_drop(D(4), D(4), D(4), D(4)) is None
    # with no proof of delivery the later steps are unknown: nothing is claimed about the door
    assert ds.first_drop(D(4), D(4), None, None) is None


def test_a_credit_that_matches_one_that_is_too_much_and_one_where_nothing_is_missing():
    assert ds.credit_match(credited=D(1), missing=D(1)) == "matches"
    assert ds.credit_match(credited=D(2), missing=D(1)) == "more_than_missing"
    assert ds.credit_match(credited=D(1), missing=D(0)) == "nothing_missing"   # a credit to check
    assert ds.credit_match(credited=D("0.5"), missing=D(1)) == "matches"       # part of it credited


# ==================================================== the lines of a delivery

def test_a_line_is_loaded_by_the_quantity_whose_package_was_load_scanned():
    picks = [_pick("35130", "10", "102660", 3, "P1"), _pick("35130", "10", "102660", 1, "P2"),
             _pick("35130", "20", "101934", 2, "P1")]
    lines = {ln["line"]: ln for ln in ds.lines_of(picks, {("BRI", "P1")}, NOW, late_hours=24)}
    assert (lines["10"]["picked"], lines["10"]["loaded"], lines["10"]["missing"]) == (D(4), D(3), D(1))
    assert (lines["20"]["picked"], lines["20"]["loaded"], lines["20"]["missing"]) == (D(2), D(2), D(0))


def test_a_package_another_site_scanned_does_not_load_this_sites_line():
    lines = ds.lines_of([_pick("35130", "10", "102660", 4, "P1")], {("LON", "P1")}, NOW, late_hours=24)
    assert lines[0]["missing"] == D(4)


def test_a_package_picked_an_hour_ago_is_waiting_not_missing_and_a_pick_with_no_package_is_not_followed():
    picks = [_pick("35131", "10", "100", 5, "P9", hours_ago=1), _pick("35131", "20", "200", 2, None)]
    lines = {ln["line"]: ln for ln in ds.lines_of(picks, set(), NOW, late_hours=24)}
    assert (lines["10"]["missing"], lines["10"]["waiting"]) == (D(0), D(5))
    assert (lines["20"]["missing"], lines["20"]["unfollowed"]) == (D(0), D(2))


# ==================================================== a delivery

LABELS = {("BRI", "35130"): {"customer": "Customer A", "route": "R04", "postcode": "AA1 1AA", "day": date(2026, 12, 15)},
          ("BRI", "35102"): {"customer": "Customer B", "route": "R06", "postcode": "AA2 2AA", "day": date(2026, 12, 15)}}
NAMES = {"102660": "Item A", "101934": "Item B"}
UNITS = {("701", "102660"): "EA", ("701", "101934"): "KG"}


def _deliveries(picks, loaded):
    lines = ds.lines_of(picks, loaded, NOW, late_hours=24)
    return {d["delivery"]: d for d in ds.deliveries_of(lines, LABELS, NAMES, UNITS)}


def test_a_delivery_does_not_match_when_a_line_lost_quantity_and_says_which_in_plain_words():
    picks = [_pick("35130", "10", "102660", 3, "P1"), _pick("35130", "10", "102660", 1, "P2"),
             _pick("35130", "20", "101934", 2, "P1")]
    d = _deliveries(picks, {("BRI", "P1")})["35130"]
    assert (d["state"], d["first_drop"], d["lines"], d["lines_loaded"], d["lines_missing"]) == ("mismatch", "load", 2, 1, 1)
    assert d["missing_words"] == "Item A 3 of 4"
    assert (d["customer"], d["route"], d["day"]) == ("Customer A", "R04", "2026-12-15")
    assert d["lost"] == [{"line": "10", "order": "900", "item": "102660", "name": "Item A", "unit": "EA",
                          "picked": "4", "loaded": "3"}]
    assert d["matched_lines"] == 1
    # nothing is known about the door, so nothing is said about it
    assert d["lines_delivered"] is None and d["lines_accepted"] is None


def test_the_words_for_several_lines_and_for_a_delivery_never_load_scanned():
    two = [_pick("35102", "10", "102660", 4, "P5"), _pick("35102", "20", "101934", 2, "P6"),
           _pick("35102", "30", "101934", 2, "P7")]
    assert _deliveries(two, {("BRI", "P7")})["35102"]["missing_words"] == "2 lines never loaded"
    never = _deliveries(two, set())["35102"]
    assert (never["missing_words"], never["lines_loaded"], never["is_never_loaded"]) == ("Never load-scanned", 0, True)
    whole = _deliveries([_pick("35102", "10", "102660", 4, "P5"), _pick("35102", "20", "101934", 2, "P6")], {("BRI", "P6")})["35102"]
    assert whole["missing_words"] == "Item A not loaded"


def test_a_matched_delivery_a_waiting_one_and_one_with_no_label():
    done = _deliveries([_pick("35130", "10", "102660", 4, "P1")], {("BRI", "P1")})["35130"]
    assert (done["state"], done["first_drop"], done["missing_words"], done["lost"]) == ("matched", None, "", [])
    waiting = _deliveries([_pick("35130", "10", "102660", 4, "P1", hours_ago=2)], set())["35130"]
    assert (waiting["state"], waiting["lines_waiting"]) == ("waiting", 1)
    unknown = _deliveries([_pick("39999", "10", "102660", 4, "P1")], {("BRI", "P1")})["39999"]
    # no label was printed: the customer is not known, and the day is the day of the last pick
    assert (unknown["customer"], unknown["route"], unknown["day"]) == (None, None, "2026-12-15")


# ==================================================== the totals of a window

def test_totals_count_deliveries_lines_and_customers_and_name_the_customer_hit_most():
    picks = [_pick("35130", "10", "102660", 4, "P1"), _pick("35130", "20", "101934", 2, "P2"),
             _pick("35102", "10", "102660", 4, "P5"), _pick("35102", "20", "101934", 2, "P6")]
    rows = list(_deliveries(picks, {("BRI", "P2")}).values())
    t = ds.totals(rows)
    assert (t["deliveries"], t["mismatched"], t["lines_picked"], t["lines_loaded"], t["lines_missing"]) == (2, 2, 4, 1, 3)
    assert t["customers_affected"] == 2 and t["top_customer"] == {"name": "Customer B", "times": 1}
    assert ds.totals([]) == {"deliveries": 0, "mismatched": 0, "waiting": 0, "explained": 0, "lines_picked": 0, "lines_loaded": 0,
                             "lines_missing": 0, "customers_affected": 0, "top_customer": None}


# ==================================================== one customer, 30 days

def test_a_customers_month_counts_its_deliveries_and_finds_what_keeps_going_missing():
    labels = {("BRI", str(n)): {"customer": "Customer A", "route": "R04", "postcode": "AA1", "day": date(2026, 12, n - 35100)}
              for n in (35101, 35102, 35103)}
    picks = [_pick("35101", "10", "102660", 4, "P1"), _pick("35102", "10", "102660", 4, "P2"),
             _pick("35103", "10", "102660", 4, "P3"), _pick("35103", "20", "101934", 2, "P4")]
    lines = ds.lines_of(picks, {("BRI", "P3"), ("BRI", "P4")}, NOW, late_hours=24)
    (customer,) = ds.customers_of(ds.deliveries_of(lines, labels, NAMES, UNITS))
    assert (customer["customer"], customer["deliveries"], customer["mismatched"]) == ("Customer A", 3, 2)
    assert (customer["lines_picked"], customer["lines_missing"], customer["routes"]) == (4, 2, ["R04"])
    assert customer["days"] == [{"day": "2026-12-01", "deliveries": 1, "lines_missing": 1},
                                {"day": "2026-12-02", "deliveries": 1, "lines_missing": 1},
                                {"day": "2026-12-03", "deliveries": 1, "lines_missing": 0}]
    # the same item missing twice or more in the period is a pattern; once is not
    assert customer["repeats"] == [{"item": "102660", "name": "Item A", "times": 2, "how": "not loaded"}]
    assert [d["delivery"] for d in customer["mismatches"]] == ["35102", "35101"]
