"""Give the sign-ins written before chunk 281 the company and warehouse their WMS reply names.

    PYTHONPATH=. venv/bin/python scripts/backfill_sign_in_places.py tmp-live --days 60 --dry-run
    PYTHONPATH=. venv/bin/python scripts/backfill_sign_in_places.py tmp-live --days 60

A good sign-in whose stored reply names both `HostCompany` and `HostWarehouse` is tagged with
them and marked "wms_reply"; its fact follows. A failed sign-in, and one whose reply names
neither, is left as it is. Each tagged sign-in is then compared with the same person's next call
on the same handheld; one that disagrees loses its tag and is marked "conflict".
Safe to run again: it only tags what is still untagged.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime, timedelta, timezone

from app.config.database import async_session
from app.services.mnp_log_ingestion.pipeline import sign_in_place


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer_code")
    parser.add_argument("--days", type=int, default=60, help="how far back to look (default 60)")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    return parser


async def run(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    since = now - timedelta(days=max(1, args.days))
    async with async_session() as db:
        tagged = await sign_in_place.backfill(db, args.customer_code, since=since,
                                              dry_run=args.dry_run)
        flagged = 0
        if not args.dry_run:
            flagged = await sign_in_place.cross_check(
                db, args.customer_code, since=since, until=now - sign_in_place.NEXT_CALL_WITHIN,
                should_request_refold=False)
            await db.commit()
    word = "would tag" if args.dry_run else "tagged"
    print(f"{args.customer_code}: {word} {tagged} sign-ins from their WMS reply; "
          f"{flagged} lost the tag because the next call disagreed")
    if not args.dry_run:
        # the "logins" metric counts these sign-ins by place, so its roll-ups must be folded again
        print(f"next: PYTHONPATH=. venv/bin/python scripts/refold_rollups_by_day.py "
              f"{args.customer_code} {since.date().isoformat()} {now.date().isoformat()}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run(build_parser().parse_args())))
