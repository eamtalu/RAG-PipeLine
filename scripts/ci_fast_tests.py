"""The fast CI check: pick the tests a pull request's change touches.

Reads the changed paths (one per line on stdin, from `git diff --name-only`) and selects:

- every test file that imports the changed code's package (`app/agent/orchestration/x.py`
  selects the tests that mention `app.agent.orchestration`);
- the agent layout tests for any change under `app/agent/`, because they guard its boundaries;
- a changed test file itself;
- the migration round trip (upgrade, downgrade to the base branch's head, upgrade) when a
  migration or a model changed, or the CI workflow or this script, so the check is exercised.

A changed file imported by more than `limit` test files is left to the full suite, which runs on
the same push in parallel jobs; the rest of the change is still checked. In GitHub Actions the
choice is written to $GITHUB_OUTPUT as `tests` and `migration`.

Run by hand: git diff --name-only origin/main...HEAD | python scripts/ci_fast_tests.py
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Mapping

#: more importers than this and the fast check would be most of the suite
FAST_LIMIT = 60
LAYOUT_TESTS_PREFIX = "tests/test_agent_layout_"
MIGRATION_PATHS = ("alembic/versions/", "app/persistence/models/")
#: a change to the checks themselves runs the migration check too, so it is exercised
CI_PATHS = (".github/workflows/tests.yml", "scripts/ci_fast_tests.py")


@dataclass
class FastSelection:
    tests: list[str] = field(default_factory=list)
    needs_migration_check: bool = False
    #: the change is imported too widely for a fast check; the full suite covers it
    too_wide: bool = False


def select_tests(
    changed: Iterable[str], sources: Mapping[str, str], *, limit: int = FAST_LIMIT
) -> FastSelection:
    """The tests and checks the fast job runs for these changed paths.

    (["app/agent/orchestration/orchestrator.py"]) -> the orchestration tests and the layout
    tests ; (["docs/x.md"]) -> nothing ; (["app/settings.py"] imported by 80 tests) -> too_wide
    """
    selection = FastSelection()
    own_tests: set[str] = set()
    importers: set[str] = set()
    for path in changed:
        # Step 1: A changed test runs itself; a deleted one is not asked for.
        if path.startswith("tests/") and path.endswith(".py"):
            if path in sources:
                own_tests.add(path)
            continue
        if path.startswith(MIGRATION_PATHS) or path in CI_PATHS:
            selection.needs_migration_check = True
        if not (path.startswith("app/") and path.endswith(".py")):
            continue
        # Step 2: Select the tests that name the changed module's package, because those are
        # the ones most likely to break; the full suite covers what they import indirectly.
        needle = _package_of(path)
        found = {test for test, text in sources.items() if needle in text}
        # Step 3: Always run the layout tests for agent code, before any limit, because they
        # guard the agent package's boundaries and take a second.
        if path.startswith("app/agent/"):
            importers.update(test for test in sources if test.startswith(LAYOUT_TESTS_PREFIX))
        # Step 4: Leave a file imported almost everywhere to the full suite, but only that
        # file, because a fast check that runs most of the suite is no longer fast.
        if len(found) > limit:
            selection.too_wide = True
            continue
        importers.update(found)
    selection.tests = sorted(own_tests | importers)
    return selection


def _package_of(path: str) -> str:
    """The dotted name tests use for the changed code.

    >>> _package_of("app/agent/orchestration/orchestrator.py")
    'app.agent.orchestration'
    >>> _package_of("app/settings.py")
    'app.settings'
    """
    parts = path[: -len(".py")].split("/")
    if len(parts) == 2:  # a module right under app/
        return ".".join(parts)
    return ".".join(parts[:-1])


def main() -> None:
    """Read the changed paths, print the choice, and hand it to the workflow."""
    changed = [line.strip() for line in sys.stdin if line.strip()]
    sources = {path.as_posix(): path.read_text(encoding="utf-8", errors="replace")
               for path in sorted(Path("tests").rglob("test_*.py"))}
    selection = select_tests(changed, sources)
    print(f"changed: {len(changed)} paths; fast tests: {len(selection.tests)}; "
          f"migration check: {selection.needs_migration_check}; "
          f"left to the full suite: {selection.too_wide}")
    for test in selection.tests:
        print(f"  {test}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"tests={' '.join(selection.tests)}\n")
            handle.write(f"migration={'true' if selection.needs_migration_check else 'false'}\n")


if __name__ == "__main__":
    main()
