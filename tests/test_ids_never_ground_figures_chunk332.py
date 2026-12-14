"""Chunk 332: digits inside an id never count as a figure the data holds.

The figure check collects every number a tool returned, so an answer's figure is allowed only when
some result holds it. It read every digit run, including those inside a record's UUID
("3f4812a0-…"), so an invented "4,812" passed whenever one of the rows' random ids happened to
contain 4812. That is why the golden case an_invented_figure_is_withheld failed once in CI and
passed on the re-run: the ids are random. Ids are now left out of the pool.
"""

from decimal import Decimal

from app.agent.presentation import evidence

ROW = '{"id": "3f4812a0-1d2c-4b5a-9e8f-0a1b2c3d4e5f", "delivery_number": "D1", "QuantityPicked": "3.0"}'


def test_an_invented_figure_is_not_grounded_by_digits_inside_an_id():
    assert evidence.ungrounded("Delivery D1 had 4,812 units picked.", [ROW]) == ["4,812"]


def test_a_uuid_group_of_digits_is_not_a_figure_either():
    row = '{"id": "a1b2c3d4-4812-4b5a-9e8f-0a1b2c3d4e5f"}'
    assert evidence.ungrounded("There were 4812 picks.", [row]) == ["4812"]


def test_the_real_figures_of_the_same_row_still_count():
    pool = evidence.numbers_in_results([ROW])
    assert Decimal("3.0") in pool
    assert Decimal("4812") not in pool
    assert evidence.ungrounded("Delivery D1 had 3 units picked.", [ROW]) == []
