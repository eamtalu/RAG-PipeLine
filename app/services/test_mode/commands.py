"""Switching to test data and back, arriving as commands on the question queue (step 90).

`test_mode_set {company}` puts the sender on a company of the live space's linked test space and
`test_mode_clear` puts them back on live data. Only an active Admin or Supervisor may switch (chunk
314; a Supervisor then reads only their own sites), and only to a company
enabled in the test space; each switch is one audit line, and the person's row is mirrored at once.
The choice stays until they go back (owner, 5 Dec 2026). Used by app/services/teams/commands.py.

Chunk 308: a switch stops the background build of the company the sender leaves when nobody else is
on it, answers with the landing pages, and hands the rest of the pages to the consumer to start once
the answer is posted (`CommandOutcome.after_answer`). Each switch logs its step times.
"""

from __future__ import annotations

import functools
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.services import access
from app.services.teams.command_outcome import CommandOutcome, Refused
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings
from app.services.test_mode import mirror as test_mirror
from app.services.test_mode import pages as test_pages
from app.services.test_mode.store import (NOT_ALLOWED, TestView, is_watched, label_of, landing_sites,
                                         linked_space, may_switch)
from app.settings import settings as app_settings

KINDS = ("test_mode_set", "test_mode_clear")
SET, CLEAR = KINDS
logger = logging.getLogger(__name__)


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Switch the sender to a test company, or back to live data; the line the page shows.

    (Admin or Supervisor, test_mode_set 940 enabled in acme-test) -> "Now showing test data for company 940", and the
    rest of 940's pages in `after_answer` ; (test_mode_clear) -> "Back on live data" ;
    (an Ops manager, or 940 not enabled) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no test mode command")
    now = now or datetime.now(timezone.utc)
    async with (session_factory or async_session)() as db:
        # Step 1: The sender's own live record decides, so a forged job cannot put anyone in Test
        record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
        if not may_switch(record):
            raise Refused(NOT_ALLOWED)
        before = await db.get(TeamsTestMode, (job.customer_code, job.sender_object_id))
        left = TestView(before.test_space, before.company) if before is not None else None
        if command.kind == CLEAR:
            await db.execute(delete(TeamsTestMode).where(TeamsTestMode.customer_code == job.customer_code,
                                                         TeamsTestMode.user_object_id == job.sender_object_id))
            action, text, row = "test_mode.stopped", "Back on live data", None
        else:
            row = await _set(db, job, str((command.payload or {}).get("company") or "").strip(), now=now)
            action, text = "test_mode.started", f"Now showing test data for company {row.company}"
        # Step 2: One audit line, committed with the change, so the two never disagree
        await access.record_audit_event(
            db, job.customer_code, actor_object_id=job.sender_object_id, actor_name=job.sender_name,
            action=action, decision="allowed", subject_kind="test_space",
            subject_id=row.test_space if row else None, request_id=job.job_id,
            text=f"{job.sender_name or job.sender_object_id}: {text}", at=now)
        await db.commit()
        view = TestView(row.test_space, row.company) if row is not None else None
        # Step 3: Stop the build of the company the sender left when nobody else is on it, otherwise it
        # competes with this switch's own pages for the one consumer loop (chunk 308: up to 15 s)
        is_stopped = (left is not None and left != view and not await is_watched(db, left)
                      and test_pages.cancel_build(left))
        writer = mirror or build_mirror_writer_from_settings()
        if writer is None:
            return CommandOutcome(text=text)
        after_answer = await _show(db, job, writer, record, row, view, now=now, session_factory=session_factory,
                                   stopped=left.company if is_stopped else None)
    return CommandOutcome(text=text, after_answer=after_answer)


async def _show(db, job: QuestionJob, writer: MirrorWriter, record: access.AccessRecord, row,
                view: TestView | None, *, now: datetime,
                session_factory, stopped: str | None) -> tuple:
    """Write the landing pages and the sender's row; the follow-up that builds the rest after the answer.

    (switch to 940 from BRI) -> (start 940's rest,) with CO#940#SITE#BRI#CHECKS, #HOME and the row written ;
    (a Supervisor of BRI, from All sites) -> lands on BRI, never on All sites (chunk 314) ;
    (back to Live) -> () ; (a write fails) -> () and logged, the switch itself stands
    """
    sizes = {"max_sites": app_settings.teams_max_sites_per_customer,
             "target": app_settings.teams_fill_rate_target, "share_limit": app_settings.teams_provisional_share}
    started = time.monotonic()
    landed_on, landed_at = None, started
    try:
        # Step 1: The pages the person lands on, inside their own sites, then their row, so the page
        # finds them the moment it shows the Test strip
        if view is not None:
            allowed = await landing_sites(db, record, view)
            landed_on = await test_pages.build_landing(view, writer, site_id=job.site_id, allowed=allowed,
                                                       session_factory=session_factory, **sizes)
        landed_at = time.monotonic()
        await test_mirror.mirror_person(db, writer, job.customer_code, job.sender_object_id, row, now=now)
    except Exception:
        logger.exception("test_mode.mirror_failed user=%s", job.sender_object_id)
        return ()
    finally:
        logger.info("test_mode.switched kind=%s company=%s landing_ms=%d mirror_ms=%d stopped=%s",
                    job.command.kind, view.company if view else "live", (landed_at - started) * 1000,
                    (time.monotonic() - landed_at) * 1000, stopped or "-")
    # Step 2: The rest once the answer is posted, so the background build never delays the answer
    if landed_on is None:
        return ()
    return (functools.partial(test_pages.start_rest_if_watched, view, writer, landed_on=landed_on,
                              session_factory=session_factory, **sizes),)


async def _set(db, job: QuestionJob, company: str, *, now: datetime) -> TeamsTestMode:
    """Store the sender's Test row for an enabled company of the linked test space."""
    # Step 1: Only a company an Admin enabled in the test space: "not configured" is readable by nobody
    space = await linked_space(db, job.customer_code)
    if space is None:
        raise Refused("no test data is linked to this space yet")
    enabled = await db.scalar(select(TenantCompany).where(
        TenantCompany.customer_code == space, TenantCompany.company == company, TenantCompany.state == ENABLED))
    if enabled is None:
        raise Refused(f"company {company or '(none)'} is not enabled for test data; an Admin enables it "
                      "under Admin, Companies")
    # Step 2: One row per person: a new company replaces the old one
    row = await db.get(TeamsTestMode, (job.customer_code, job.sender_object_id))
    if row is None:
        row = TeamsTestMode(customer_code=job.customer_code, user_object_id=job.sender_object_id,
                            test_space=space, company=company, started_at=now)
        db.add(row)
    else:
        row.test_space, row.company, row.started_at = space, company, now
    enabled.last_tested_at = now
    await db.flush()
    return row


__all__ = ["KINDS", "run", "label_of"]
