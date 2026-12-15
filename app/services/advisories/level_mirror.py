"""Each site's LEVELS row (chunk 336): the numbers that decide its stock levels and the gaps they hid.

Per site, under the company's key: the defaults, the site's own settings, each item's own settings
(with its name and unit), and the Not raised list, nearest to the line first. Rewritten after every
stock level command and on every advisories tick; unchanged rows are skipped. Read by the edge's
Levels panel (step 158).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import scoped_data
from app.services.advisories import level_settings, levels, not_raised
from app.services.advisories.agents import stock
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row
from app.services.teams.sites import company_reader, list_sites

ROW_TYPE = "site_levels"
#: A LEVELS row is written under its company's key only, never also under the shared key without a
#: company: its version belongs to one company, so a shared row would refuse the next company's rows
#: after a switch (Codex review of chunk 336e). The edge reads it by company even in legacy mode.
WITH_PLAIN = False
#: The most hidden gaps one row carries; the total is always the whole number.
NOT_RAISED_LIMIT = 200


def _plain(value: Decimal) -> str:
    return levels.plain_amount(Decimal(value))


def _percent(value: Decimal) -> str:
    return levels.plain_amount(Decimal(value) * 100)


def group_values(values: dict[str, Decimal], *, scope: str) -> dict:
    """A scope's own settings as the page reads them: size, noise (shares in percent), release.

    >>> group_values({"count.KG.high": Decimal("25"), "count.KG.medium": Decimal("5"),
    ...               "noise.high_share": Decimal("0.05")}, scope="site")
    {'count': {'KG': {'high': '25', 'medium': '5'}}, 'noise': {'high_share': '5'}}
    """
    out: dict = {}
    for key, value in sorted(values.items()):
        parts = key.split(".")
        if parts[0] == "count":
            target = out.setdefault("count", {})
            if scope == "site":
                target.setdefault(parts[1], {})[parts[2]] = _plain(value)
            else:
                target[parts[1]] = _plain(value)
        elif parts[0] == "noise":
            out.setdefault("noise", {})[parts[1]] = _percent(value) if parts[1].endswith("_share") else _plain(value)
        else:
            out.setdefault("release", {})[parts[1]] = int(value)
    return out


def defaults() -> dict:
    """The default of every setting, in the shape of group_values."""
    return {"count": {u: {"high": _plain(h), "medium": _plain(m)} for u, (h, m) in levels.COUNT_LIMITS.items()},
            "noise": {"high_share": _percent(levels.MIN_HIGH_SHARE), "gap_share": _percent(levels.MIN_GAP_SHARE),
                      "gap_units": _plain(levels.MIN_GAP_UNITS)},
            "release": {"high": levels.RELEASE_BANDS[0], "medium": levels.RELEASE_BANDS[1]}}


async def site_payload(db: AsyncSession, customer_code: str, site_id: str, settings: dict, *, company: str | None,
                       hidden: list, total: int, now: datetime) -> dict:
    """One site's LEVELS row: the defaults, its own settings, its items' settings, its hidden gaps."""
    items = sorted(item for (site, item) in settings if site == site_id and item)
    names = await stock.descriptions_of(db, customer_code, set(items), now)
    units = await stock.units_of(db, customer_code, [{"company": company, "item": i} for i in items], now)
    return {
        "site_id": site_id, "as_of": now.isoformat(), "defaults": defaults(),
        "site": group_values(dict(settings.get((site_id, None), {})), scope="site"),
        "items": [{"item": i, "name": names.get(i), "unit": units.get((company, i)),
                   **group_values(dict(settings[(site_id, i)]), scope="item")} for i in items],
        "not_raised": {"total": total, "rows": [
            {"kind": h.kind, "item": h.item_number, "location": h.location, "reason": h.reason,
             "figures": h.figures, "judged_at": h.judged_at.isoformat()} for h in hidden]},
    }


async def mirror_customer(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                          tracker: ChangeTracker | None = None, now: datetime | None = None,
                          site_id: str | None = None) -> list[str]:
    """Rewrite every site's LEVELS row of one customer, or one site's after a change; the sites
    whose row was written.

    (tick, nothing changed meanwhile) -> ["BRI", "BIC", "LON"] ; (site_id "LON") -> ["LON"] ;
    (tick, London saved while the rows were built) -> ["BRI", "BIC"], London's fresh row kept
    """
    now = now or datetime.now(timezone.utc)
    # Step 1: The company the rows are keyed by, as every other company row is
    async with company_reader(db, customer_code) as reader:
        company = scoped_data.company_of(reader)
    # Step 2: The versions first, then the settings once (every site, or only the site that changed),
    # so a row built from settings read before a later change carries the older version and the
    # edge's table refuses it (chunk 336e)
    versions = await level_settings.versions_of(db, customer_code, company)
    if site_id is None:
        settings = await level_settings.settings_of(db, customer_code, company)
    else:
        settings = await level_settings.site_settings_of(db, customer_code, company, site_id)
    hidden = await not_raised.by_site(db, customer_code, company, limit=NOT_RAISED_LIMIT, site_id=site_id)
    written = []
    for site in [s for s in await list_sites(db, customer_code) if site_id is None or s.site_id == site_id]:
        rows, total = hidden.get(site.site_id, ([], 0))
        payload = await site_payload(db, customer_code, site.site_id, settings, company=company, hidden=rows,
                                     total=total, now=now)
        # Step 3: Write with the site's version (counter + 1, so even a site never changed is written
        # under the condition); a row older than the one the table holds is refused there
        if await write_company_row(mirror, tracker, ROW_TYPE, customer_code, site_id=site.site_id, company=company,
                                   payload={**payload, "version": versions.get(site.site_id, 0) + 1},
                                   as_of=payload["as_of"], now=now.timestamp(), with_plain=WITH_PLAIN,
                                   source_version=versions.get(site.site_id, 0) + 1):
            written.append(site.site_id)
    return written
