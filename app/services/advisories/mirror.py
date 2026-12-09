"""The `ADVISORIES` row the edge reads (stage D, step 9): the live advisories, the recent closed
ones, the counts the tab badge and the Home strip show, and the roster of agents with their
switches. One row per customer under EYE#<customer>, rewritten after every agent run and after
every action; unchanged payloads are skipped by the change tracker.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.advisory import AdvisoryAgent
from app.services.advisories import kinds, next_steps, registry, store
from app.services.teams import signal_release
from app.services import scoped_data
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import company_reader

logger = logging.getLogger(__name__)


async def roster_payload(db: AsyncSession, customer_code: str) -> list[dict]:
    """The agents as the roster lists them: the registry's words, the customer's switch and cadence."""
    switches = {row.agent: row for row in (await db.execute(
        select(AdvisoryAgent).where(AdvisoryAgent.customer_code == customer_code))).scalars()}
    out = []
    for spec in registry.AGENTS:
        row = switches.get(spec.name)
        out.append({
            "name": spec.name, "label": spec.label, "description": spec.description, "routing": spec.routing,
            "available": spec.run is not None, "off_reason": spec.off_reason,
            "enabled": bool(row.enabled) if row is not None else spec.enabled_by_default,
            "cadence_seconds": row.cadence_seconds if row is not None else spec.cadence_seconds,
            "last_run_at": row.last_run_at.isoformat() if row is not None and row.last_run_at else None,
            "last_result": row.last_result if row is not None else None,
        })
    return out


async def advisories_payload(db: AsyncSession, customer_code: str, *, now: datetime | None = None) -> dict:
    """The whole row: live and recent advisories, the counts, the roster."""
    now = now or datetime.now(timezone.utc)
    live = await store.live_rows(db, customer_code)
    closed = await store.recent_closed(db, customer_code)
    # Step 1: Count what still needs someone (open) by severity and site, so the badge and the
    # Home strip can say "3 open · 1 high" without walking the list
    counts = {"open": 0, "high": 0, "medium": 0, "low": 0, "acknowledged": 0, "snoozed": 0}
    by_site: dict[str, dict] = {}
    for row in live:
        if row.status != "open":
            counts[row.status] += 1
            continue
        counts["open"] += 1
        counts[row.severity] = counts.get(row.severity, 0) + 1
        site = by_site.setdefault(row.site_id or "all", {"open": 0, "high": 0})
        site["open"] += 1
        site["high"] += int(row.severity == "high")
    return {
        "as_of": now.isoformat(),
        "counts": counts,
        "by_site": by_site,
        "kinds": kinds.kinds_payload(live),
        "live": [store.advisory_payload(r) for r in live],
        "recent": [store.advisory_payload(r) for r in closed],
        "roster": await roster_payload(db, customer_code),
    }


async def mirror_customer(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                          tracker: ChangeTracker | None = None, now: datetime | None = None) -> bool:
    """Rewrite one customer's ADVISORIES row; whether it was written (unchanged is skipped). The
    row is read inside the data space's enabled company (chunk 287), whoever asked for it."""
    now = now or datetime.now(timezone.utc)
    async with company_reader(db, customer_code) as reader:
        company = scoped_data.company_of(reader)
        payload = await advisories_payload(reader, customer_code, now=now)
    # chunk 324: each kind's What to do next lists are settings, not operational rows, so they are
    # read with the plain session, for the company the row is built for
    payload["next_steps"] = next_steps.steps_payload(await next_steps.rows_of(db, customer_code, company))
    written = await write_company_row(mirror, tracker, "advisories", customer_code, company=company,
                                      payload=payload, as_of=payload["as_of"], now=now.timestamp())
    # chunk 275: the row now holds these advisories, so their channel cards may go out
    shown = [a["id"] for a in payload["live"]] + [a["id"] for a in payload["recent"]]
    await signal_release.release_cards(db, customer_code, key="advisory_id", source_ids=shown)
    await db.commit()
    return written
