"""Splitting the suite across parallel CI jobs: which test files one shard runs.

`.github/workflows/tests.yml` runs the suite as four jobs, each with its own Postgres, and sets
CI_SHARD and CI_SHARDS; `conftest.py` keeps only this shard's files. Files are shared out by
their number of tests, largest first, each to the emptiest shard, so the jobs end close
together; a file is never split, so tests that share a module's fixtures stay together.
"""

from __future__ import annotations

from typing import Mapping


def files_for_shard(counts: Mapping[str, int], *, shards: int, shard: int) -> set[str]:
    """The test files shard number `shard` (1 to `shards`) runs, balanced by test count.

    >>> sorted(files_for_shard({"a.py": 9, "b.py": 5, "c.py": 4}, shards=2, shard=2))
    ['b.py', 'c.py']
    >>> files_for_shard({"a.py": 9}, shards=1, shard=1)
    {'a.py'}
    """
    # Step 1: Order the files the same way in every job, largest first, so that each job
    # computes the same split without talking to the others.
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    # Step 2: Give each file to the shard with the fewest tests so far, so the jobs finish
    # close together instead of waiting for one long shard.
    loads = [0] * shards
    owners: dict[str, int] = {}
    for path, count in ordered:
        emptiest = loads.index(min(loads))
        loads[emptiest] += count
        owners[path] = emptiest + 1
    return {path for path, owner in owners.items() if owner == shard}
