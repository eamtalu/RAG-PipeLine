"""Load each kind's "What to do next" lists for one company from a JSON file (chunk 324).

    PYTHONPATH=. .venv/bin/python scripts/seed_issue_next_steps.py <file.json> --dry-run
    PYTHONPATH=. .venv/bin/python scripts/seed_issue_next_steps.py <file.json>

The file names the data space and the company, then the lists; a list with "site_id": null is the
company's own, used by every site without one. A list in the file replaces that list whole; an
empty "steps" removes it, so the company's list or the default shows again. Lists the file does
not name are left alone. Keep the file outside this repository: it names a customer.

    {"customer_code": "<space>", "company": "<company>",
     "lists": [{"site_id": null, "kind": "count_gap",
                "steps": [{"title": "Recount the location", "line": "Before anything is changed",
                           "action": "wms_recount_task"}]}]}

Every action must be one of app/services/advisories/next_steps.py ACTIONS. The Issues page shows
the new lists once the ADVISORIES row is next written, after the next agent run (minutes).
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from app.config.database import async_session
from app.services.advisories import next_steps

ACTOR = "script:seed_issue_next_steps"


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    # Step 1: Read the whole file first, so a typo stops the run before any list is touched
    data = json.loads(args.file.read_text())
    customer_code, company = str(data["customer_code"]), data.get("company")
    # Step 2: Replace each named list inside one transaction, so a refused list leaves every list as it was
    async with async_session() as db:
        for one in data.get("lists", []):
            stored = await next_steps.replace_list(db, customer_code, company, one.get("site_id"), str(one["kind"]),
                                                   list(one.get("steps", [])), actor=ACTOR)
            print(f"  {one.get('site_id') or 'company':<10} {one['kind']:<18} {stored} steps")
        if args.dry_run:
            await db.rollback()
            print("DRY RUN, nothing written")
        else:
            await db.commit()
            print("written")


if __name__ == "__main__":
    asyncio.run(main())
