"""The database adapter: approved queries or views only, read-only and bounded (chunk 414).

A query is reviewed code, never written by a model: its SQL is fixed, it takes only the trusted
tenant, places and window as parameters, and its rows are turned into canonical facts by a named
function. Raw SQL does not inherit the scoped reader's ORM filters, so a query must bind the
scope itself: it names `:warehouses` and `:companies`, the person's (company, warehouse) pairs as
two parallel arrays (a company of NULL reads every company), and is refused when built if it does
not (first review of step N). The read runs in the caller's session, in one read-only snapshot,
inside an outer `LIMIT` of one row over the limit: a read over the limit is partial, never a
smaller number, and the database never returns more than that.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Mapping, Sequence

from sqlalchemy import TextClause, text

from app.services.report_builders import fill_rate
from app.services.source_adapters.canonical import FILL_RATE_CONTRACT
from app.services.source_adapters.contract import (
    AdapterSpec,
    AdapterUnavailable,
    FactContract,
    SourceFacts,
    SourceLimits,
    SourceRequest,
)


@dataclass(frozen=True)
class ApprovedQuery:
    """One reviewed query: its fixed SQL and how its rows become a canonical record."""

    name: str
    version: str
    sql: TextClause
    to_facts: Callable[[Sequence[Mapping], SourceRequest], SourceFacts]


def pick_lines_to_fill_rate(rows: Sequence[Mapping], request: SourceRequest) -> SourceFacts:
    """Rows of (expected, picked) as the fill-rate facts, by the builder's one formula.

    ([{expected 10, picked 8}, {expected 10, picked 12}]) -> fill 0.9, lines in full 0.5
    """
    lines = [fill_rate.PickLineFact(
        expected=None if row["expected"] is None else Decimal(str(row["expected"])),
        picked=Decimal(str(row["picked"]))) for row in rows]
    report = fill_rate.report_from_lines(lines, site_id=request.site, start=request.start,
                                         end=request.end, source="database")
    # the query keeps no watermark, so the data's age is not claimed (first review of step N)
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete)


#: the parameters a query must name so that the read is limited to the person's scope
SCOPE_PARAMETERS = frozenset({"warehouses", "companies"})


def bounded(sql: TextClause) -> TextClause:
    """The approved SQL inside an outer LIMIT, so the database stops at the row limit.

    >>> str(bounded(text("SELECT 1 AS x")))
    'SELECT * FROM (SELECT 1 AS x) AS approved LIMIT :row_limit'
    """
    return text(f"SELECT * FROM ({sql.text}) AS approved LIMIT :row_limit")


def spec_of(query: ApprovedQuery, *, outputs: tuple[str, ...],
            contract: FactContract = FILL_RATE_CONTRACT,
            limits: SourceLimits = SourceLimits(timeout_seconds=20)) -> AdapterSpec:
    """The adapter that runs one approved query; a query that does not bind the scope is
    refused here, before it can ever run (ValueError)."""
    named = set(query.sql.compile().params)
    if not SCOPE_PARAMETERS <= named:
        raise ValueError(f"approved query {query.name} must bind :warehouses and :companies")
    sql = bounded(query.sql)

    async def fetch(request: SourceRequest) -> SourceFacts:
        # Step 1: Bind only trusted values, the scope's pairs among them, so that nothing a
        # model wrote can reach the SQL and another company's rows under the same warehouse
        # code are never read.
        if not request.places:
            raise AdapterUnavailable("scope_unenforceable", "the scope names no warehouse")
        offered = {"customer_code": request.customer_code, "site": request.site,
                   "warehouses": [warehouse for _, warehouse in request.places],
                   "companies": [company for company, _ in request.places],
                   "start": request.start, "end": request.end,
                   "row_limit": limits.max_rows + 1}
        async with request.session_factory() as db:
            # Step 2: Read in one read-only snapshot, so the rows agree with each other.
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                                   "postgresql_readonly": True})
            rows = (await db.execute(
                sql, {k: v for k, v in offered.items() if k in named | {"row_limit"}}
            )).mappings().all()
        # Step 3: Refuse a read over the row limit, otherwise a cut read would be a smaller
        # number.
        if len(rows) > limits.max_rows:
            raise AdapterUnavailable("partial", f"more than {limits.max_rows} rows")
        return query.to_facts(rows, request)

    return AdapterSpec(name=query.name, version=query.version, kinds=("database",),
                       outputs=outputs, contract=contract, limits=limits, fetch=fetch)
