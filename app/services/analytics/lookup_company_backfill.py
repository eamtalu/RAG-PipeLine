"""Give the lookup values stored before chunk 292 their company, where that can be verified.

A lookup value belongs to the WMS company of the call that told it. The values stored before
that carry none, and a company session does not read a value with no company. They are tagged
only when it is certain whose they are: every stored call that could have told a value (one that
carries the key of a lookup source) names one and the same company. Otherwise they stay untagged, and a re-harvest (the lookup's own backfill)
writes tagged values beside them from the calls that still exist. Used by
scripts/backfill_lookup_company.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


@dataclass(frozen=True)
class Report:
    """What one backfill found and did."""

    company: str | None
    untagged: int
    tagged: int


#: The fact columns a lookup source may name as its key; any other name is an attribute.
_KEY_COLUMNS = ("delivery_number", "item_number", "lot_number", "user_name", "warehouse", "transaction_name")


async def only_company(db: AsyncSession, customer_code: str) -> str | None:
    """The one company named by every stored call that could have told a lookup value, or None
    when there is not exactly one.

    (every such call names 701) -> "701" ; (701 and 702) -> None ; (701 and one with no company
    that carries a key) -> None ; (701 and a failed call with no company and no key) -> "701",
    because a call without the key told no value ; (no calls) -> None
    """
    # Step 1: The sources the data space's lookups read: (method, key field, read from a list)
    sources = (await db.execute(text(
        "SELECT DISTINCT s->>'method', s->>'key_field', coalesce((s->>'list')::boolean, false) "
        "FROM analytics_lookups l, jsonb_array_elements(l.attributes) a, "
        "     jsonb_array_elements(a->'sources') s WHERE l.customer_code = :cc"),
        {"cc": customer_code})).all()
    found: set[str | None] = set()
    for method, key_field, is_list in sources:
        # Step 2: Only a call that carries the source's key can have told a value. A list source
        # keeps its key inside the response entries, not on the fact, so every call of it counts
        if is_list:
            carries_key = "TRUE"
        elif key_field in _KEY_COLUMNS:
            carries_key = f"nullif(f.{key_field}, '') IS NOT NULL"
        else:
            carries_key = "nullif(f.attributes ->> :key, '') IS NOT NULL"
        rows = (await db.execute(text(
            "SELECT DISTINCT f.company FROM analytics_facts f "
            f"WHERE f.customer_code = :cc AND f.method = :method AND {carries_key} LIMIT 3"),
            {"cc": customer_code, "method": method, "key": (key_field or "").removeprefix("attr:")})).all()
        found.update(company for (company,) in rows)
        if len(found) > 1:
            return None
    return next(iter(found)) if len(found) == 1 and None not in found else None


#: How many values one statement tags; about a second of work on the live server's disk.
BATCH_ROWS = 20_000


async def tag_batch(db: AsyncSession, customer_code: str, company: str, *, limit: int = BATCH_ROWS) -> int:
    """Tag up to `limit` untagged values with the company; how many were tagged. Does NOT commit.

    (45,000 untagged, limit 20,000) -> 20000, then 20000, then 5000, then 0
    """
    # A value already told again with the company keeps its tagged row; the untagged twin stays
    # as it is, which no company session reads, rather than be deleted with its history
    result = await db.execute(text(
        "UPDATE analytics_lookup_values SET company = :company WHERE id IN ("
        "  SELECT o.id FROM analytics_lookup_values o "
        "  WHERE o.customer_code = :cc AND o.company IS NULL AND NOT EXISTS ("
        "    SELECT 1 FROM analytics_lookup_values n WHERE n.customer_code = o.customer_code "
        "    AND n.company = :company AND n.lookup = o.lookup AND n.key = o.key "
        "    AND n.attribute = o.attribute AND n.valid_from = o.valid_from) LIMIT :limit)"),
        {"cc": customer_code, "company": company, "limit": limit})
    return int(result.rowcount or 0)


async def untagged_count(db: AsyncSession, customer_code: str) -> int:
    return int(await db.scalar(text(
        "SELECT count(*) FROM analytics_lookup_values WHERE customer_code = :cc AND company IS NULL"),
        {"cc": customer_code}) or 0)


async def fill(db: AsyncSession, customer_code: str, *, dry_run: bool = False) -> Report:
    """Tag the data space's untagged lookup values with its one company, in one transaction (the
    script commits per batch instead). Does NOT commit.

    (290,000 untagged values, every call names 915) -> Report("915", 290000, 290000) ;
    (calls of two companies) -> Report(None, 290000, 0), nothing written ; (dry run) -> counts only
    """
    untagged = await untagged_count(db, customer_code)
    company = await only_company(db, customer_code)
    if company is None or not untagged:
        return Report(company, untagged, 0)
    if dry_run:
        return Report(company, untagged, untagged)
    tagged = 0
    while batch := await tag_batch(db, customer_code, company):
        tagged += batch
    return Report(company, untagged, tagged)
