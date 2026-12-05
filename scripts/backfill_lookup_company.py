"""Give the lookup values stored before chunk 292 the company of the calls that told them.

    PYTHONPATH=. venv/bin/python scripts/backfill_lookup_company.py tmp-live --dry-run
    PYTHONPATH=. venv/bin/python scripts/backfill_lookup_company.py tmp-live --pause 1

A data space's old lookup values (a delivery's customer, an item's description, a pick line's
delivery) name no company, and a company does not read a value with no company. They take one
only when every stored call of the methods the lookups read names the same single company;
otherwise nothing is changed and the script says so. Tagged a batch per transaction. Safe to
stop and to run again. Run it after the migration and before the services restart, so no page
loses its customer names or expected lines in between.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config.database import async_session
from app.services.analytics import lookup_company_backfill as backfill


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer_code")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    parser.add_argument("--batch-rows", type=int, default=backfill.BATCH_ROWS, help="values per transaction")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between batches (default 1)")
    return parser


async def run(args: argparse.Namespace) -> int:
    cc = args.customer_code
    async with async_session() as db:
        untagged = await backfill.untagged_count(db, cc)
        company = await backfill.only_company(db, cc)
    if company is None:
        print(f"{cc}: nothing changed, the stored calls do not all name one company ({untagged} values untagged)")
        return 0
    if args.dry_run:
        print(f"{cc}: would give company {company} to {untagged} lookup values")
        return 0
    tagged = batches = 0
    while True:
        # Step 1: One short transaction per batch, so the live fold is never kept waiting on a
        # long lock and a stop loses nothing
        async with async_session() as db:
            done = await backfill.tag_batch(db, cc, company, limit=args.batch_rows)
            await db.commit()
        if not done:
            break
        tagged, batches = tagged + done, batches + 1
        await asyncio.sleep(args.pause)
    print(f"{cc}: gave company {company} to {tagged} of {untagged} lookup values in {batches} batches")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run(build_parser().parse_args())))
