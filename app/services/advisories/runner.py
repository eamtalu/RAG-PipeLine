"""Runs the agents on their cadences (stage D, step 9): seeds each customer's switches from the
registry, runs whichever agent is due, reconciles its findings into the advisories table, writes
the run ledger, announces new advisories to the groups that take them within each group's hourly
cap (steps 12 and 13), and mirrors the row the edge reads. Called by the consumer's advisories
loop every few seconds; nothing runs before its time.
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import AdvisoryAgent, AdvisoryAgentRun
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services.advisories import level_mirror, level_settings, not_raised, registry, store
from app.services.advisories import mirror as advisories_mirror
from app.services.groups import caps, routing
from app.services.groups import store as groups_store
from app.services.groups.store import Route
from app.services.notifications.events import NotificationEvent
from app.services.teams.mirror import ChangeTracker, MirrorWriter
from app.services import scoped_data
from app.services.teams.sites import company_reader, list_sites
from app.settings import settings

logger = logging.getLogger(__name__)


async def ensure_agents(db: AsyncSession, customer_code: str) -> int:
    """Seed the customer's switches from the registry for agents not yet listed; how many added."""
    have = {row.agent for row in (await db.execute(
        select(AdvisoryAgent).where(AdvisoryAgent.customer_code == customer_code))).scalars()}
    added = 0
    for spec in registry.AGENTS:
        if spec.name not in have:
            db.add(AdvisoryAgent(customer_code=customer_code, agent=spec.name, enabled=spec.enabled_by_default,
                                 cadence_seconds=spec.cadence_seconds, updated_by="system"))
            added += 1
    await db.flush()
    return added


async def due_agents(db: AsyncSession, customer_code: str, *, now: datetime) -> list[AdvisoryAgent]:
    """The enabled, runnable agents whose next run is now or earlier (never run counts as due)."""
    rows = (await db.execute(select(AdvisoryAgent).where(
        AdvisoryAgent.customer_code == customer_code, AdvisoryAgent.enabled.is_(True)))).scalars()
    return [r for r in rows if registry.spec(r.agent).run is not None and (r.next_run_at is None or r.next_run_at <= now)]


async def run_agent(db: AsyncSession, customer_code: str, switch: AdvisoryAgent, *, now: datetime,
                    tz: ZoneInfo, reader: AsyncSession | None = None) -> AdvisoryAgentRun:
    """Run one agent once, reconcile its findings, write its ledger row; the ledger row. The
    agent reads through `reader` when one is given (the enabled company's session, chunk 287);
    its findings are reconciled through `db`, because that is a write.

    (delivery agent, a reader of company 701) -> advisories for 701's deliveries only ;
    (a reader whose scope is closed, no company enabled) -> nothing judged, "skipped: ..." on the ledger
    """
    spec = registry.spec(switch.agent)
    run = AdvisoryAgentRun(id=uuid.uuid4(), customer_code=customer_code, agent=spec.name, started_at=now)
    db.add(run)
    closed = scoped_data.closed_note(reader) if reader is not None else ""
    if closed:
        # Step 1: A closed scope reads no row at all, so "found nothing" is not news: judging it
        # would resolve every open issue and reopen them all, with new posts, once a company is
        # enabled again (owner, 15 Dec 2026). The Health check reads the ledger as not finished
        run.error = f"skipped: {closed}"[:2000]
        switch.last_result = {"opened": 0, "resolved": 0, "found": 0, "error": run.error[:200]}
        logger.warning("advisories.run_skipped agent=%s customer=%s reason=closed_scope", spec.name, customer_code)
    else:
        # Step 1: The agent reads and its findings are reconciled; an agent that raises must not
        # take the others down, so the error lands on its ledger row instead
        try:
            await _judge(db, customer_code, spec, switch, run, now=now, tz=tz, reader=reader)
        except Exception as exc:  # noqa: BLE001 - the ledger keeps the reason
            logger.exception("advisory agent %s failed for %s", spec.name, customer_code)
            run.error = f"{type(exc).__name__}: {exc}"[:2000]
            switch.last_result = {"opened": 0, "resolved": 0, "found": 0, "error": run.error[:200]}
    # Step 2: Book the next run from now, not from the planned time, so a slow run does not
    # make the next one fire at once
    run.finished_at = datetime.now(timezone.utc)
    switch.last_run_at = now
    switch.next_run_at = now + timedelta(seconds=switch.cadence_seconds)
    await db.flush()
    return run


async def _judge(db: AsyncSession, customer_code: str, spec: registry.AgentSpec, switch: AdvisoryAgent,
                 run: AdvisoryAgentRun, *, now: datetime, tz: ZoneInfo, reader: AsyncSession | None) -> None:
    """Read with the agent, reconcile its findings and keep what the rules hid; the ledger and the
    switch carry the counts. (stock, 49 found, 0 new) -> run.opened 0, last_result found 49"""
    # Step 1: The agent reads the customer's data, with its settings read through the plain session
    extra = {"settings": await spec.load_settings(db, customer_code)} if spec.load_settings else {}
    findings = await spec.run(reader or db, customer_code, now, tz, **extra)
    # Step 2: Reconcile within the reader's company, keeping the kinds whose read did not finish
    company = None if reader is None else scoped_data.company_of(reader)
    run.opened, run.resolved = await store.reconcile(
        db, customer_code, spec.name, findings, now=now,
        reannounce_after=timedelta(hours=settings.teams_advisories_reannounce_hours),
        company=company, keep_kinds=getattr(findings, "incomplete", frozenset()))
    hidden_error = await _keep_not_raised(db, customer_code, findings, now=now, company=company)
    switch.last_result = {"opened": run.opened, "resolved": run.resolved, "found": len(findings), "error": None,
                          "incomplete": sorted(getattr(findings, "incomplete", ())),
                          **({"not_raised_error": hidden_error} if hidden_error else {})}


#: The kinds a stock run's Not raised list holds; a kind read whole replaces its list.
REPLACED_KINDS = frozenset({"count_gap", "chronic_short"})


async def _keep_not_raised(db: AsyncSession, customer_code: str, findings, *, now: datetime,
                           company: str | None) -> str | None:
    """Store what the rules hid, per kind like the open issues (a cut read keeps its last list), in
    its own savepoint, so a list that cannot be written never undoes the run's issues (Codex review
    of PR #204); the error's type when it failed.

    (stock findings with 113 hidden) -> None ; (an agent with no list) -> None ; (write fails) -> "DataError"
    """
    hidden = getattr(findings, "not_raised", None)
    if hidden is None:
        return None
    try:
        async with db.begin_nested():
            # the run's company, or every company for a run read without one (tests)
            await not_raised.replace(db, customer_code, hidden, now=now,
                                     keep_kinds=getattr(findings, "incomplete", frozenset()),
                                     **({} if company is None else {"company": company}))
            # every site's LEVELS version moves on with its new list, in the same savepoint, so a row
            # built before this run (a late save publish) is refused and the tick rewrites it; when
            # both reads were cut off no list was replaced and nothing needs rewriting. A complete read
            # that clears a list (nothing hidden now) still replaced it, so that moves them on too
            if REPLACED_KINDS - set(getattr(findings, "incomplete", ())):
                await level_settings.bump_versions(
                    db, customer_code, company, [s.site_id for s in await list_sites(db, customer_code)], now=now)
    except Exception as exc:  # noqa: BLE001 - the list is a view; the issues must still land
        logger.warning("stock.not_raised_failed customer=%s error=%s", customer_code, type(exc).__name__, exc_info=True)
        return type(exc).__name__
    return None


def notification_for(row, customer_code: str, *, route: Route | None = None) -> NotificationEvent:
    """The channel message for an advisory: the title and the words the card carries, aimed at
    the channels of the groups that took it (step 12).

    (delivery row "Route R14 ... 24 lines behind", route to ch1) -> event advisory:<id>, severity warning, target ch1
    """
    summary = " · ".join(p for p in (row.evidence, row.impact) if p)
    return NotificationEvent(
        event_type="advisory", customer_code=customer_code,
        severity="warning" if row.severity == "high" else "info",
        title=f"{registry.spec(row.agent).label}: {row.title}", summary=summary or None,
        dedup_key=f"advisory:{row.id}",
        target_channel_ids=list(route.channel_ids) if route is not None else None,
        payload={"advisory_id": str(row.id), "agent": row.agent, "severity": row.severity,
                 "site_id": row.site_id, "recommended": row.recommended, "source": dict(row.source or {}),
                 "groups": list(route.group_names) if route is not None else [],
                 # chunk 306b: the issue's own company and site, and the groups' makers as its owners
                 "card_scope": {"company": getattr(row, "company", None),
                                "site_ids": [row.site_id] if row.site_id else None},
                 "card_by": {"label": "Rule owner",
                             "group_ids": list(route.group_ids) if route is not None else []}},
    )


async def _fire_triggers(db: AsyncSession, row, *, now: datetime, tz, enqueue) -> int:
    """The check triggers' tellings for one new issue; one failing never stops the tick."""
    from app.services.triggers import firing  # the triggers build their card from notification_for

    try:
        async with db.begin_nested():
            return await firing.fire(db, row, now=now, tz=tz, enqueue=enqueue)
    except Exception:
        logger.exception("triggers for advisory %s not fired", row.id)
        return 0


async def _trigger_summaries(db: AsyncSession, customer_code: str, *, now: datetime, tz, enqueue) -> None:
    from app.services.triggers import firing

    try:
        await firing.summaries_due(db, customer_code, now=now, tz=tz, enqueue=enqueue)
    except Exception:
        logger.exception("trigger summaries for %s not sent", customer_code)


async def _announce(enqueue, event: NotificationEvent, what: str) -> bool:
    """Hand one card to the outbox; False (and a log line) when the outbox refused it, so one bad
    card never stops the tick."""
    try:
        await enqueue(event)
    except Exception:
        logger.exception("%s not announced (%s)", what, event.dedup_key)
        return False
    return True


async def notify(db: AsyncSession, customer_code: str, *, now: datetime, enqueue, tz: ZoneInfo | None = None) -> int:
    """Announce each new advisory to the channels of the groups that take its topic and severity
    and still have room this hour (steps 12 and 13); an advisory no group takes is marked seen and
    goes nowhere, one a group holds gets that group's notice once an hour, and a finished hour's
    held findings go out as one summary per group. How many advisory cards were sent."""
    tz = tz or timezone.utc
    sent = 0
    # Step 1: Every new advisory is stamped on this tick whether sent or held, so a group made
    # later never receives today's backlog and a held finding is never retried as new
    for row in await store.unnotified(db, customer_code):
        # only the groups whose sites this advisory's place belongs to (program step 3)
        takers = await groups_store.takers(db, customer_code, routing.topic_of(row.agent), row.severity,
                                           advisory_id=row.id)
        row.notified_at = now
        # chunk 306c: check triggers too, after the groups (below) for each issue; here when no group takes it
        if not takers:
            await _fire_triggers(db, row, now=now, tz=tz, enqueue=enqueue)
            continue
        admission = await caps.admit(db, customer_code, takers, row.id, now=now)
        route = groups_store.route_of(admission.sent)
        if route.channel_ids and await _announce(enqueue, notification_for(row, customer_code, route=route), f"advisory {row.id}"):
            sent += 1
        # Step 2: A group that just reached its cap says so once, otherwise its readers see the
        # cards stop and do not know the findings continue on the tab
        for view in admission.notice_due:
            if view.channel_ids:
                await _announce(enqueue, caps.notice_for(view, customer_code, now=now, tz=tz), f"cap notice {view.group.name}")
        # chunk 306c: the check triggers, after the groups, so a channel a group just posted to is
        # skipped as "already posted"
        await _fire_triggers(db, row, now=now, tz=tz, enqueue=enqueue)
    # Step 3: Once an hour is over, what each group held in it goes out as one card; the ledger
    # line is written before the send, so a tick that dies here never repeats the summary
    for summary in await caps.summaries_due(db, customer_code, now=now):
        if summary.view.channel_ids:
            await _announce(enqueue, caps.summary_for(summary, customer_code, tz=tz), f"cap summary {summary.view.group.name}")
    await _trigger_summaries(db, customer_code, now=now, tz=tz, enqueue=enqueue)
    await db.flush()
    return sent


async def run_due(db: AsyncSession, customer_code: str, *, now: datetime, enqueue=None,
                  reader: AsyncSession | None = None) -> list[AdvisoryAgentRun]:
    """Everything one tick owes one customer: seed, wake snoozes, run due agents, announce HIGH.
    `reader` is the session the agents read through; without one they read through `db`."""
    await ensure_agents(db, customer_code)
    await store.wake_snoozed(db, customer_code, now=now)
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    runs = [await run_agent(db, customer_code, switch, now=now, tz=tz, reader=reader)
            for switch in await due_agents(db, customer_code, now=now)]
    if enqueue is not None:
        await notify(db, customer_code, now=now, enqueue=enqueue, tz=tz)
    return runs


async def sweep_once(mirror: MirrorWriter | None, *, only: list[str] | None = None,
                     tracker: ChangeTracker | None = None, enqueue=None, session_factory=None,
                     now: datetime | None = None) -> dict[str, int]:
    """One tick over every bound customer (or `only`): agent runs per customer. One customer's
    failure does not stop the rest."""
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsBindingRepository

    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    ran: dict[str, int] = {}
    async with factory() as db:
        if only is None:
            codes = sorted({b.customer_code for b in await TeamsBindingRepository(db).list_all() if b.enabled})
        else:
            codes = list(only)
        for code in codes:
            try:
                # the agents read inside the data space's enabled company (chunk 287), so a row of
                # another company, or of none, never opens an advisory or rings a channel
                async with company_reader(db, code, session_factory=factory) as reader:
                    runs = await run_due(db, code, now=now, enqueue=enqueue, reader=reader)
                await db.commit()
                ran[code] = len(runs)
                if mirror is not None:
                    await advisories_mirror.mirror_customer(db, mirror, code, tracker=tracker, now=now)
                    # chunk 336: each site's stock level settings and the gaps they hid
                    await level_mirror.mirror_customer(db, mirror, code, tracker=tracker, now=now)
            except Exception:
                logger.exception("advisories tick failed for %s", code)
                await db.rollback()
    return ran
