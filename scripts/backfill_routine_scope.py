"""Give the routines saved before chunk 296 the company and site their owner names.

    PYTHONPATH=. venv/bin/python scripts/backfill_routine_scope.py tmp-live --company 915 --site BRI --dry-run
    PYTHONPATH=. venv/bin/python scripts/backfill_routine_scope.py tmp-live --company 915 --site BRI

Every routine of the data space with no saved scope takes the company and the one site given.
Its status, its clock and its destination are left exactly as they are: a paused or stopped
routine is not resumed. One short transaction. Safe to run again.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config.database import async_session
from app.services.tasks import scope_backfill


async def run(args: argparse.Namespace) -> int:
    async with async_session() as db:
        count = await scope_backfill.fill(db, args.customer_code, company=args.company, site_id=args.site,
                                          dry_run=args.dry_run)
        await db.commit()
    word = "would tag" if args.dry_run else "tagged"
    print(f"{args.customer_code}: {word} {count} routines with company {args.company}, site {args.site}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer_code")
    parser.add_argument("--company", required=True)
    parser.add_argument("--site", required=True)
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    sys.exit(asyncio.run(run(parser.parse_args())))
