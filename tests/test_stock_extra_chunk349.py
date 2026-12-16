"""Chunk 349: two drill-downs for the Stock page, in a row of their own (site_stock_extra).

    repeats   an item counted short on three or more counts in 30 days is listed, with how often
              it was counted at all; a single short count is not a repeat
    picked    an item the stock agent already calls short on several releases is in the same list
    receipts  what came in, by purchase order: its supplier, lines, quantities per purchase unit,
              and each receipt's lot, expiry and place; two sites' orders stay apart
"""

from decimal import Decimal

from app.config.database import async_session
from app.services.teams import stock_extra
from app.services.teams.sites import Site
from tests.test_stock_page_chunk344 import CC, NOW, _count, _fact, at, facts  # noqa: F401

BRIGHTON = Site("BRI", "Brighton")


def _line(day: int, number: str, counted: str, balance: str, *, item="900", location="R01A", warehouse="BRI") -> dict:
    return {"at": at(9, day=day), "company": "915", "warehouse": warehouse, "item": item, "lot": "L1", "Location": location,
            "LotNumber": "L1", "CountedQuantity": counted, "BalanceQuantity": balance, "InventoryNumber": number,
            "EmployeeName": "A Counter", "user": "COUNTER1"}


def _short(counted: Decimal, balance: Decimal, **_place) -> bool:
    return counted < balance


def test_an_item_short_on_three_counts_is_a_repeat_and_says_how_often_it_was_counted():
    counts = [_line(2, "1", "8", "10"), _line(5, "2", "10", "10"), _line(8, "3", "7", "10"),
              _line(11, "4", "6", "10", location="R02B"), _line(12, "5", "9", "10", item="901")]
    (repeat,) = stock_extra.repeat_shorts(counts, _short)
    assert (repeat["item"], repeat["site_id"], repeat["times_short"], repeat["times_counted"]) == ("900", "BRI", 3, 4)
    assert (repeat["places"], repeat["last_short_at"], repeat["latest_gap"]) == (["R01A", "R02B"], at(9, day=11), "-4")


def test_two_sites_counts_of_one_item_are_never_added_into_one_repeat():
    counts = [_line(2, "1", "8", "10"), _line(5, "2", "8", "10"), _line(8, "3", "8", "10", warehouse="LON"),
              _line(9, "4", "8", "10", warehouse="LON")]
    assert stock_extra.repeat_shorts(counts, _short) == []


def test_a_recount_in_one_count_is_one_time_not_two():
    counts = [_line(2, "1", "8", "10"), {**_line(2, "1", "8", "10"), "at": at(10, day=2)}, _line(5, "2", "8", "10")]
    assert stock_extra.repeat_shorts(counts, _short) == []


def _receipt(order: str, line: str, quantity: str, *, uom="CS", item="900", hour=8, warehouse="BRI", supplier="S100") -> dict:
    return {"at": at(hour), "company": "915", "warehouse": warehouse, "item": item, "user": "COUNTER1", "OrderNumber": order,
            "OrderLine": line, "SupplierNumber": supplier, "Quantity": quantity, "PurchaseOrderUoM": uom, "LotNumber": "LOT1",
            "ExpiryDate": "20270131", "Location": "REC1", "EmployeeName": "A Counter", "resp.ReceivingNumber": "R77"}


def test_receipts_are_grouped_by_purchase_order_with_units_never_added_across_units():
    receipts = [_receipt("4500001", "10", "5"), _receipt("4500001", "20", "2.5", uom="KG", hour=9),
                _receipt("4500001", "10", "1", hour=10), _receipt("4500002", "10", "3", hour=7)]
    first, second = stock_extra.receipts_by_order(receipts, {"900": "SAMPLE ITEM 900"})
    assert (first["order"], first["supplier"], first["lines"], first["receipts"], first["units"]) == (
        "4500001", "S100", 2, 3, {"CS": "6", "KG": "2.5"})
    assert (first["key"], first["last_at"], second["order"]) == ("po:BRI:4500001", at(10), "4500002")
    newest = first["rows"][0]
    assert (newest["line"], newest["name"], newest["quantity"], newest["uom"], newest["lot"], newest["expiry"],
            newest["location"], newest["who"]) == ("10", "SAMPLE ITEM 900", "1", "CS", "LOT1", "20270131", "REC1", "A Counter")


def test_two_sites_orders_of_one_number_stay_apart():
    orders = stock_extra.receipts_by_order([_receipt("4500001", "10", "5"), _receipt("4500001", "10", "9", warehouse="LON")], {})
    assert sorted((o["site_id"], o["units"]["CS"]) for o in orders) == [("BRI", "5"), ("LON", "9")]


def test_a_long_order_keeps_its_newest_lines_and_says_how_many_it_has():
    receipts = [_receipt("4500001", str(n), "1", hour=n % 20) for n in range(stock_extra.LINES_PER_ORDER + 5)]
    (order,) = stock_extra.receipts_by_order(receipts, {})
    assert (len(order["rows"]), order["receipts"]) == (stock_extra.LINES_PER_ORDER, stock_extra.LINES_PER_ORDER + 5)


async def test_the_row_lists_repeats_and_receipts_for_the_site(facts):  # noqa: F811
    async with async_session() as db:
        db.add_all([_count(at(9, day=n), "L1", "4", "10", item="910", location="R01A", number=str(600 + n)) for n in (1, 5, 9)])
        db.add(_fact("ReceiptPO", at(7), "910", Location="REC1", Quantity="12", PurchaseOrderUoM="CS", OrderNumber="4500009",
                     OrderLine="10", SupplierNumber="S200", LotNumber="LOT9", ExpiryDate="20270131"))
        db.add(_fact("ReceiptPO", at(7, 30), "910", status="soft", Location="REC1", Quantity="1", PurchaseOrderUoM="CS",
                     OrderNumber="4500009", OrderLine="20", SupplierNumber="S200"))
        await db.commit()
    async with async_session() as db:
        row = await stock_extra.compute(db, CC, BRIGHTON, now=NOW)
    assert (row["available"], row["site_id"], row["repeat_days"], row["repeat_counts"]) == (True, "BRI", 30, 3)
    (repeat,) = row["repeat_short"]["rows"]
    assert (repeat["item"], repeat["times_short"], repeat["times_counted"], repeat["latest_gap"]) == ("910", 3, 3, "-6")
    orders = {order["order"]: order for order in row["receipts"]["rows"]}
    assert (orders["4500009"]["supplier"], orders["4500009"]["units"], orders["4500009"]["refused"]) == ("S200", {"CS": "12"}, 1)
    assert row["receipts"]["total"] == len(orders)


async def test_another_site_sees_none_of_brightons_repeats_or_receipts(facts):  # noqa: F811
    async with async_session() as db:
        row = await stock_extra.compute(db, CC, Site("LON", "London"), now=NOW)
    assert (row["repeat_short"]["rows"], row["receipts"]["rows"]) == ([], [])


# ------------------------------------------------------------------ third review, chunk 350

def test_an_item_listed_for_its_releases_keeps_its_count_history():
    # it was counted twice and found short once: not a repeat by counts, but its row must not say 0 of 0
    history = stock_extra.count_history([_line(2, "1", "8", "10"), _line(5, "2", "10", "10")], _short)
    picked = [{"item": "900", "warehouse": "BRI", "company": "915", "releases": 4, "units_short": Decimal("9")}]
    (row,) = stock_extra.merged(history, picked, {}, {})
    assert (row["item"], row["times_short"], row["times_counted"], row["picked"]["releases"]) == ("900", 1, 2, 4)
    assert (row["places"], row["latest_gap"]) == (["R01A"], "-2")


def test_an_item_short_once_and_never_picked_short_is_still_not_a_repeat():
    history = stock_extra.count_history([_line(2, "1", "8", "10"), _line(5, "2", "10", "10")], _short)
    assert stock_extra.merged(history, [], {}, {}) == []


def test_an_order_whose_receipts_were_all_refused_is_listed_so_it_can_be_opened():
    refused = [{**_receipt("4500007", "10", "5"), "resp.ErrorMessage": "Status proposal 2 is invalid"}]
    orders = stock_extra.receipts_by_order([_receipt("4500001", "10", "5", hour=6)], {}, refused)
    by_order = {order["order"]: order for order in orders}
    assert (by_order["4500007"]["receipts"], by_order["4500007"]["refused"], by_order["4500007"]["lines"]) == (0, 1, 1)
    (line,) = by_order["4500007"]["rows"]
    assert (line["is_refused"], line["refusal"], line["quantity"]) == (True, "Status proposal 2 is invalid", "5")
    assert (by_order["4500001"]["refused"], by_order["4500001"]["rows"][0]["is_refused"]) == (0, False)
    assert orders[0]["order"] == "4500007"  # the newest activity first, refused or not


def test_a_drill_down_row_too_big_for_the_store_is_cut_and_says_so():
    # found by reading for the faults the reviews found: nothing kept this row under the store's limit
    order = {"key": "po", "rows": [{"text": "x" * 300}] * stock_extra.LINES_PER_ORDER}
    row = {"repeat_short": {"total": 50, "rows": [{"text": "y" * 300}] * 50},
           "receipts": {"total": 60, "rows": [dict(order) for _ in range(60)]}}
    fitted = stock_extra.fit(row, max_bytes=60_000)
    assert stock_extra.stock_page._size(fitted) <= 60_000
    assert (fitted["receipts"]["total"], fitted["repeat_short"]["total"]) == (60, 50)  # the totals stay whole
    assert fitted["trimmed"] and len(fitted["receipts"]["rows"]) < 60


def test_a_drill_down_row_that_fits_is_left_alone():
    row = {"repeat_short": {"total": 1, "rows": [{"a": 1}]}, "receipts": {"total": 0, "rows": []}}
    assert stock_extra.fit(row) == row and "trimmed" not in row


# ------------------------------------------------------------------ fourth review, chunk 351

async def test_a_refused_read_cut_at_its_limit_is_named_as_partial(facts, monkeypatch):  # noqa: F811
    real = stock_extra.stock_page._read

    async def capped(db, code, method, since, site, **kw):
        rows, is_whole = await real(db, code, method, since, site, **kw)
        return rows, is_whole and kw.get("is_accepted", True)  # the refused read hit its limit

    monkeypatch.setattr(stock_extra.stock_page, "_read", capped)
    async with async_session() as db:
        row = await stock_extra.compute(db, CC, BRIGHTON, now=NOW)
    assert "ReceiptPO (refused)" in row["incomplete"]


def test_a_refusal_message_is_kept_short_so_one_receipt_cannot_fill_the_row():
    refused = [{**_receipt("4500007", "10", "5"), "resp.ErrorMessage": "E" * 5000}]
    (order,) = stock_extra.receipts_by_order([], {}, refused)
    assert len(order["rows"][0]["refusal"]) <= stock_extra.REFUSAL_CHARS + 1


def test_a_row_no_cut_can_fit_gives_up_its_lists_and_says_so():
    row = {"repeat_short": {"total": 1, "rows": [{"text": "z" * 9000}]}, "receipts": {"total": 1, "rows": [{"rows": [{"text": "z" * 9000}]}]}}
    fitted = stock_extra.fit(row, max_bytes=2_000)
    assert stock_extra.stock_page._size(fitted) <= 2_000
    assert (fitted["repeat_short"], fitted["receipts"]["rows"], fitted["receipts"]["total"]) == ({"total": 1, "rows": []}, [], 1)
    assert fitted["trimmed"] == ["lists left out: too large for the page"]
