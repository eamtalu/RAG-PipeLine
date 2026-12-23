"""The source connector boundary's types: what an adapter is given, returns and must satisfy.

An adapter reaches one source and returns its facts in canonical fields (plan C10). It never
decides which source serves a question (the resolver does) and never sees a model's arguments
beyond the validated window and the trusted site. Every adapter is run through one gate
(`source_adapters.run_spec`): its time limit, its contract check, coverage and freshness. A fact
that fails the gate is "source unavailable", never a number.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Awaitable, Callable, Mapping

Places = tuple[tuple[str | None, str], ...]


class AdapterUnavailable(RuntimeError):
    """The source cannot answer now, with a stable reason (timed_out, upstream_failed,
    contract_broken, stale, no_history, future_window, partial, scope_unenforceable,
    no_vendor_account, refused, no_adapter): no number is given."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class SourceLimits:
    """How much one read may cost: its time, pages and rows, and how old its data may be."""

    timeout_seconds: float
    max_pages: int = 50
    max_rows: int = 50_000
    #: the largest response body a transport may hand over, checked before it is decoded
    max_bytes: int = 5_000_000
    #: None when the source has no freshness to judge (a database read of settled rows)
    max_staleness: timedelta | None = None


@dataclass(frozen=True)
class SourceRequest:
    """What an adapter is asked: the trusted tenant, site and places, and a validated window."""

    customer_code: str
    site: str
    places: Places
    start: datetime
    end: datetime
    now: datetime
    #: the caller's sessions (the person's scoped reader), so row rules still apply
    session_factory: Callable


@dataclass(frozen=True)
class SourceFacts:
    """What an adapter returns: canonical fields, and how fresh and how far back they reach."""

    record: dict
    is_complete: bool
    fresh_at: datetime | None = None
    covered_from: datetime | None = None
    covered_to: datetime | None = None


@dataclass(frozen=True)
class FieldRule:
    """One canonical field: a share 0..1, a count, a quantity (non-negative decimal text), or
    quantities per unit kind ({"EA": "2", "KG": "3"}, chunk 419)."""

    kind: str
    is_nullable: bool = False

    def problem(self, value) -> str | None:
        """Why the value breaks the rule, or None.

        >>> FieldRule("rate").problem(1.3), FieldRule("count").problem(True)
        ('not a share from 0 to 1', 'not a whole count')
        >>> FieldRule("quantity").problem("2"), FieldRule("rate", is_nullable=True).problem(None)
        (None, None)
        >>> FieldRule("quantities").problem({"EA": "2"}), FieldRule("quantities").problem("2")
        (None, 'not quantities per unit')
        """
        if value is None:
            return None if self.is_nullable else "missing"
        if self.kind == "quantities":
            return _per_unit_problem(value)
        if self.kind == "rate":
            is_share = isinstance(value, (int, float)) and not isinstance(value, bool)
            return None if is_share and 0 <= value <= 1 else "not a share from 0 to 1"
        if self.kind == "count":
            is_count = isinstance(value, int) and not isinstance(value, bool) and value >= 0
            return None if is_count else "not a whole count"
        try:
            quantity = Decimal(str(value))
        except InvalidOperation:
            return "not a quantity"
        if not quantity.is_finite():
            return "not a finite quantity"
        if quantity > 10 ** 15:
            return "a quantity outside the supported range"
        return None if quantity >= 0 else "a negative quantity"


def _per_unit_problem(value) -> str | None:
    """Why a per-unit mapping breaks the rule, or None: short unit names, positive quantities.

    >>> _per_unit_problem({"EA": "2", "KG": "0.5"}), _per_unit_problem({"EA": "0"})
    (None, 'a unit holds no positive quantity')
    """
    if not isinstance(value, dict):
        return "not quantities per unit"
    for unit, quantity in value.items():
        if not (isinstance(unit, str) and unit and len(unit) <= 16 and unit == unit.strip()):
            return "a unit name is not valid"
        problem = FieldRule("quantity").problem(quantity)
        if problem:
            return problem
        if Decimal(str(quantity)) <= 0:
            return "a unit holds no positive quantity"
    return None


@dataclass(frozen=True)
class FactContract:
    """The canonical fields a record must hold, and one cross-field rule of the record."""

    fields: Mapping[str, FieldRule]
    #: why the record's fields disagree with each other, or None
    consistency: Callable[[dict], str | None] = field(default=lambda record: None)
    #: whether the record is complete, by its own counts; a source's flag must agree with it
    completeness: Callable[[dict], bool] | None = None

    def check(self, record: Mapping) -> None:
        """Nothing for a record that keeps the contract; else AdapterUnavailable."""
        for name, rule in self.fields.items():
            if name not in record:
                raise AdapterUnavailable("contract_broken", f"{name} is missing")
            problem = rule.problem(record[name])
            if problem:
                raise AdapterUnavailable("contract_broken", f"{name} is {problem}")
        disagreement = self.consistency(dict(record))
        if disagreement:
            raise AdapterUnavailable("contract_broken", disagreement)


@dataclass(frozen=True)
class AdapterSpec:
    """One adapter: its name and version, what sources it may back and supply, and its read."""

    name: str
    version: str
    #: the source kinds it may back, so an "api" source can never read the WMS
    kinds: tuple[str, ...]
    outputs: tuple[str, ...]
    contract: FactContract
    limits: SourceLimits
    fetch: Callable[[SourceRequest], Awaitable[SourceFacts]]
    #: the supporting rows of a figure with the facts, from one snapshot (Gate 2 step J): given
    #: the request, which rows ("short" or "all") and a limit; None when the source cannot list
    rows: Callable[[SourceRequest, str, int], Awaitable["SourceRows"]] | None = None
    #: the builder (definition formula) whose figures it returns, such as "fill_rate.2"; a
    #: metric is served from it only when the metric names that builder (review of chunk 419)
    computes: str | None = None


@dataclass(frozen=True)
class SourceRows:
    """The facts and the rows that support one of their figures, read in one snapshot."""

    facts: SourceFacts
    rows: tuple[dict, ...]
    #: every supporting row, counted even when `rows` is cut at the limit
    total: int


@dataclass(frozen=True)
class AdapterResult:
    """One source's facts that passed the gate, with the adapter version that produced them."""

    record: dict
    is_complete: bool
    adapter: str
    adapter_version: str
    #: when the read ran; never shown as the data's age (first review of step N)
    read_at: datetime | None = None
    #: the source's own watermark: how recent its data is, when it says so
    fresh_at: datetime | None = None
    covered_from: datetime | None = None
    covered_to: datetime | None = None
    #: the supporting rows, for a read through `run_rows`; empty otherwise
    rows: tuple[dict, ...] = ()
    total: int | None = None
