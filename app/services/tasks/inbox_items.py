"""A person's routine results and watch changes for the in-app bell (chunk 298).

The list under the bell in the top bar showed access items only. It now also holds what the
person's own routines produced and what changed on their watches in the last day, each with the
label of its own scope ("Company 915 · Brighton") and the place it opens: the result itself, or
the Watchlist. A result the person may no longer open is left out, so the list never announces
figures it cannot show. Handed to the access mirror, which writes the person's `user_inbox` row.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.task import TeamsTask, TeamsTaskRun
from app.persistence.models.watch import Watch, WatchEvent
from app.services import access, scoped_data
from app.services.teams import scope_label

#: How far back the list looks; older results are in Routines, History.
WINDOW = timedelta(hours=24)
#: The most items of each kind one list takes.
MAX_EACH = 10


def _may_see(record: access.AccessRecord | None, site_ids) -> bool:
    """Whether the person still has every site something is about.

    (Sam with Brighton, ["BRI"]) -> True ; (Sam with Brighton, ["BRI", "BIC"]) -> False
    """
    if record is None or not record.is_active:
        return False
    return site_ids is None or record.all_sites or all(s in record.site_ids for s in site_ids)


async def for_person(db: AsyncSession, customer_code: str, object_id: str, *,
                     record: access.AccessRecord | None, now: datetime) -> list[dict]:
    """The person's routine results and watch changes of the last day, newest first, as inbox
    items: {id, kind, title, line, at, opens}.

    (a Brighton run at 07:00 and a watch change at 07:05) -> [the change, "Short products ran" with
    line "Company 915 · Brighton" and opens "routines:run:<id>"]
    """
    names = await scope_label.site_names(db, customer_code)
    company = await scoped_data.company_for(db, customer_code)
    since = now - WINDOW
    items: list[dict] = []
    # Step 1: The runs that delivered a result, of the company in use, that the person may
    # still open; each opens its own result, not just the Routines tab
    runs = (await db.execute(
        select(TeamsTaskRun, TeamsTask).join(TeamsTask, TeamsTask.id == TeamsTaskRun.task_id).where(
            TeamsTask.customer_code == customer_code, TeamsTask.owner_object_id == object_id,
            TeamsTaskRun.started_at >= since, TeamsTaskRun.outcome == "sent",
            TeamsTaskRun.company.is_not(None)).order_by(TeamsTaskRun.started_at.desc()).limit(MAX_EACH))).all()
    for run, task in runs:
        if run.company != company or not _may_see(record, run.site_ids):
            continue
        items.append({"id": f"run:{run.id}", "kind": "routine_ran", "title": f"{task.title} ran",
                      "line": scope_label.text(run.company, run.site_ids, names=names),
                      "at": (run.finished_at or run.started_at).isoformat(), "opens": f"routines:run:{run.id}"})
    # Step 2: What changed on the person's watches, with the watch's own company and site
    events = (await db.execute(
        select(WatchEvent, Watch).join(Watch, Watch.id == WatchEvent.watch_id).where(
            WatchEvent.customer_code == customer_code, WatchEvent.owner_object_id == object_id,
            WatchEvent.at >= since, Watch.company.is_not(None)).order_by(WatchEvent.at.desc()).limit(MAX_EACH))).all()
    for event, watch in events:
        sites = [watch.site_id] if watch.site_id else None
        if watch.company != company or not _may_see(record, sites):
            continue
        items.append({"id": f"watch:{event.id}", "kind": "watch_changed", "title": f"{watch.label}: {event.summary}"[:200],
                      "line": scope_label.text(watch.company, sites, names=names),
                      "at": event.at.isoformat(), "opens": "watchlist"})
    return sorted(items, key=lambda item: item["at"], reverse=True)
