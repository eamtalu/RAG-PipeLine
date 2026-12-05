"""Give the watches stored before chunk 290 the company they were about.

    PYTHONPATH=. venv/bin/python scripts/backfill_watch_company.py tmp-live --dry-run
    PYTHONPATH=. venv/bin/python scripts/backfill_watch_company.py tmp-live

An active watch stored before watches carried a company takes the data space's enabled company
only when that is the single company every stored call of the space names. Ended watches are
left as they are. Otherwise nothing is changed and the script says so. One short transaction. Safe to run again.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config.database import async_session
from app.services.watchlist import company_backfill


async def run(customer_code: str, dry_run: bool) -> int:
    async with async_session() as db:
        company, count = await company_backfill.fill(db, customer_code, dry_run=dry_run)
        await db.commit()
    if company is None:
        print(f"{customer_code}: nothing changed, the space does not have one enabled company that is "
              "the only company its calls name")
        return 0
    print(f"{customer_code}: {'would give' if dry_run else 'gave'} company {company} to {count} active watches")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer_code")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.customer_code, args.dry_run)))
