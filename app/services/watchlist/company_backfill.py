"""Give the watches stored before chunk 290 their company, where that can be verified.

A watch belongs to the company that was enabled when it was added. The watches stored before
that carry none. The active ones take the data space's enabled company only when that is the
single company every stored call of the space names, so there is no other company such a watch
could have been about. An ended watch is left as it is (the owner's decision, 5 Dec 2026). Used by scripts/backfill_watch_company.py.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import access


async def only_company(db: AsyncSession, customer_code: str) -> str | None:
    """The data space's one enabled company, when no stored call names another; else None.

    (701 enabled, calls name 701 or nothing) -> "701" ; (calls also name 702) -> None ;
    (no company enabled, or two) -> None
    """
    enabled, _recorded = await access.company_census(db, customer_code)
    if len(enabled) != 1:
        return None
    named = [company for (company,) in (await db.execute(text(
        "SELECT DISTINCT company FROM analytics_facts "
        "WHERE customer_code = :cc AND company IS NOT NULL LIMIT 3"), {"cc": customer_code})).all()]
    return enabled[0] if named in ([], [enabled[0]]) else None


async def fill(db: AsyncSession, customer_code: str, *, dry_run: bool = False) -> tuple[str | None, int]:
    """Tag the untagged active watches of the data space; (the company, how many). Does NOT
    commit.

    (1 active and 7 ended old watches, 915 the only company) -> ("915", 1) ;
    (two companies in the data) -> (None, 0)
    """
    company = await only_company(db, customer_code)
    if company is None:
        return None, 0
    if dry_run:
        return company, int(await db.scalar(text(
            "SELECT count(*) FROM watches WHERE customer_code = :cc AND company IS NULL "
            "AND status = 'active'"),
            {"cc": customer_code}) or 0)
    result = await db.execute(text(
        "UPDATE watches SET company = :company WHERE customer_code = :cc AND company IS NULL "
        "AND status = 'active'"),
        {"cc": customer_code, "company": company})
    return company, int(result.rowcount or 0)
