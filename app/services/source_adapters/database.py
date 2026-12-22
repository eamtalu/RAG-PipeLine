"""The database adapter: approved queries or views only, read-only and bounded (chunk 414).

A query is reviewed code, never written by a model: its SQL is fixed, it takes only the trusted
tenant, places and window as parameters, and its rows are turned into canonical facts by a named
function. The read runs in the caller's session (the person's scoped reader), in one read-only
snapshot, and fetches one row more than its limit: a read over the limit is partial, never a
smaller number.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Mapping, Sequence

from sqlalchemy import TextClause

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
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete,
                       fresh_at=request.now)


def spec_of(query: ApprovedQuery, *, outputs: tuple[str, ...],
            contract: FactContract = FILL_RATE_CONTRACT,
            limits: SourceLimits = SourceLimits(timeout_seconds=20)) -> AdapterSpec:
    """The adapter that runs one approved query."""

    async def fetch(request: SourceRequest) -> SourceFacts:
        # Step 1: Bind only the trusted values the query names, so that nothing a model wrote
        # can reach the SQL.
        offered = {"customer_code": request.customer_code, "site": request.site,
                   "warehouses": [w for _, w in request.places], "start": request.start,
                   "end": request.end, "row_limit": limits.max_rows + 1}
        named = set(query.sql.compile().params)
        async with request.session_factory() as db:
            # Step 2: Read in one read-only snapshot, so the rows agree with each other.
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                                   "postgresql_readonly": True})
            rows = (await db.execute(
                query.sql, {k: v for k, v in offered.items() if k in named})).mappings().all()
        # Step 3: Refuse a read over the row limit, otherwise a cut read would be a smaller
        # number.
        if len(rows) > limits.max_rows:
            raise AdapterUnavailable("partial", f"more than {limits.max_rows} rows")
        return query.to_facts(rows, request)

    return AdapterSpec(name=query.name, version=query.version, kinds=("database",),
                       outputs=outputs, contract=contract, limits=limits, fetch=fetch)
