"""The database adapter: approved queries or views only, read-only and bounded (chunk 414).

A query is reviewed code, never written by a model: its SQL is fixed and takes no parameters,
and its rows are turned into canonical facts by a named function. Raw SQL does not inherit the
scoped reader's ORM filters, so the adapter binds the scope itself, around the query, and a query
never binds it (second review of step N): the query exposes the columns `customer_code`,
`company`, `warehouse` and `at`, and the adapter keeps only the tenant's rows of the person's
(company, warehouse) pairs (a pair with no company reads every company of that warehouse) with
`at` in the window. A query that names a parameter of its own is refused when built.

The read runs in the caller's session, in one read-only snapshot, inside an outer `LIMIT` of one
row over the limit: a read over the limit is partial, never a smaller number, and the database
never returns more than that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Mapping, Sequence

from sqlalchemy import TextClause, text

from app.services.report_builders import FILL_RATE_BUILDER, fill_rate
from app.services.source_adapters.canonical import FILL_RATE_CONTRACT, pick_line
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
    """Rows of (expected, picked, unit) as the fill-rate facts, by the builder's one formula; a
    row without a unit is "unknown" (chunk 419).

    ([{expected 10, picked 8, EA}, {expected 10, picked 12, EA}]) -> fill 0.9, lines in full
    0.5, units short {EA: 2}
    """
    # each quantity must be finite and not negative, or the read is refused (second review)
    lines = [pick_line(row["expected"], row["picked"], row.get("unit")) for row in rows]
    report = fill_rate.report_from_lines(lines, site_id=request.site, start=request.start,
                                         end=request.end, source="database")
    # the query keeps no watermark, so the data's age is not claimed (first review of step N)
    return SourceFacts(record=report.to_record(), is_complete=report.is_complete)


def bounded(sql: TextClause) -> TextClause:
    """The approved SQL inside the scope the adapter binds and an outer LIMIT.

    >>> sql = str(bounded(text("SELECT 1 AS x")))
    >>> sql.startswith("SELECT approved.* FROM (SELECT 1 AS x) AS approved"), sql.endswith(
    ...     "LIMIT :row_limit")
    (True, True)
    >>> "approved.customer_code = :customer_code" in sql, "scope.company IS NULL" in sql
    (True, True)
    """
    # EXISTS tests membership without joining, so a pair listed twice, or a pair beside "every
    # company" of the same warehouse, never counts a row twice (third review of step N)
    return text(
        f"SELECT approved.* FROM ({sql.text}) AS approved\n"
        "WHERE approved.customer_code = :customer_code AND approved.at >= :start "
        "AND approved.at < :end\n"
        "AND EXISTS (SELECT 1 FROM unnest(CAST(:warehouses AS text[]), "
        "CAST(:companies AS text[])) AS scope(warehouse, company)\n"
        "WHERE approved.warehouse = scope.warehouse\n"
        "AND (scope.company IS NULL OR approved.company = scope.company))\n"
        "LIMIT :row_limit")


def spec_of(query: ApprovedQuery, *, outputs: tuple[str, ...],
            contract: FactContract = FILL_RATE_CONTRACT,
            limits: SourceLimits = SourceLimits(timeout_seconds=20),
            computes: str | None = FILL_RATE_BUILDER) -> AdapterSpec:
    """The adapter that runs one approved query; a query that binds a parameter of its own is
    refused here, before it can ever run (ValueError), because the scope is the adapter's."""
    if query.sql.compile().params:
        raise ValueError(f"approved query {query.name} must take no parameters")
    sql = bounded(query.sql)

    async def fetch(request: SourceRequest) -> SourceFacts:
        # Step 1: Bind only trusted values, the scope's pairs among them, so that nothing a
        # model wrote can reach the SQL and another company's rows under the same warehouse
        # code are never read.
        if not request.places:
            raise AdapterUnavailable("scope_unenforceable", "the scope names no warehouse")
        bound = {"customer_code": request.customer_code,
                 "warehouses": [warehouse for _, warehouse in request.places],
                 "companies": [company for company, _ in request.places],
                 "start": request.start, "end": request.end, "row_limit": limits.max_rows + 1}
        async with request.session_factory() as db:
            # Step 2: Read in one read-only snapshot, so the rows agree with each other.
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ",
                                                   "postgresql_readonly": True})
            rows = (await db.execute(sql, bound)).mappings().all()
        # Step 3: Refuse a read over the row limit, otherwise a cut read would be a smaller
        # number.
        if len(rows) > limits.max_rows:
            raise AdapterUnavailable("partial", f"more than {limits.max_rows} rows")
        return query.to_facts(rows, request)

    return AdapterSpec(name=query.name, version=query.version, kinds=("database",),
                       outputs=outputs, contract=contract, limits=limits, fetch=fetch,
                       computes=computes)
