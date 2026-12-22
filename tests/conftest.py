"""Shared pytest fixtures.

`db` yields an AsyncSession bound to a single connection whose outer transaction is rolled back at
the end of each test, so tests share the real Postgres (from settings.database_url) without leaving
any rows behind. Tests use `flush()` (not `commit()`) to exercise INSERT/defaults within that
transaction.
"""

import os
import sys

# Ensure `app` is importable when pytest is invoked from the repo root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import uuid

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.settings import settings
from app.config.database import async_session, engine as app_engine
from app.persistence.models.log_ssh_source import LogSshSource


@pytest_asyncio.fixture(autouse=True)
async def _dispose_app_engine():
    """The app's module-level pooled engine (used by code-under-test via async_session / _host_lock)
    would otherwise reuse a connection bound to a previous test's event loop -> asyncpg's
    'another operation is in progress'. Dispose it after every test so the next test gets fresh
    connections on its own loop."""
    yield
    await app_engine.dispose()


@pytest_asyncio.fixture
async def committed_source():
    """A LogSshSource actually COMMITTED to the DB (so code that opens its own session can see it and
    satisfy the checkpoint FK). Unique host per test so per-host advisory locks never collide across
    tests. Deleted in teardown (checkpoints cascade)."""
    src = LogSshSource(
        customer_code="TEST_CHUNK2", name=f"src-{uuid.uuid4().hex[:8]}",
        host=f"h-{uuid.uuid4().hex[:6]}.example", username="svc", remote_log_dir="C:/logs",
    )
    async with async_session() as s:
        s.add(src)
        await s.commit()
        await s.refresh(src)
    sid = src.id
    try:
        yield src
    finally:
        async with async_session() as s:
            await s.execute(delete(LogSshSource).where(LogSshSource.id == sid))
            await s.commit()


@pytest_asyncio.fixture
async def db():
    # Fresh NullPool engine per test: pytest-asyncio uses a new event loop per test, and a pooled
    # asyncpg connection bound to a previous loop raises "another operation is in progress" when
    # reused. A per-test engine keeps each connection on its own loop; the outer transaction is
    # rolled back so the shared DB stays clean.
    eng = create_async_engine(settings.database_url, poolclass=NullPool)
    conn = await eng.connect()
    trans = await conn.begin()
    session = AsyncSession(bind=conn, expire_on_commit=False)
    try:
        yield session
    finally:
        await session.close()
        await trans.rollback()
        await conn.close()
        await eng.dispose()


# --- notification test tenants ------------------------------------------------------------------
#: Customer codes used by the notification test modules. Chunk 36 made notifications a PER-TENANT
#: switch (`customers.notifications_enabled`), so a rule whose tenant is absent or switched off is
#: correctly ignored by the engine, the drain and the retention position.
#:
#: These modules predate the column and insert rules directly by `customer_code`, without a
#: `customers` row. Production cannot reach that state — rules are only created through an endpoint
#: that validates against the customer registry — so registering them here restores the production
#: precondition rather than papering over the gate. Chunk 36's own tests exercise the OFF case.
_NOTIFICATION_TEST_TENANTS = (
    "test_chunk28", "test_chunk29", "test_chunk30",
    "test_chunk31_a", "test_chunk31_b", "test_chunk32", "test_chunk34", "test_chunk34_n", "test_chunk34_n2", "test_chunk34_r",
)


@pytest.fixture(autouse=True, scope="session")
def _register_notification_test_tenants():
    """Give every notification test module a registered tenant with notifications switched on.

    Deliberately a SYNC fixture driving its own `asyncio.run` over a NullPool engine, rather than an
    async session-scoped one. pytest-asyncio gives each test a fresh event loop, so a session-scoped
    async fixture outlives the loop its connection was opened on and its teardown then fails with
    "attached to a different loop" - the same hazard the `db` fixture above documents. Holding nothing
    across the boundary avoids it entirely.
    """
    import asyncio
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from app.persistence.models.customer import Customer

    async def _seed():
        eng = create_async_engine(settings.database_url, poolclass=NullPool)
        try:
            async with AsyncSession(bind=eng) as s:
                for code in _NOTIFICATION_TEST_TENANTS:
                    await s.execute(
                        pg_insert(Customer)
                        .values(customer_code=code, name=code, active=True,
                                notifications_enabled=True)
                        .on_conflict_do_update(index_elements=[Customer.customer_code],
                                               set_={"notifications_enabled": True}))
                await s.commit()
        finally:
            await eng.dispose()

    asyncio.run(_seed())


# --- the secrets store ------------------------------------------------------------------------------
#: A fixed master key for the whole run, so endpoints that seal a webhook URL work in tests exactly as
#: they do in production. Not a real key: tests never leave this machine.
_TEST_MASTER_KEY = "test1=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.fixture(autouse=True)
def _configured_secrets_store(monkeypatch):
    if not settings.secrets_master_keys:
        monkeypatch.setattr(settings, "secrets_master_keys", _TEST_MASTER_KEY)
        monkeypatch.setattr(settings, "secrets_active_key_id", "test1")


# --- fixed dates and the source retention ---------------------------------------------------
@pytest.fixture
def source_still_kept(monkeypatch):
    """For tests that plant transactions on a fixed date and treat it as today.

    Since chunk 235 the fact writer does not withdraw a fact whose source is older than the source
    retention, and a fixed date falls behind it as the calendar moves on. A test about a deleted
    or merged transaction asks for this so its source counts as still kept.
    """
    monkeypatch.setattr(settings, "log_partition_retention_days", 100_000)


@pytest.fixture(autouse=True)
def _empty_stock_drill_down_memory():
    """The Stock drill-downs remember what every writer last stored (chunk 353), in the process.
    A test starts with an empty store, so it must start with an empty memory too, or its first
    write would be skipped as unchanged."""
    from app.services.teams import stock_extra

    stock_extra.forget_writes()


def pytest_collection_modifyitems(config, items):
    """Keep only this CI shard's test files when CI_SHARDS is set (chunk 409).

    (CI_SHARDS=4, CI_SHARD=2) -> the second quarter of the files by test count ; unset -> all
    """
    shards = int(os.environ.get("CI_SHARDS", "1"))
    if shards <= 1:
        return
    from tests.ci_shards import files_for_shard

    # Step 1: Count tests per file from what was collected, so every job computes the same
    # split from the same collection.
    counts: dict[str, int] = {}
    for item in items:
        path = item.nodeid.split("::", 1)[0]
        counts[path] = counts.get(path, 0) + 1
    mine = files_for_shard(counts, shards=shards, shard=int(os.environ["CI_SHARD"]))
    # Step 2: Deselect the other shards' tests, reported as deselected so the summary adds up.
    kept = [item for item in items if item.nodeid.split("::", 1)[0] in mine]
    dropped = [item for item in items if item.nodeid.split("::", 1)[0] not in mine]
    if dropped:
        config.hook.pytest_deselected(items=dropped)
    items[:] = kept
