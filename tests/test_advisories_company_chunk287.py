"""Chunk 287 (v2 phase 2, stage 2e): the advisory agents and their page row work inside the
data space's enabled company.

An agent read every row of the data space: a delivery of another company in the same space, or
a row that names no company, could open an advisory and ring a channel. From this chunk an agent
reads through the company reader, as the page sweeps do (chunk 286), while its findings are
still reconciled and announced through the plain session, because those are writes. The
ADVISORIES row the page reads is built inside the company too, whoever asks for it.

Pinned here
-----------
    reads     every agent is handed a session of the enabled company
    alerts    a delivery at risk opens an advisory only when it is the enabled company's, even
              where another company uses the same warehouse code; one with no company opens none
    row       the ADVISORIES row lists the enabled company's advisories only
    closed    with no company enabled the agents judge nothing, and what was open stays open
              (owner, 15 Dec 2026; chunk 287 resolved it all)
"""
import json
from dataclasses import replace
from datetime import timedelta

from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.advisory import Advisory, AdvisoryAgent
from app.persistence.models.tenant_company import TenantCompany
from app.services import scoped_data
from app.services.advisories import mirror as advisories_mirror
from app.services.advisories import registry, runner, store
from app.services.advisories.registry import Finding
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import COMPANY
from tests.test_advisories_chunk179 import CC, NOW, _at_risk, _customer  # noqa: F401  (autouse fixture)

OTHER = "702"


async def _plant(*rows) -> None:
    async with async_session() as db:
        db.add_all(rows)
        await db.commit()


def _delivery(number: str, company: str | None, route: str):
    row = _at_risk(number, "at_risk", route=route)
    row.company = company
    return row


async def _open_titles() -> list[str]:
    async with async_session() as db:
        return sorted((await db.execute(select(Advisory.title).where(
            Advisory.customer_code == CC, Advisory.status == "open"))).scalars())


async def test_every_agent_is_handed_a_session_of_the_enabled_company(monkeypatch):
    seen = {}

    def spying(spec):
        async def run(db, cc, now, tz, **_settings):
            seen[spec.name] = scoped_data.company_of(db)
            return []
        return replace(spec, run=run) if spec.run is not None else spec

    real = registry.spec
    monkeypatch.setattr(registry, "spec", lambda name: spying(real(name)))
    assert (await runner.sweep_once(None, only=[CC], now=NOW))[CC] == len(seen) > 0
    assert set(seen.values()) == {COMPANY}


async def test_only_the_enabled_companys_delivery_opens_an_advisory():
    # three deliveries at the same warehouse code BRI: ours, another company's, and one with none
    await _plant(_delivery("D-1", COMPANY, "R14"), _delivery("D-2", OTHER, "R15"), _delivery("D-3", None, "R16"))
    announced = []

    async def enqueue(event):
        announced.append(event)

    await runner.sweep_once(None, only=[CC], enqueue=enqueue, now=NOW)
    titles = await _open_titles()
    assert len(titles) == 1 and "R14" in titles[0]
    async with async_session() as db:
        assert {a.company for a in (await db.execute(select(Advisory).where(Advisory.customer_code == CC))).scalars()} == {COMPANY}
    assert all("R15" not in e.title and "R16" not in e.title for e in announced)


async def test_the_advisories_row_lists_the_enabled_companys_advisories_only():
    async with async_session() as db:
        for key, company in (("delivery:D-1:2026-11-13", COMPANY), ("delivery:D-2:2026-11-13", OTHER),
                             ("delivery:D-3:2026-11-13", None)):
            await store.reconcile(db, CC, "delivery", [Finding(dedup_key=key, severity="high", title=f"late {key}",
                                                                site_id="BRI", company=company)], now=NOW)
            # each reconcile closes what the last one opened, so reopen by hand for the page test
        await db.execute(Advisory.__table__.update().where(Advisory.customer_code == CC).values(status="open", resolved_at=None))
        await db.commit()
        mirror = InMemoryMirrorWriter()
        await advisories_mirror.mirror_customer(db, mirror, CC, now=NOW)
    payload = json.loads(mirror.items[(f"EYE#{CC}", "ADVISORIES")].payload_json)
    assert [a["title"] for a in payload["live"]] == ["late delivery:D-1:2026-11-13"]
    assert payload["counts"]["open"] == 1 and payload["by_site"] == {"BRI": {"open": 1, "high": 1}}


async def test_with_no_company_enabled_the_agents_judge_nothing_and_what_was_open_stays_open():
    """Owner, 15 Dec 2026 (Codex review of step 158), replacing chunk 287's rule: a closed scope reads
    nothing, so "found nothing" is not news; resolving everything would reopen it all, with new channel
    posts, once a company is enabled again."""
    await _plant(_delivery("D-1", COMPANY, "R14"))
    await runner.sweep_once(None, only=[CC], now=NOW)
    assert len(await _open_titles()) == 1
    async with async_session() as db:
        await db.execute(delete(TenantCompany).where(TenantCompany.customer_code == CC))
        await db.commit()
    await runner.sweep_once(None, only=[CC], now=NOW + timedelta(hours=1))
    assert len(await _open_titles()) == 1
    async with async_session() as db:
        results = (await db.execute(select(AdvisoryAgent.last_result).where(AdvisoryAgent.customer_code == CC))).scalars()
        assert all(r["error"].startswith("skipped: ") for r in results if r)
