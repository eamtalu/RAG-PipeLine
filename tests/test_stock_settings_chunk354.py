"""Chunk 354: the Stock page judges a count gap by the site's own stock level settings.

Found on the server on 16 Dec 2026: the page read the settings through its company-limited session,
which refuses a table the data registry does not list, so the read failed on every pass, a warning
was logged, and the page fell back to the default levels. Issues read the settings through an open
session and used them, so the two pages could disagree about High and Medium. No setting was
stored on the server at the time, so no figure was wrong yet.
"""
import logging
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.advisory import StockLevelSetting
from app.services.teams import stock_page
from app.services.teams.sites import Site, company_reader
from tests.test_sweeps_company_chunk286 import CC, _enable, clean  # noqa: F401

NOW = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)


async def _plant(company: str, high: str) -> None:
    async with async_session() as db:
        for setting, value in (("count.KG.high", high), ("count.KG.medium", "5")):
            db.add(StockLevelSetting(customer_code=CC, company=company, site_id="AAA", item_number=None,
                                     setting=setting, value=Decimal(value), updated_at=NOW))
        await db.commit()


async def test_the_stock_page_reads_its_own_companys_level_settings_through_its_limited_session(caplog):
    await _enable("701")
    await _plant("701", "25")
    await _plant("702", "99")  # another company at the same warehouse code: never this page's
    caplog.set_level(logging.WARNING, logger="app.services.teams.stock_page")
    try:
        async with async_session() as db, company_reader(db, CC, site=Site("AAA", "Alpha")) as reader:
            settings = await stock_page._settings(reader, CC)
        assert settings == {("AAA", None): {"count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5")}}
        assert not [r for r in caplog.records if "settings_unreadable" in r.getMessage()]
    finally:
        async with async_session() as db:
            await db.execute(delete(StockLevelSetting).where(StockLevelSetting.customer_code == CC))
            await db.commit()
