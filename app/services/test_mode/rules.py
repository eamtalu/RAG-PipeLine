"""Give a test space the analytics rules of its live space, and keep its own data (chunk 305).

The owner, 6 Dec 2026: Test "should mimic all the live rules but data should be used whatever is in
test company site". A space's rules are its lookups, settlements, field meanings and metrics: rows
that say how calls become figures, never the figures themselves. The copy writes only into a test
space linked to a live one (`customers.test_of`), never overwrites a rule the test space already has
(a different one is reported and left alone), and fills each new lookup and settlement from the test
space's own facts, so Overview and Pick releases in Test count the test company's calls.
Advisory agents, Deliveries at risk settings and notification rules are not copied: nothing runs or
fires for a test space in this version (owner, 5 Dec 2026). Run by scripts/copy_test_rules.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.analytics_field_meaning import AnalyticsFieldMeaning
from app.persistence.models.analytics_lookup import AnalyticsLookup
from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_settlement import AnalyticsSettlement
from app.persistence.models.customer import Customer, LogSpaceEnvironment
from app.services.analytics import lookup_store, rule_checks, settle_store

KINDS = ("lookups", "settlements", "meanings", "metrics")
#: The columns that ARE each rule; ids, owners and times are not, so they never make two rules differ.
_CONTENT = {
    "lookups": ("description", "key_field", "attributes", "enabled"),
    "settlements": ("description", "definition", "enabled"),
    "meanings": ("description", "unit", "kind"),
    "metrics": ("description", "dimensions", "measures", "filter", "source", "grains", "status"),
}
#: Copied with the rule but not compared: who reviewed a field's meaning stays theirs.
_CARRIED = {"meanings": ("reviewed_at", "reviewed_by")}
_MODELS = {"lookups": AnalyticsLookup, "settlements": AnalyticsSettlement,
           "meanings": AnalyticsFieldMeaning, "metrics": AnalyticsMetric}
#: How far back a new lookup reads the test space's facts; the test space keeps months of calls.
LOOKUP_DAYS = 400


def _empty() -> dict[str, list[str]]:
    return {kind: [] for kind in KINDS}


@dataclass
class RulesCopy:
    """What one copy did, rule names by kind, and how many rows the new rules built."""

    copied: dict[str, list[str]] = field(default_factory=_empty)
    same: dict[str, list[str]] = field(default_factory=_empty)
    different: dict[str, list[str]] = field(default_factory=_empty)
    refused: dict[str, list[str]] = field(default_factory=dict)
    settled: dict[str, int] = field(default_factory=dict)
    harvested: dict[str, int] = field(default_factory=dict)


def _name(kind: str, row) -> str:
    return row.field if kind == "meanings" else row.name


async def live_space_of(db: AsyncSession, test_space: str) -> str:
    """The live space a test space mirrors; raises ValueError for anything else.

    (tmp-test, linked to tmp-live) -> "tmp-live" ; (tmp-live, or a test space linked to nothing) -> ValueError
    """
    row = await db.scalar(select(Customer).where(Customer.customer_code == test_space))
    if row is None or row.environment != LogSpaceEnvironment.test or not row.test_of:
        raise ValueError(f"{test_space!r} is not a test space linked to a live one; nothing was copied")
    return row.test_of


async def copy_from_live(db: AsyncSession, test_space: str, *, actor: str, lookup_days: int = LOOKUP_DAYS,
                         should_commit: bool = True) -> RulesCopy:
    """Copy every live rule the test space lacks, build it from the test data, and commit once.

    A dry run (should_commit=False) does all the work and rolls it back, so the report shows what
    a real run would write.
    (tmp-test lacking pick_release) -> copied pick_release, settled N keys ; (run again) -> copies nothing
    """
    # Step 1: Refuse anything but a linked test space before reading a rule, so a typo can never
    # write rules into a live space
    live_space = await live_space_of(db, test_space)
    report = RulesCopy()
    # Step 2: Meanings and metrics first, then lookups, then settlements, because a settlement may read
    # a lookup and is checked against the lookups the test space declares
    for kind in ("meanings", "metrics", "lookups", "settlements"):
        await _copy_kind(db, kind, live_space, test_space, actor, lookup_days, report)
    if should_commit:
        await db.commit()
    else:
        await db.rollback()
    return report


async def _copy_kind(db: AsyncSession, kind: str, live_space: str, test_space: str, actor: str,
                     lookup_days: int, report: RulesCopy) -> None:
    """One kind of rule: compare by name, copy what is missing, fill the new ones from the test facts."""
    model = _MODELS[kind]
    live_rows = (await db.execute(select(model).where(model.customer_code == live_space))).scalars().all()
    held = {_name(kind, r): r for r in (await db.execute(
        select(model).where(model.customer_code == test_space))).scalars().all()}
    for live in sorted(live_rows, key=lambda r: _name(kind, r)):
        name = _name(kind, live)
        content = {column: getattr(live, column) for column in _CONTENT[kind]}
        # Step 1: A rule the test space has is never touched, the same or not, so a tester's change
        # survives every later copy
        if name in held:
            mine = {column: getattr(held[name], column) for column in _CONTENT[kind]}
            (report.same if mine == content else report.different)[kind].append(name)
            continue
        # Step 2: Check it against what the test space approved, as the API would, otherwise it
        # would settle or harvest nothing without a word
        problems = await _problems(db, kind, test_space, live)
        if problems:
            report.refused[name] = problems
            continue
        # Step 3: Write it, then build its rows from the test facts so the pages show them at once
        carried = {column: getattr(live, column) for column in _CARRIED.get(kind, ())}
        identity = {"field": name} if kind == "meanings" else {"name": name}
        owner = {} if kind == "meanings" else {"created_by": actor}
        db.add(model(customer_code=test_space, **identity, **content, **carried, **owner))
        await db.flush()
        report.copied[kind].append(name)
        if kind == "lookups" and live.enabled:
            stats = await lookup_store.backfill(db, test_space, lookup_store.from_row(live), days=lookup_days)
            report.harvested[name] = int(stats.get("observed", 0))
        if kind == "settlements" and live.enabled:
            declared = settle_store.from_json(name, live.definition)
            report.settled[name] = await settle_store.resettle_all(db, test_space, declared)


async def _problems(db: AsyncSession, kind: str, test_space: str, live) -> list[str]:
    """Why the test space cannot take this rule; meanings and metrics are taken as they are."""
    if kind == "lookups":
        return await rule_checks.lookup_problems(db, test_space, lookup_store.from_row(live))
    if kind == "settlements":
        return await rule_checks.settlement_problems(db, test_space,
                                                     settle_store.from_json(live.name, live.definition))
    return []
