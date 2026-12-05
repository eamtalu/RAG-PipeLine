"""Give the routines saved before chunk 296 a company and a site, as their data space's owner
names them. Nothing else on a routine is touched: not its status, its clock or its destination.
Used by scripts/backfill_routine_scope.py.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.notification_group import NotificationGroup
from app.persistence.models.task import TeamsTask
from app.persistence.repositories.site_repository import SiteRepository


async def fill(db: AsyncSession, customer_code: str, *, company: str, site_id: str,
               dry_run: bool = False) -> int:
    """Tag every routine of the data space that has no saved scope; how many. Does NOT commit.
    ValueError for a site the data space does not have.

    (6 untagged routines, "915", "BRI") -> 6, each now company 915 and site BRI ; (dry run) -> 6
    """
    # Step 1: Refuse a site that is not one of the data space's, otherwise the routines would be
    # saved for a place nobody can read
    known = {s.site_id for s in await SiteRepository(db).list_active(customer_code)}
    if site_id not in known:
        raise ValueError(f"{customer_code} has no active site {site_id!r}")
    rows = list((await db.execute(select(TeamsTask).where(
        TeamsTask.customer_code == customer_code, TeamsTask.company.is_(None),
        TeamsTask.site_ids.is_(None)))).scalars())
    if dry_run:
        return len(rows)
    # Step 2: Only the scope is written; a paused or stopped routine stays paused or stopped
    for task in rows:
        task.company, task.site_ids, task.site_id = company, [site_id], site_id
    await db.flush()
    return len(rows)


async def fill_groups(db: AsyncSession, customer_code: str, *, company: str, dry_run: bool = False) -> int:
    """Approve the data space's groups that name no company for `company`; how many. Their sites,
    channels and members are left as they are. Does NOT commit.

    (1 group made before groups had a company, "915") -> 1, now approved for 915
    """
    rows = list((await db.execute(select(NotificationGroup).where(
        NotificationGroup.customer_code == customer_code, NotificationGroup.company.is_(None)))).scalars())
    if not dry_run:
        for group in rows:
            group.company = company
        await db.flush()
    return len(rows)
