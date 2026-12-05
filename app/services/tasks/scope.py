"""The company and sites a routine is saved with, and what a run of it may read (chunk 296).

A routine saves its scope when it is made: the enabled company, and a fixed list of sites (the
one site of the view, or its owner's sites of that moment for "All sites"). A run reads the
saved sites its owner still has: a site the owner lost drops out, a site gained later is never
added, and another company is never read. When nothing is left to read the run is refused with
the reason, in words for its owner. Used by commands.py (saving), runner.py (deciding before a
run) and the Teams consumer (narrowing the question's data scope).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.task import TeamsTask
from app.persistence.repositories.site_repository import SiteRepository
from app.services import access, scoped_data
from app.services.groups.store import GroupSites


@dataclass(frozen=True)
class RunScope:
    """What one run may read: the sites, the saved sites that dropped out, or why it may not run."""

    site_ids: tuple[str, ...] = ()
    dropped: tuple[str, ...] = ()
    reason: str | None = None
    #: A routine saved before routines had a scope: it reads as its owner does, as it always did.
    is_legacy: bool = False


async def saved_for(db: AsyncSession, record: access.AccessRecord, customer_code: str,
                    site_id: str | None) -> tuple[str | None, list[str]]:
    """The scope a routine made by this person in this view is saved with: (company, sites).

    (Sam on Brighton) -> ("915", ["BRI"]) ; (Sam on All sites, with Brighton and Bicester) ->
    ("915", ["BIC", "BRI"]) ; (an Admin on All sites) -> every active site of that moment
    """
    company = await scoped_data.company_for(db, customer_code)
    # Step 1: A routine made on one site is about that site alone
    if site_id:
        return company, [site_id]
    # Step 2: Made on "All sites", it takes the owner's sites as they are now, as a fixed list,
    # so a site the owner is given later is not read until they edit the routine
    if record.all_sites:
        return company, sorted(s.site_id for s in await SiteRepository(db).list_active(customer_code))
    return company, sorted(record.site_ids)


async def for_run(db: AsyncSession, task: TeamsTask, record: access.AccessRecord) -> RunScope:
    """What a run of this routine may read as its owner is now, or why it may not run.

    (saved BRI + BIC, owner has BRI + LON) -> RunScope(("BRI",), dropped=("BIC",)) ;
    (saved 915, 920 is in use now) -> RunScope(reason="it belongs to company 915, ...") ;
    (a routine saved before this chunk) -> RunScope(is_legacy=True)
    """
    if task.company is None and task.site_ids is None:
        return RunScope(is_legacy=True)
    # Step 1: Never another company: a run reads the saved company or nothing
    now_company = await scoped_data.company_for(db, task.customer_code)
    if task.company is not None and task.company != now_company:
        return RunScope(reason=f"it belongs to company {task.company}, which is not the company in use now")
    # Step 2: Keep the saved sites the owner still has, so nothing is read on a permission that
    # was taken away, and nothing is added because one was given
    saved = tuple(sorted(task.site_ids or ()))
    kept = tuple(s for s in saved if record.all_sites or s in record.site_ids)
    dropped = tuple(s for s in saved if s not in kept)
    if not kept:
        names = {s.site_id: s.name for s in await SiteRepository(db).list_active(task.customer_code)}
        lost = ", ".join(names.get(s, s) for s in saved) or "its sites"
        return RunScope(dropped=dropped, reason=f"its owner no longer has access to {lost}")
    return RunScope(site_ids=kept, dropped=dropped)


def within_for(task: TeamsTask, group: GroupSites | None) -> GroupSites | None:
    """The sites a routine's question is narrowed to on top of its owner's own: its saved list,
    cut down to the group's sites when it posts to a group. None when neither limits anything.

    (saved BRI + BIC, no group) -> BRI + BIC ; (saved BRI + BIC, group BRI) -> BRI ;
    (a routine saved before this chunk, no group) -> None
    """
    # a stand-in routine (a test's, or a row read before the column existed) has no saved list
    site_ids = getattr(task, "site_ids", None)
    if site_ids is None:
        return group
    saved = set(site_ids)
    if group is not None and not group.all_sites:
        saved &= set(group.site_ids)
    return GroupSites.of(False, sorted(saved))
