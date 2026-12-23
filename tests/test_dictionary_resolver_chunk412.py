"""Chunk 412 (Gate 2 chunk M, second part): sources, mappings and the resolver.

A source is where facts can come from (a fixed-rule builder, an approved database view, a read-only
API). A mapping binds a published metric to a source for one customer, for some or all of its
sites, over a covered period, with an explicit precedence. The resolver is code, not a model: for
a metric, a site and a window it picks the one published mapping that covers them, by the lowest
precedence number; the same inputs always give the same source (owner, 22 Dec 2026, Q1 a, Q3 a).

Example: fill rate at Brighton for 21 Dec is mapped to the WMS builder (precedence 1) and to a
vendor API (precedence 2); the resolver picks the WMS. A site outside the person's scope, a
window no mapping covers, or two mappings with equal precedence give a reason, never a number.
"""

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMapping,
    DictionaryMetric,
    DictionaryRoleGrant,
    DictionarySource,
    DictionaryTerm,
)
from app.services.business_dictionary import mappings, resolver
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.mappings import MappingDraft, MappingView
from app.services.business_dictionary.metrics import DictionaryError, MetricDraft, NotAPublisher

KEY, CC = "test_fill_412", "dict412"
OWNER, DATA_OWNER = "owner-412", "data-owner-412"
NOW = datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc)
DAY = date(2026, 12, 21)

METRIC = MetricDraft(key=KEY, name="Fill rate 412", counts="units picked of units expected",
                     grain="pick line", window="event time", missing_data="left out",
                     unit="share", builder="fill_rate.2", output="fill_rate",
                     aliases=("fill rate 412",))


def _view(source: str, precedence: int, *, sites=None, covers_from=None, covers_to=None,
          version: int = 1) -> MappingView:
    return MappingView(metric_key=KEY, source_key=source, customer_code=CC, sites=sites,
                       covers_from=covers_from, covers_to=covers_to, precedence=precedence,
                       version=version, adapter="report_builder:fill_rate")


# ---- the choice itself: pure, so the rules are pinned without a database ----

def test_the_lowest_precedence_covering_mapping_wins():
    chosen = resolver.choose([_view("vendor_api", 2), _view("wms", 1)], site="BRI",
                             start=DAY, end=DAY)
    assert chosen.source_key == "wms"


def test_a_mapping_for_other_sites_or_another_period_does_not_cover():
    views = [_view("wms", 1, sites=("LON",)), _view("vendor_api", 2, covers_from=date(2027, 1, 1))]
    with pytest.raises(resolver.Unsupported) as refused:
        resolver.choose(views, site="BRI", start=DAY, end=DAY)
    assert refused.value.reason == "no_coverage"


def test_a_mapping_must_cover_the_whole_window_not_part_of_it():
    views = [_view("wms", 1, covers_from=date(2026, 12, 20), covers_to=date(2026, 12, 21))]
    assert resolver.choose(views, site="BRI", start=date(2026, 12, 20), end=DAY).source_key == "wms"
    with pytest.raises(resolver.Unsupported, match="no_coverage"):
        resolver.choose(views, site="BRI", start=date(2026, 12, 19), end=DAY)


def test_two_covering_mappings_with_equal_precedence_are_refused_never_guessed():
    with pytest.raises(resolver.Unsupported) as refused:
        resolver.choose([_view("wms", 1), _view("vendor_api", 1)], site="BRI", start=DAY, end=DAY)
    assert refused.value.reason == "ambiguous_precedence"


def test_the_same_inputs_always_give_the_same_source():
    views = [_view("vendor_api", 2), _view("wms", 1), _view("other", 3)]
    picks = {resolver.choose(list(order), site="BRI", start=DAY, end=DAY).source_key
             for order in (views, views[::-1], views[1:] + views[:1])}
    assert picks == {"wms"}


# ---- the stored lifecycle and the resolve call ----

async def _wipe():
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
        await db.execute(delete(DictionarySource).where(DictionarySource.source_key.in_(
            ["wms_412", "vendor_412"])))
        await db.execute(delete(DictionaryTerm).where(DictionaryTerm.metric_key == KEY))
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == KEY))
        await db.execute(delete(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal.in_([OWNER, DATA_OWNER])))
        await db.commit()


@pytest.fixture(autouse=True)
def test_adapters(monkeypatch):
    """One adapter per source (a source must have its own adapter): test adapters that stand in
    for the WMS builder, so precedence can be tested between several sources."""
    from app.services import source_adapters

    names = ["test:vendor"] + [f"test:far_{i}" for i in range(3, 106)]
    monkeypatch.setattr(source_adapters, "ADAPTERS", {**source_adapters.ADAPTERS,
                        **{n: source_adapters.ADAPTERS["report_builder:fill_rate"] for n in names}})
    monkeypatch.setattr(source_adapters, "ADAPTER_KINDS", {**source_adapters.ADAPTER_KINDS,
                        **{n: ("builder", "database") for n in names}})
    monkeypatch.setattr(source_adapters, "ADAPTER_OUTPUTS", {**source_adapters.ADAPTER_OUTPUTS,
                        **{n: ("fill_rate",) for n in names}})


@pytest.fixture
async def published_metric():
    await _wipe()
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.create_draft(METRIC, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    await mappings.add_source("wms_412", kind="builder", adapter="report_builder:fill_rate",
                              description="the WMS pick confirmations", by=OWNER, now=NOW)
    await mappings.add_source("vendor_412", kind="database", adapter="test:vendor",
                              description="a read-only vendor API", by=OWNER, now=NOW)
    yield
    await _wipe()


async def _publish_mapping(source: str, precedence: int, by: str = OWNER, **over) -> int:
    draft = MappingDraft(metric_key=KEY, source_key=source, customer_code=CC,
                         precedence=precedence, **over)
    version = await mappings.create_draft(draft, by=by, now=NOW)
    await mappings.approve(CC, KEY, source, version, by=by, now=NOW)
    await mappings.publish(CC, KEY, source, version, by=by, now=NOW)
    return version


async def test_resolve_picks_the_published_mapping_by_precedence_and_records_why(published_metric):
    await _publish_mapping("vendor_412", 2)
    await _publish_mapping("wms_412", 1)
    picked = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert (picked.metric.key, picked.metric.version) == (KEY, 1)
    assert (picked.source_key, picked.adapter, picked.mapping_version) == (
        "wms_412", "report_builder:fill_rate", 1)
    assert picked.rule == "precedence 1 of 2 covering mappings"


async def test_a_site_outside_the_persons_scope_is_refused_before_any_source(published_metric):
    await _publish_mapping("wms_412", 1)
    with pytest.raises(resolver.Unsupported) as refused:
        await resolver.resolve(KEY, customer_code=CC, site="LON", allowed_sites=("BRI",),
                               start=DAY, end=DAY)
    assert refused.value.reason == "not_in_scope"


async def test_no_published_metric_or_no_published_mapping_gives_a_reason(published_metric):
    with pytest.raises(resolver.Unsupported, match="no_published_metric"):
        await resolver.resolve("no_such_metric", customer_code=CC, site="BRI",
                               allowed_sites=("BRI",), start=DAY, end=DAY)
    draft = MappingDraft(metric_key=KEY, source_key="wms_412", customer_code=CC, precedence=1)
    await mappings.create_draft(draft, by=OWNER, now=NOW)  # a draft is not served
    with pytest.raises(resolver.Unsupported, match="no_coverage"):
        await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                               start=DAY, end=DAY)


async def test_a_customer_data_owner_publishes_that_customers_mapping_only(published_metric):
    await dictionary.grant_publisher(DATA_OWNER, scope=CC, granted_by="server operator", now=NOW)
    assert await _publish_mapping("wms_412", 1, by=DATA_OWNER) == 1
    other = MappingDraft(metric_key=KEY, source_key="wms_412", customer_code="another-412",
                         precedence=1)
    version = await mappings.create_draft(other, by=DATA_OWNER, now=NOW)
    with pytest.raises(NotAPublisher):
        await mappings.approve("another-412", KEY, "wms_412", version, by=DATA_OWNER, now=NOW)
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(
            DictionaryMapping.customer_code == "another-412"))
        await db.commit()


async def test_a_mapping_must_name_a_known_source_and_a_published_metric(published_metric):
    with pytest.raises(DictionaryError, match="source"):
        await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="nowhere",
                                                 customer_code=CC, precedence=1), by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="metric"):
        await mappings.create_draft(MappingDraft(metric_key="no_such_metric",
                                                 source_key="wms_412", customer_code=CC,
                                                 precedence=1), by=OWNER, now=NOW)


async def test_a_published_mapping_never_changes_and_a_new_version_retires_it(published_metric):
    await _publish_mapping("wms_412", 1)
    await _publish_mapping("wms_412", 3)
    picked = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert picked.mapping_version == 2
    async with async_session() as db:
        from sqlalchemy import select

        statuses = (await db.execute(select(DictionaryMapping.version, DictionaryMapping.status)
                                     .where(DictionaryMapping.customer_code == CC)
                                     .order_by(DictionaryMapping.version))).all()
    assert [tuple(row) for row in statuses] == [(1, "retired"), (2, "published")]


# ---- Codex review of step M, 22 Dec 2026 ----

async def test_review_a_mapping_serves_only_its_approved_metric_version(published_metric):
    await _publish_mapping("wms_412", 1)
    second = MetricDraft(**{**METRIC.__dict__, "counts": "a changed meaning"})
    await dictionary.create_draft(second, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
    with pytest.raises(resolver.Unsupported, match="no_coverage"):
        await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                               start=DAY, end=DAY)
    await _publish_mapping("wms_412", 1)  # re-mapped after a compatibility review
    picked = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert (picked.metric.version, picked.mapping_version) == (2, 2)


async def test_review_resolve_by_a_word_uses_the_version_that_owns_it(published_metric):
    await _publish_mapping("wms_412", 1)
    picked = await resolver.resolve("Fill-Rate 412", customer_code=CC, site="BRI",
                                    allowed_sites=("BRI",), start=DAY, end=DAY)
    assert (picked.metric.key, picked.metric.version) == (KEY, 1)


async def test_review_coverage_and_precedence_are_applied_before_any_cutoff(published_metric):
    for i in range(3, 106):
        await mappings.add_source(f"far_412_{i}", kind="builder",
                                  adapter=f"test:far_{i}", description="elsewhere",
                                  by=OWNER, now=NOW)
        await _publish_mapping(f"far_412_{i}", i, sites=("LON",))
    await _publish_mapping("wms_412", 200, sites=("BRI",))
    picked = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert picked.source_key == "wms_412"
    async with async_session() as db:
        await db.execute(delete(DictionaryMapping).where(DictionaryMapping.customer_code == CC))
        far = DictionarySource.source_key.like("far_412_%")
        await db.execute(delete(DictionarySource).where(far))
        await db.commit()


async def test_review_a_source_without_a_working_adapter_is_refused(published_metric):
    with pytest.raises(DictionaryError, match="adapter"):
        await mappings.add_source("ghost_412", kind="api", adapter="mock_api:nothing",
                                  description="no code", by=OWNER, now=NOW)


# ---- Codex's second review of step M, 22 Dec 2026 ----

async def test_review2_a_mapping_for_the_next_metric_version_is_staged_without_losing_coverage(
        published_metric):
    await _publish_mapping("wms_412", 1)
    second = MetricDraft(**{**METRIC.__dict__, "counts": "a changed meaning"})
    await dictionary.create_draft(second, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    # stage the mapping for v2 before cutover: v1 keeps its coverage meanwhile
    staged = await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="wms_412",
                                                      customer_code=CC, precedence=1),
                                         by=OWNER, now=NOW, metric_version=2)
    await mappings.approve(CC, KEY, "wms_412", staged, by=OWNER, now=NOW)
    await mappings.publish(CC, KEY, "wms_412", staged, by=OWNER, now=NOW)
    before = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert (before.metric.version, before.mapping_version) == (1, 1)
    await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
    after = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                   start=DAY, end=DAY)
    assert (after.metric.version, after.mapping_version) == (2, staged)


async def test_review2_a_stale_mapping_publish_cannot_retire_the_current_one(published_metric,
                                                                             monkeypatch):
    """A v1 mapping publish pauses after its checks while metric v2 and its mapping publish; on
    resuming it must not retire the v2 mapping."""
    import asyncio

    stale = await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="wms_412",
                                                     customer_code=CC, precedence=1),
                                        by=OWNER, now=NOW)
    await mappings.approve(CC, KEY, "wms_412", stale, by=OWNER, now=NOW)
    second = MetricDraft(**{**METRIC.__dict__, "counts": "a changed meaning"})
    await dictionary.create_draft(second, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)
    current = await mappings.create_draft(MappingDraft(metric_key=KEY, source_key="wms_412",
                                                       customer_code=CC, precedence=1),
                                          by=OWNER, now=NOW, metric_version=2)
    await mappings.approve(CC, KEY, "wms_412", current, by=OWNER, now=NOW)

    paused, resume = asyncio.Event(), asyncio.Event()
    real = mappings._require_supplies

    def slow(adapter, output):
        real(adapter, output)

    async def cut_over():
        await paused.wait()
        await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
        await mappings.publish(CC, KEY, "wms_412", current, by=OWNER, now=NOW)
        resume.set()

    real_publisher = mappings._require_publisher

    async def pausing_publisher(db, by, customer_code):
        await real_publisher(db, by, customer_code)
        if not paused.is_set():
            paused.set()
            try:
                await asyncio.wait_for(resume.wait(), timeout=1)
            except asyncio.TimeoutError:
                pass  # the cut-over waits for this publish's locks; let it finish first

    monkeypatch.setattr(mappings, "_require_publisher", pausing_publisher)
    results = await asyncio.gather(mappings.publish(CC, KEY, "wms_412", stale, by=OWNER, now=NOW),
                                   cut_over(), return_exceptions=True)
    monkeypatch.setattr(mappings, "_require_publisher", real_publisher)
    picked = await resolver.resolve(KEY, customer_code=CC, site="BRI", allowed_sites=("BRI",),
                                    start=DAY, end=DAY)
    assert (picked.metric.version, picked.mapping_version) == (2, current), results


async def test_review2_an_api_source_cannot_run_the_wms_builder(published_metric):
    with pytest.raises(DictionaryError, match="kind"):
        await mappings.add_source("fake_api_412", kind="api", adapter="report_builder:fill_rate",
                                  description="labelled vendor, reads WMS", by=OWNER, now=NOW)



# ---- Codex's third review of step M, 22 Dec 2026 ----

async def test_review3_two_sources_can_never_share_one_adapter(published_metric):
    """Two source records on one adapter would run the same read under two labels."""
    with pytest.raises(DictionaryError, match="already backs"):
        await mappings.add_source("wms_copy_412", kind="builder",
                                  adapter="report_builder:fill_rate", description="same read",
                                  by=OWNER, now=NOW)
