"""Changing the numbers that decide a stock level, from the Teams app (chunk 336).

- `stock_levels_set` {site_id, item?, group, unit?, values}: a group's values for a site, or for
  one item at a site (count: high and medium; noise: high_share and gap_share in percent, gap_units;
  release: high and medium);
- `stock_levels_reset` {site_id, item?, group, unit?}: the scope's own values go, the level above
  shows again.

Whoever holds `set_stock_levels` changes the sites they hold: a Supervisor their own, an Ops
manager or Admin every site they see. Refused on test data (commands.DATA_ACTION_PREFIXES). Every
change and every refusal is one audit line; the site's LEVELS row is mirrored at once. Used by
app/services/teams/commands.py.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.tenant_site import TenantSite
from app.services import access
from app.services.advisories import level_mirror, level_settings, levels
from app.services.advisories.agents import stock
from app.services.scoped_data import company_for
from app.services.teams.command_outcome import CommandOutcome, Refused, receipt
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings

logger = logging.getLogger(__name__)

KINDS = ("stock_levels_set", "stock_levels_reset")
CAPABILITY = "set_stock_levels"
#: How a noise rule reads in a receipt.
NOISE_WORDS = {"noise.high_share": "high noise rule", "noise.gap_share": "medium and low noise rule",
               "noise.gap_units": "fewest units for a low gap"}
#: How the level a value came from reads after "was" or "back to".
FROM_WORDS = {None: "default", "site": "this site", "item": "this item"}


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None,
              now: datetime | None = None) -> CommandOutcome:
    """Run one stock level command for the job's sender; the line the page shows.

    (supervisor of BRI: set BRI KG 25 / 5) -> "Brighton KG: high 25 kg, medium 5 kg (was 10 kg and 2 kg, default)" ;
    (the same for LON) -> Refused, audited ; (picker) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no stock level command")
    now = now or datetime.now(timezone.utc)
    payload = dict(command.payload)
    site_id = str(payload.get("site_id") or "").strip()
    item = str(payload.get("item") or "").strip() or None
    factory = session_factory or async_session
    async with factory() as db:
        try:
            text, detail = await _apply(db, job, command.kind, payload, site_id, item, now)
        except Refused as exc:
            # Step 3: A refusal is audited too, so an Admin sees who tried to change a site they do not hold
            await db.rollback()
            await _audit(db, job, command.kind, site_id, item, "refused", f"refused: {exc}", {"reason": str(exc)}, now)
            await db.commit()
            raise
        await _audit(db, job, command.kind, site_id, item, "allowed", text, detail, now)
        await db.commit()
        # Step 4: Mirror the site's LEVELS row now, so the panel shows the change on its next poll
        writer = mirror if mirror is not None else build_mirror_writer_from_settings()
        if writer is not None:
            try:
                await level_mirror.mirror_customer(db, writer, job.customer_code, now=now, site_id=site_id)
            except Exception:
                logger.warning("stock_levels.mirror_failed customer=%s", job.customer_code, exc_info=True)
        return CommandOutcome(text, (receipt(text, reference=site_id, now=now),))


async def _apply(db: AsyncSession, job: QuestionJob, kind: str, payload: dict, site_id: str, item: str | None,
                 now: datetime) -> tuple[str, dict]:
    """Check who asks, what for and the values, then store; the receipt line and the audit detail."""
    # Step 1: The sender may set stock levels, and holds the site, otherwise nothing is read further
    record = await access.access_record_for(db, job.customer_code, job.sender_object_id)
    if record is None or not record.is_active:
        raise Refused("you have no active access record")
    if not access.decide(record, CAPABILITY).is_allowed:
        raise Refused(f"{record.role_name or record.role_code} may not set stock levels; "
                      "an Admin sets that under What each role can do")
    site = (await db.execute(select(TenantSite).where(TenantSite.customer_code == job.customer_code,
                                                      TenantSite.site_id == site_id))).scalar_one_or_none()
    if site is None:
        raise Refused(f"site {site_id or '(none)'} is not one of this customer's sites")
    if not access.decide(record, CAPABILITY, site_id).is_allowed:
        raise Refused(f"{site.name} is not one of your sites")
    # Step 2: The item must be known, and for its size limits its unit too, because a limit in an
    # unknown unit could not be judged against any count
    scope = "item" if item else "site"
    name, unit = None, payload.get("unit")
    if item:
        name, unit = await _item_facts(db, job.customer_code, item, now)
    group = str(payload.get("group") or "")
    if group == "count" and item and unit is None:
        raise Refused(f"the unit of item {item} is not known yet, so its size limits cannot be set")
    keys = _keys(group, scope, unit)
    # the settings belong to the company they are made in, as an item number does (chunk 292)
    company = await company_for(db, job.customer_code)
    settings = await level_settings.settings_of(db, job.customer_code, company)
    was = levels.rules_for(settings, site_id, item, unit)
    label = f"{site.name}, {name} ({item})" if item else site.name
    if kind == "stock_levels_set":
        try:
            values = levels.checked_values(group, dict(payload.get("values") or {}), unit=unit, scope=scope)
        except ValueError as exc:
            raise Refused(str(exc)) from None
        before = await level_settings.set_values(db, job.customer_code, company, site_id, item, values,
                                                 actor=job.sender_name or job.sender_object_id, now=now)
        # the site's version moves on with the change, so an older LEVELS row is refused (chunk 336e)
        await level_settings.bump_version(db, job.customer_code, company, site_id, now=now)
        now_rules = levels.rules_for(await level_settings.settings_of(db, job.customer_code, company), site_id, item, unit)
        text = f"{label}{_unit_words(group, scope, unit)}: {_describe(group, now_rules, unit, values)} " \
               f"(was {_describe(group, was, unit, values, plain=True)}, {_source(group, was, unit, values)})"
        return text, {"group": group, "unit": unit, "item": item, "before": _plain(before), "after": _plain(values)}
    before = await level_settings.reset(db, job.customer_code, company, site_id, item, keys)
    await level_settings.bump_version(db, job.customer_code, company, site_id, now=now)
    after = await level_settings.settings_of(db, job.customer_code, company)
    shown = dict.fromkeys(keys)
    if group == "count" and scope == "site" and unit is None:
        # every unit of the site went back, so each is named (Codex review of PR #204)
        rules = levels.rules_for(after, site_id, None, None)
        units = ", ".join(f"{u} {_describe(group, rules, u, shown, plain=True)}" for u in levels.COUNT_UNITS)
        return f"{label} size limits back to the default ({units})", \
            {"group": group, "unit": None, "item": item, "before": _plain(before), "after": {}}
    now_rules = levels.rules_for(after, site_id, item, unit)
    text = f"{label}{_unit_words(group, scope, unit)} {_group_words(group)} back to the " \
           f"{_source(group, now_rules, unit, shown)} ({_describe(group, now_rules, unit, shown, plain=True)})"
    return text, {"group": group, "unit": unit, "item": item, "before": _plain(before), "after": {}}


def _keys(group: str, scope: str, unit: str | None) -> tuple[str, ...]:
    try:
        return level_settings.keys_of(group, scope=scope, unit=unit if scope == "site" else None)
    except ValueError as exc:
        raise Refused(str(exc)) from None


async def _item_facts(db: AsyncSession, customer_code: str, item: str, now: datetime) -> tuple[str, str | None]:
    """The item's name and basic unit from the lookups, or Refused when the lookups do not know it."""
    company = await company_for(db, customer_code)
    names = await stock.descriptions_of(db, customer_code, {item}, now)
    if item not in names:
        raise Refused(f"item {item} is not known; check the item number")
    units = await stock.units_of(db, customer_code, [{"company": company, "item": item}], now)
    return names[item], units.get((company, item))


def _unit_words(group: str, scope: str, unit: str | None) -> str:
    return f" {unit}" if group == "count" and scope == "site" and unit else ""


def _group_words(group: str) -> str:
    return {"count": "size limits", "noise": "noise rules", "release": "release limits"}[group]


def _describe(group: str, rules: levels.LevelRules, unit: str | None, values: dict, *, plain: bool = False) -> str:
    """The values a group now has, as a receipt reads them: 'high 25 kg, medium 5 kg' or '25 kg and 5 kg'."""
    if group == "count":
        high, medium = rules.count_limits[unit]
        a, b = levels.amount(high, unit), levels.amount(medium, unit)
        return f"{a} and {b}" if plain else f"high {a}, medium {b}"
    if group == "release":
        high, medium = rules.release_bands
        return f"{high} and {medium}" if plain else f"release limits high {high}, medium {medium}"
    parts = []
    for key in levels.NOISE_SETTINGS:
        if key in values:
            value = {"noise.high_share": rules.high_share, "noise.gap_share": rules.gap_share,
                     "noise.gap_units": rules.gap_units}[key]
            shown = levels.percent(value, places=2) if key.endswith("_share") else levels.amount(value, unit)
            parts.append(shown if plain else f"{NOISE_WORDS[key]} {shown}")
    return ", ".join(parts)


def _source(group: str, rules: levels.LevelRules, unit: str | None, values: dict) -> str:
    """Where a group's values came from: the default, this site or this item."""
    if group == "count":
        return FROM_WORDS[rules.sources.get(f"count.{unit}")]
    if group == "release":
        return FROM_WORDS[rules.sources.get("release")]
    sources = {rules.sources.get(key) for key in levels.NOISE_SETTINGS if key in values}
    return FROM_WORDS[sources.pop()] if len(sources) == 1 else "mixed"


def _plain(values: dict[str, Decimal]) -> dict[str, str]:
    return {key: levels.plain_amount(value) for key, value in values.items()}


async def _audit(db: AsyncSession, job: QuestionJob, kind: str, site_id: str, item: str | None, decision: str,
                 text: str, detail: dict, now: datetime) -> None:
    await access.record_audit_event(
        db, job.customer_code, actor_object_id=job.sender_object_id, actor_name=job.sender_name,
        action=kind.replace("stock_levels_", "stock_levels."), decision=decision, capability_code=CAPABILITY,
        subject_kind="item" if item else "site", subject_id=item or site_id, site_id=site_id or None,
        request_id=job.job_id, text=f"{job.sender_name or job.sender_object_id}: {text}", detail=detail, at=now)
