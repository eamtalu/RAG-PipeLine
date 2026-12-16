"""Chunk 286 (v2 phase 2, stage 2e): the page sweeps read inside the data space's enabled company.

The Teams pages are built by sweeps that have no person behind them. Until now each opened a
plain session and filtered by the data space, and by the warehouse code for a site. So a page
added every company of the space together, and a warehouse code used by two companies was one
site. From this chunk every sweep reads through `sites.company_reader`: a session limited to the
one enabled company. A space with no enabled company, or with two, gets pages with no figures.
No company number is special: the fixtures use made-up ones.

Pinned here
-----------
    reader    the company reader names the enabled company; none or two enabled reads nothing
    every     each page sweep hands its builder a session of that company
    figures   the pick releases rows hold the enabled company's lines only, for the whole
              customer and for a site whose warehouse code another company also uses
    closed    with no company enabled the same rows hold no lines
    people    the executive page still reads the approvals waiting, which are not company data
"""
import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.analytics_settlement import AnalyticsSettledRow
from app.persistence.models.tenant_company import TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data
from app.services.teams import (all_sites, exec_home, forecast_detail, home_snapshot, releases_detail,
                                routine_reports, sites, stock_page)
from app.services.teams import deliveries_page
from app.services.teams.mirror import InMemoryMirrorWriter
from tests import forecast_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c286"
UTC = timezone.utc


@pytest.fixture(autouse=True)
async def clean():
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    async with async_session() as db:
        await SiteRepository(db).upsert(CC, "AAA", "Alpha", sort_order=1)
        await db.commit()
    yield
    async with async_session() as db:
        from app.persistence.models.tenant_site import TenantSite
        await db.execute(delete(TenantSite).where(TenantSite.customer_code == CC))
        await db.commit()
    await fx.wipe(CC)


async def _enable(*companies: str) -> None:
    async with async_session() as db:
        await db.execute(delete(TenantCompany).where(TenantCompany.customer_code == CC))
        db.add_all([enabled_company(CC, company) for company in companies])
        await db.commit()


async def _plant_today() -> None:
    """Earlier today: 5 lines of company 701 and 3 of 702 at the same warehouse code AAA, and 2
    lines that name no company."""
    now = datetime.now(UTC)
    rows = [fx.settled(CC, now, warehouse="AAA", company=company)
            for company, lines in (("701", 5), ("702", 3), (None, 2)) for _ in range(lines)]
    await fx.plant(rows)


# ==================================================== 1. the reader

async def test_the_company_reader_names_the_enabled_company():
    await _enable("701")
    async with async_session() as db, sites.company_reader(db, CC) as reader:
        assert scoped_data.company_of(reader) == "701" and not scoped_data.is_site_limited(reader)


@pytest.mark.parametrize("enabled", [(), ("701", "702")])
async def test_with_no_company_enabled_or_two_the_reader_reads_no_operational_row(enabled):
    await _plant_today()
    await _enable(*enabled)
    async with async_session() as db, sites.company_reader(db, CC) as reader:
        assert scoped_data.company_of(reader) is None
        assert (await reader.execute(select(AnalyticsSettledRow.id).where(
            AnalyticsSettledRow.customer_code == CC))).all() == []


# ==================================================== 2. every sweep

class _Writer:
    async def put(self, code, snapshot):
        pass


@pytest.mark.parametrize("module", [home_snapshot, exec_home, all_sites, releases_detail, forecast_detail,
                                    routine_reports, stock_page, deliveries_page], ids=lambda m: m.__name__.rsplit(".", 1)[-1])
async def test_each_page_sweep_hands_its_builder_a_session_of_the_enabled_company(module, monkeypatch):
    await _enable("701")
    seen = []

    async def compute(db, code, *args, **kwargs):
        seen.append((scoped_data.company_of(db), scoped_data.is_site_limited(db),
                     scoped_data.company_of(kwargs["people_db"]) if "people_db" in kwargs else "n/a"))
        raise RuntimeError("stop here: only the session is under test")

    monkeypatch.setattr(module, "compute", compute)
    if module is home_snapshot:
        await module.sweep_once(_Writer(), only=[CC], mirror=InMemoryMirrorWriter())
    else:
        await module.sweep_once(InMemoryMirrorWriter(), only=[CC])
    assert seen and all(company == "701" and not site_limited for company, site_limited, _p in seen)
    # the approvals waiting are read through an open session, because they are about people
    assert all(people in ("n/a", None) for _c, _s, people in seen)
    assert (module is exec_home) == (seen[0][2] is None)


# ==================================================== 3. the figures of a real page

async def _release_rows() -> dict[str, int]:
    mirror = InMemoryMirrorWriter()
    assert await releases_detail.sweep_once(mirror, only=[CC]) == [CC]
    # the rows under the key without a company; chunk 288 pins the company keys beside them
    return {sk: json.loads(env.payload_json).get("rows_read") for (_pk, sk), env in mirror.items.items()
            if not sk.startswith("CO#")}


async def test_the_pick_releases_rows_hold_the_enabled_companys_lines_only():
    await _plant_today()
    await _enable("701")
    # the whole customer and the site AAA: 701's five lines, not 702's three at the same code
    assert await _release_rows() == {"SITE#all#RELEASES": 5, "SITE#AAA#RELEASES": 5}
    await _enable("702")
    assert await _release_rows() == {"SITE#all#RELEASES": 3, "SITE#AAA#RELEASES": 3}


async def test_with_no_company_enabled_the_pages_hold_no_lines():
    await _plant_today()
    await _enable()
    assert await _release_rows() == {"SITE#all#RELEASES": 0, "SITE#AAA#RELEASES": 0}


async def test_the_executive_page_still_reads_the_approvals_waiting(monkeypatch):
    await _enable("701")
    asked = []

    async def pending(db, customer_code):
        asked.append(scoped_data.company_of(db))
        return []

    monkeypatch.setattr(exec_home.access, "pending_approvals", pending)
    mirror = InMemoryMirrorWriter()
    assert await exec_home.sweep_once(mirror, only=[CC]) == [CC]
    assert asked == [None]
