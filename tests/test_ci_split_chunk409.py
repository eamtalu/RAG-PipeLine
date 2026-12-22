"""Chunk 409: faster CI - the full suite split across parallel jobs, and a fast check per push.

The full suite (about 5,200 tests, 15 minutes in one job) is split by test file across four jobs,
each with its own Postgres, so "CI passed" still means every test passed. A fast check on every
pull-request push runs only the tests that import the changed code, plus the migration round
trip when a migration changed, so a review round gets a signal in about two minutes.
"""

from tests.ci_shards import files_for_shard
from scripts.ci_fast_tests import select_tests


# ---- the split: every file in exactly one shard, shards about equal ----

COUNTS = {"tests/test_a.py": 90, "tests/test_b.py": 40, "tests/test_c.py": 30,
          "tests/test_d.py": 25, "tests/test_e.py": 10, "tests/test_f.py": 5}


def test_every_test_file_lands_in_exactly_one_shard():
    shards = [files_for_shard(COUNTS, shards=4, shard=n) for n in (1, 2, 3, 4)]
    every = [f for shard in shards for f in shard]
    assert sorted(every) == sorted(COUNTS)


def test_shards_are_balanced_by_test_count_not_by_file_count():
    totals = [sum(COUNTS[f] for f in files_for_shard(COUNTS, shards=4, shard=n))
              for n in (1, 2, 3, 4)]
    # the 90-test file alone is one shard; the rest share the other three
    assert max(totals) == 90 and min(totals) >= 25


def test_the_split_is_the_same_whatever_order_the_files_were_collected_in():
    backwards = dict(reversed(list(COUNTS.items())))
    assert [files_for_shard(COUNTS, shards=4, shard=n) for n in (1, 2, 3, 4)] == \
        [files_for_shard(backwards, shards=4, shard=n) for n in (1, 2, 3, 4)]


def test_one_shard_is_the_whole_suite():
    assert files_for_shard(COUNTS, shards=1, shard=1) == set(COUNTS)


# ---- the fast check: the tests that import what changed ----

SOURCES = {
    "tests/test_workflow_orchestrator_chunk408.py":
        "from app.agent.orchestration.orchestrator import Orchestrator\n",
    "tests/test_agent_registry_chunk407.py":
        "from app.agent.orchestration.agents import AgentSpec\n",
    "tests/test_agent_layout_chunk153.py": "AGENT = ROOT / 'app' / 'agent'\n",
    "tests/test_stock_page_chunk350.py": "from app.services.teams import stock_page\n",
    "tests/test_settings_chunk12.py": "from app.settings import settings\n",
}


def test_a_change_in_the_orchestrator_runs_the_tests_of_its_package_and_the_layout_test():
    picked = select_tests(["app/agent/orchestration/orchestrator.py"], SOURCES)
    assert picked.tests == ["tests/test_agent_layout_chunk153.py",
                            "tests/test_agent_registry_chunk407.py",
                            "tests/test_workflow_orchestrator_chunk408.py"]
    assert not picked.needs_migration_check


def test_a_changed_test_file_runs_itself():
    picked = select_tests(["tests/test_stock_page_chunk350.py"], SOURCES)
    assert picked.tests == ["tests/test_stock_page_chunk350.py"]


def test_a_new_migration_asks_for_the_up_down_up_check():
    picked = select_tests(["alembic/versions/e5a7c9b1d3f6_workflow_state.py"], SOURCES)
    assert picked.needs_migration_check


def test_docs_only_run_nothing():
    picked = select_tests(["docs/agent-orchestrator.md", "README.md"], SOURCES)
    assert (picked.tests, picked.needs_migration_check, picked.too_wide) == ([], False, False)


def test_a_change_imported_almost_everywhere_is_left_to_the_full_suite():
    many = {f"tests/test_{i}.py": "from app.settings import settings\n" for i in range(80)}
    picked = select_tests(["app/settings.py"], many, limit=60)
    assert picked.too_wide and picked.tests == []


def test_a_deleted_test_file_is_not_asked_for():
    picked = select_tests(["tests/test_gone_chunk1.py"], SOURCES)
    assert picked.tests == []


def test_one_widely_imported_file_does_not_drop_the_tests_of_the_rest_of_the_change():
    """PR 273 also touched app/settings.py; its orchestration tests must still run."""
    many = {f"tests/test_{i}.py": "from app.settings import settings\n" for i in range(80)}
    picked = select_tests(["app/settings.py", "app/agent/orchestration/orchestrator.py"],
                          {**many, **SOURCES}, limit=60)
    assert picked.too_wide
    assert "tests/test_workflow_orchestrator_chunk408.py" in picked.tests
    assert "tests/test_0.py" not in picked.tests


def test_review_a_change_too_wide_for_the_fast_check_still_runs_the_agent_layout_tests():
    """Codex, 22 Dec 2026: app/agent/contracts.py is named by more than 60 tests, and the layout
    tests that guard the agent's boundaries were skipped with the rest."""
    many = {f"tests/test_{i}.py": "from app.agent.contracts import AgentRequest\n"
            for i in range(80)}
    picked = select_tests(["app/agent/contracts.py"], {**many, **SOURCES}, limit=60)
    assert picked.too_wide
    assert picked.tests == ["tests/test_agent_layout_chunk153.py"]


def test_review_a_change_to_the_ci_itself_runs_the_migration_check_so_it_is_exercised():
    for path in (".github/workflows/tests.yml", "scripts/ci_fast_tests.py"):
        assert select_tests([path], SOURCES).needs_migration_check
