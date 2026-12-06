"""Give a test space its live space's analytics rules, built from the test space's own data.

    PYTHONPATH=. venv/bin/python scripts/copy_test_rules.py tmp-test --dry-run
    PYTHONPATH=. venv/bin/python scripts/copy_test_rules.py tmp-test

Copies the lookups, settlements, field meanings and metrics the test space lacks from the live space
it is linked to (`customers.test_of`); a rule the test space already has is never changed. The new
lookups and settlements are filled from the test space's facts at once. `--dry-run` does the whole
copy and rolls it back. Chunk 305; the rules are in app/services/test_mode/rules.py.
"""

from __future__ import annotations

import argparse
import asyncio

from app.config.database import async_session
from app.services.test_mode import rules

ACTOR = "script:copy_test_rules"


def _print(report: rules.RulesCopy, *, is_dry_run: bool) -> None:
    """The report, one line per kind, then what the new rules built."""
    print("DRY RUN, nothing written" if is_dry_run else "written")
    for kind in rules.KINDS:
        print(f"  {kind:<12} copied {report.copied[kind]} same {report.same[kind]} "
              f"different (left alone) {report.different[kind]}")
    for name, problems in report.refused.items():
        print(f"  refused {name}: {'; '.join(problems)}")
    print(f"  settled keys {report.settled}  lookup values observed {report.harvested}")


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("test_space")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    async with async_session() as db:
        report = await rules.copy_from_live(db, args.test_space, actor=ACTOR, should_commit=not args.dry_run)
    _print(report, is_dry_run=args.dry_run)


if __name__ == "__main__":
    asyncio.run(main())
