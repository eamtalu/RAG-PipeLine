"""The row the edge reads to know whether a person looks at test data (step 90).

USER#<id>#TESTMODE holds {space, company, name, label, since} while they are in Test and {} when
they are on live data. Written right after every switch, and by the sweep for everyone of a bound
customer, so a lost write is put right within a minute. Used by commands.py and the consumer.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import TenantCompany
from app.services.teams.mirror import ChangeTracker, MirrorWriter, envelope, write_if_changed
from app.services.test_mode.store import label_of

ROW_TYPE = "user_test_mode"


async def payload_of(db: AsyncSession, row: TeamsTestMode | None) -> dict:
    """The row's payload: what the person looks at, or {} on live data.

    (in Test on acme-test 940 "Night shift") -> {"space": "acme-test", "company": "940",
    "name": "Night shift", "label": "Test · 940", "since": "..."} ; (None) -> {}
    """
    if row is None:
        return {}
    name = await db.scalar(select(TenantCompany.name).where(
        TenantCompany.customer_code == row.test_space, TenantCompany.company == row.company))
    return {"space": row.test_space, "company": row.company, "name": name, "label": label_of(row.company),
            "since": row.started_at.isoformat()}


async def mirror_person(db: AsyncSession, writer: MirrorWriter, customer_code: str, user_object_id: str,
                        row: TeamsTestMode | None, *, tracker: ChangeTracker | None = None,
                        now: datetime | None = None) -> bool:
    """Write one person's row; whether it changed."""
    now = now or datetime.now(timezone.utc)
    env = envelope(ROW_TYPE, customer_code, user_id=user_object_id, payload=await payload_of(db, row),
                   as_of=now.isoformat(), now=now.timestamp())
    return await write_if_changed(writer, tracker, env, now=now.timestamp())


async def sweep_once(writer: MirrorWriter, *, tracker: ChangeTracker | None = None, session_factory=None) -> int:
    """Rewrite the row of everyone of every bound customer; rows that changed."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository
    from app.services import access

    changed = 0
    async with (session_factory or async_session)() as db:
        codes = sorted({b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        for code in codes:
            # the people through the access service's front door, as every outside module reads them;
            # someone invited by email has no object id until their first sign-in, so they have no row
            # yet, and sorting them in with the others would stop the sweep for the whole customer
            people = [user.object_id for user in await access.list_users(db, code) if user.object_id]
            rows = {r.user_object_id: r for r in (await db.execute(select(TeamsTestMode).where(
                TeamsTestMode.customer_code == code))).scalars()}
            for object_id in sorted(set(people) | set(rows)):
                changed += int(await mirror_person(db, writer, code, object_id, rows.get(object_id), tracker=tracker))
    return changed
