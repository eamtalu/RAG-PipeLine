"""The stock level settings of a data space, stored per site and per item at a site (chunk 336).

A setting not stored is the site's, then the default in levels.py, so a scope keeps only what a
person changed. A high and its medium are written and removed together. Read with the application's
own session: the table is not in the scoped reader's registry. Used by the stock agent (through the
runner), level_commands.py and the LEVELS mirror row.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.dialects.postgresql import insert

from app.persistence.models.advisory import StockLevelSetting, StockLevelVersion
from app.services.advisories import levels
from app.services.scoped_data import company_for

#: A store of settings by scope: (site, None) is the whole site, (site, item) one item there.
Settings = Mapping[tuple[str, str | None], Mapping[str, Decimal]]


#: Read the data space's enabled company when the caller does not name one.
_ENABLED = object()


async def rows_of(db: AsyncSession, customer_code: str, company: str | None) -> list[StockLevelSetting]:
    """Every stored setting of one company of the data space, by site, item and key."""
    return list((await db.execute(
        select(StockLevelSetting).where(StockLevelSetting.customer_code == customer_code, _company_is(company))
        .order_by(StockLevelSetting.site_id, StockLevelSetting.item_number.nulls_first(), StockLevelSetting.setting)
    )).scalars())


def by_scope(rows: Iterable) -> dict[tuple[str, str | None], dict[str, Decimal]]:
    """The settings grouped by scope, as levels.rules_for reads them.

    >>> from types import SimpleNamespace as R
    >>> by_scope([R(site_id="BRI", item_number=None, setting="release.high", value=Decimal("8"))])
    {('BRI', None): {'release.high': Decimal('8')}}
    """
    out: dict[tuple[str, str | None], dict[str, Decimal]] = {}
    for row in rows:
        out.setdefault((row.site_id, row.item_number), {})[row.setting] = Decimal(row.value)
    return out


async def settings_of(db: AsyncSession, customer_code: str,
                      company=_ENABLED) -> dict[tuple[str, str | None], dict[str, Decimal]]:
    """One company's settings by scope: {("BRI", None): {...}, ("BRI", "104562"): {...}}; the data
    space's enabled company unless one is named, because an item number is a company's own."""
    if company is _ENABLED:
        company = await company_for(db, customer_code)
    return by_scope(await rows_of(db, customer_code, company))


def _company_is(company: str | None):
    return StockLevelSetting.company.is_(None) if company is None else StockLevelSetting.company == company


async def bump_version(db: AsyncSession, customer_code: str, company: str | None, site_id: str, *,
                       now: datetime) -> int:
    """Move a site's stock level version on, in the caller's transaction; the new version.

    (BRI never changed) -> 1 ; (BRI changed twice before) -> 3
    """
    stmt = insert(StockLevelVersion).values(id=uuid.uuid4(), customer_code=customer_code, company=company,
                                            site_id=site_id, version=1, updated_at=now)
    stmt = stmt.on_conflict_do_update(constraint="uq_stock_level_versions_site",
                                      set_={"version": StockLevelVersion.version + 1, "updated_at": now})
    return int((await db.execute(stmt.returning(StockLevelVersion.version))).scalar_one())


async def bump_versions(db: AsyncSession, customer_code: str, company: str | None, site_ids: list[str], *,
                        now: datetime) -> None:
    """Move every listed site's version on in one statement (a stock run replaced the Not raised lists),
    so a LEVELS row built before the run carries an older version and is refused (chunk 336e).

    (["BRI", "LON"], never changed) -> both at 1 ; ([]) -> nothing sent
    """
    if not site_ids:
        return
    stmt = insert(StockLevelVersion).values([
        {"id": uuid.uuid4(), "customer_code": customer_code, "company": company, "site_id": site_id,
         "version": 1, "updated_at": now} for site_id in dict.fromkeys(site_ids)])
    await db.execute(stmt.on_conflict_do_update(
        constraint="uq_stock_level_versions_site",
        set_={"version": StockLevelVersion.version + 1, "updated_at": stmt.excluded.updated_at}))


async def versions_of(db: AsyncSession, customer_code: str, company: str | None) -> dict[str, int]:
    """Each changed site's stock level version for one company: {"BRI": 3}; a site never changed is absent."""
    rows = (await db.execute(select(StockLevelVersion.site_id, StockLevelVersion.version).where(
        StockLevelVersion.customer_code == customer_code,
        StockLevelVersion.company.is_(None) if company is None else StockLevelVersion.company == company))).all()
    return {site: int(version) for site, version in rows}


def of_site(settings: Settings, site_id: str) -> dict:
    """One site's settings, its own and its items', from a store of settings by scope.

    >>> of_site({("BRI", None): {"release.high": Decimal("8")}, ("LON", None): {}}, "BRI")
    {('BRI', None): {'release.high': Decimal('8')}}
    """
    return {scope: dict(values) for scope, values in settings.items() if scope[0] == site_id and values}


async def site_settings_of(db: AsyncSession, customer_code: str, company: str | None, site_id: str) -> dict:
    """One site's settings as they are now, in the shape of_site gives, for a writer that must not
    publish an older snapshot. (BRI with KG 25 / 5) -> {("BRI", None): {"count.KG.high": 25, ...}}"""
    rows = (await db.execute(select(StockLevelSetting).where(
        StockLevelSetting.customer_code == customer_code, _company_is(company),
        StockLevelSetting.site_id == site_id))).scalars()
    return of_site(by_scope(rows), site_id)


def keys_of(group: str, *, scope: str, unit: str | None = None) -> tuple[str, ...]:
    """The keys one group covers at a scope; a site's size limits of every unit when no unit is named.

    >>> keys_of("count", scope="site", unit="KG"), keys_of("count", scope="item")
    (('count.KG.high', 'count.KG.medium'), ('count.high', 'count.medium'))
    >>> len(keys_of("count", scope="site")), keys_of("release", scope="item")
    (6, ('release.high', 'release.medium'))
    """
    if group == "count":
        if scope == "item":
            return ("count.high", "count.medium")
        units = (unit,) if unit else levels.COUNT_UNITS
        return tuple(f"count.{u}.{which}" for u in units for which in ("high", "medium"))
    if group == "noise":
        return levels.NOISE_SETTINGS
    if group == "release":
        return levels.RELEASE_SETTINGS
    raise ValueError(f"group must be one of {', '.join(levels.GROUP_FIELDS)}")


def _scope(customer_code: str, company: str | None, site_id: str, item: str | None) -> list:
    return [StockLevelSetting.customer_code == customer_code, _company_is(company), StockLevelSetting.site_id == site_id,
            StockLevelSetting.item_number.is_(None) if item is None else StockLevelSetting.item_number == item]


async def set_values(db: AsyncSession, customer_code: str, company: str | None, site_id: str, item: str | None,
                     values: Mapping[str, Decimal], *, actor: str, now: datetime) -> dict[str, Decimal]:
    """Store checked values for one scope, replacing those keys; the values they had. The caller commits.

    (cc, "BRI", None, {count.KG.high: 25, count.KG.medium: 5}) -> {} the first time ; the old pair after
    """
    # Step 1: Read what the keys held, for the audit line and the receipt
    rows = {r.setting: r for r in (await db.execute(
        select(StockLevelSetting).where(*_scope(customer_code, company, site_id, item),
                                        StockLevelSetting.setting.in_(list(values))))).scalars()}
    before = {key: Decimal(row.value) for key, row in rows.items()}
    # Step 2: Update in place or add, so the unique scope never sees two rows of one key
    for key, value in values.items():
        if key in rows:
            rows[key].value, rows[key].updated_by, rows[key].updated_at = value, actor, now
        else:
            db.add(StockLevelSetting(customer_code=customer_code, company=company, site_id=site_id, item_number=item,
                                     setting=key,
                                     value=value, updated_by=actor, updated_at=now))
    await db.flush()
    return before


async def reset(db: AsyncSession, customer_code: str, company: str | None, site_id: str, item: str | None,
                keys: Iterable[str]) -> dict[str, Decimal]:
    """Remove a scope's own values of the keys, so the level above shows; the values removed."""
    wanted = list(keys)
    rows = list((await db.execute(select(StockLevelSetting).where(
        *_scope(customer_code, company, site_id, item), StockLevelSetting.setting.in_(wanted)))).scalars())
    before = {r.setting: Decimal(r.value) for r in rows}
    await db.execute(delete(StockLevelSetting).where(*_scope(customer_code, company, site_id, item),
                                                     StockLevelSetting.setting.in_(wanted)))
    await db.flush()
    return before
