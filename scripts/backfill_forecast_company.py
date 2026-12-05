"""Give the forecast rows written before chunk 284 the company they were forecast for.

    PYTHONPATH=. venv/bin/python scripts/backfill_forecast_company.py tmp-live --dry-run
    PYTHONPATH=. venv/bin/python scripts/backfill_forecast_company.py tmp-live --pause 1

A data space's old forecast rows (runs, series, accuracy, predictions) name no company. They
take one only when every settled row of the forecast's settlement in that space names the same
single company; otherwise nothing is changed and the script says why. The predictions are
tagged a few target days per transaction. Safe to stop and to run again. Run it after the
migration and before the services restart, so nobody's forecast page is empty in between.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from app.config.database import async_session
from app.services.analytics_forecast import company_backfill
from app.settings import settings


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("customer_code")
    parser.add_argument("--dry-run", action="store_true", help="count, write nothing")
    parser.add_argument("--batch-days", type=int, default=7, help="target days per transaction (default 7)")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between batches (default 1)")
    return parser


async def run(args: argparse.Namespace) -> int:
    report = await company_backfill.fill(
        async_session, args.customer_code, settings.analytics_forecast_settlement, dry_run=args.dry_run,
        batch_days=args.batch_days, pause_seconds=args.pause)
    if report.company is None:
        print(f"{args.customer_code}: nothing changed, {report.reason}")
        return 0
    word = "would give" if args.dry_run else "gave"
    print(f"{args.customer_code}: {word} company {report.company} to {report.runs} runs, {report.series} series, "
          f"{report.accuracy} accuracy rows and {report.predictions} predictions in {report.batches} batches; "
          f"{report.replaced} old rows gave way to a newer row with the company")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(run(build_parser().parse_args())))
