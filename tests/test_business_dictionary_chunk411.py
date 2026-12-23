"""Chunk 411 (Gate 2 chunk M, first part): the business dictionary's metric definitions.

A metric definition says what is counted, at what grain, over which window, how missing data is
handled, and which fixed-rule builder computes it (plan C10). It is versioned and moves through
draft -> approved -> published; a published version never changes, a newer published version
retires it, and any version can be blocked. Publishing needs the Data Publisher role: a grant with
a scope, never a hard-coded person (owner Q2 a). A shared definition needs a shared grant ("*"); a
grant for one customer can never publish a shared definition.
"""

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.business_dictionary import (
    DictionaryMetric,
    DictionaryRoleGrant,
    DictionaryTerm,
)
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.metrics import (
    DictionaryError,
    MetricDraft,
    NotAPublisher,
)

KEY = "test_fill_rate_411"
OWNER = "owner-object-411"
SUPERVISOR = "supervisor-object-411"
NOW = datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc)

DRAFT = MetricDraft(
    key=KEY,
    name="Fill rate",
    counts="units picked of units expected, over-picks never cancelling shortages",
    grain="pick line",
    window="a window of event time in the site's time zone",
    missing_data="a line with no expected quantity is left out and marks the result incomplete",
    unit="share",
    builder="fill_rate.2",
    output="fill_rate",
    aliases=("fill rate", "Fill-rate", "units fill rate"),
)


async def _wipe():
    async with async_session() as db:
        await db.execute(delete(DictionaryTerm).where(
            DictionaryTerm.metric_key.in_([KEY, KEY + "_twin"])))
        await db.execute(delete(DictionaryMetric).where(
            DictionaryMetric.metric_key.in_([KEY, KEY + "_twin"])))
        await db.execute(delete(DictionaryRoleGrant).where(
            DictionaryRoleGrant.principal.in_([OWNER, SUPERVISOR])))
        await db.commit()


@pytest.fixture
async def clean():
    await _wipe()
    yield
    await _wipe()


async def _published(version: int = 1) -> None:
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.approve(KEY, version, by=OWNER, now=NOW)
    await dictionary.publish(KEY, version, by=OWNER, now=NOW)


async def test_a_draft_becomes_approved_then_published_and_is_found_by_any_alias(clean):
    assert await dictionary.create_draft(DRAFT, by=OWNER, now=NOW) == 1
    assert await dictionary.published(KEY) is None
    await _published()

    metric = await dictionary.published(KEY)
    assert (metric.key, metric.version, metric.status) == (KEY, 1, "published")
    assert metric.builder == "fill_rate.2" and metric.output == "fill_rate"
    assert (metric.approved_by, metric.published_by) == (OWNER, OWNER)
    for words in ("fill rate", "FILL RATE", "fill-rate", "Units  fill rate"):
        assert (await dictionary.find_by_term(words)).key == KEY


async def test_publishing_needs_the_data_publisher_role(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    with pytest.raises(NotAPublisher):
        await dictionary.publish(KEY, 1, by=SUPERVISOR, now=NOW)
    assert await dictionary.published(KEY) is None


async def test_a_grant_for_one_customer_cannot_publish_a_shared_definition(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(SUPERVISOR, scope="tmp-live", granted_by="server operator",
                                     now=NOW)
    with pytest.raises(NotAPublisher, match="shared"):
        await dictionary.approve(KEY, 1, by=SUPERVISOR, now=NOW)


async def test_a_revoked_grant_publishes_nothing(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.revoke_publisher(OWNER, scope="*", now=NOW)
    with pytest.raises(NotAPublisher):
        await dictionary.approve(KEY, 1, by=OWNER, now=NOW)


async def test_only_an_approved_version_is_published_and_only_a_draft_is_approved(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    with pytest.raises(DictionaryError, match="approved"):
        await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="draft"):
        await dictionary.approve(KEY, 1, by=OWNER, now=NOW)


async def test_a_published_version_never_changes_and_a_new_version_retires_it(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await _published()
    with pytest.raises(DictionaryError, match="published"):
        await dictionary.update_draft(KEY, 1, DRAFT, by=OWNER)

    second = MetricDraft(**{**DRAFT.__dict__, "counts": "units picked of units expected, per unit"})
    assert await dictionary.create_draft(second, by=OWNER, now=NOW) == 2
    assert (await dictionary.published(KEY)).version == 1  # a draft changes nothing served
    await _published(version=2)
    assert (await dictionary.published(KEY)).version == 2
    assert (await dictionary.version(KEY, 1)).status == "retired"


async def test_a_blocked_version_is_never_served(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await _published()
    await dictionary.block(KEY, 1, reason="the settlement's rules changed", by=OWNER, now=NOW)
    assert await dictionary.published(KEY) is None
    assert await dictionary.find_by_term("fill rate") is None
    blocked = await dictionary.version(KEY, 1)
    assert (blocked.status, blocked.blocked_reason) == ("blocked", "the settlement's rules changed")


async def test_a_draft_must_name_a_builder_and_output_the_code_has(clean):
    with pytest.raises(DictionaryError, match="builder"):
        await dictionary.create_draft(MetricDraft(**{**DRAFT.__dict__, "builder": "guesswork"}),
                                      by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="output"):
        await dictionary.create_draft(MetricDraft(**{**DRAFT.__dict__, "output": "nonsense"}),
                                      by=OWNER, now=NOW)


async def test_an_alias_already_used_by_another_published_metric_is_refused(clean):
    other = MetricDraft(**{**DRAFT.__dict__, "key": KEY + "_twin", "output": "lines_in_full_rate"})
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await _published()
    with pytest.raises(DictionaryError, match="fill rate"):
        await dictionary.create_draft(other, by=OWNER, now=NOW)
    async with async_session() as db:
        twin = DictionaryMetric.metric_key == KEY + "_twin"
        await db.execute(delete(DictionaryMetric).where(twin))
        await db.commit()


def test_terms_are_matched_by_their_plain_words():
    assert dictionary.normalise("  Fill-Rate ") == dictionary.normalise("fill rate") == "fill rate"


def test_the_seeded_definitions_name_builders_and_outputs_the_code_has():
    from app.services.business_dictionary.metrics import _check_draft
    from app.services.business_dictionary.seed import SEED

    for draft in SEED:
        _check_draft(draft)
    assert {d.key for d in SEED} == {"fill_rate", "lines_in_full", "short_lines", "units_short",
                                     "deliveries_on_time", "deliveries_went",
                                     "handhelds_offline_minutes", "handhelds_site_wide_outages"}


async def test_seeding_writes_drafts_once_and_serves_nothing(monkeypatch):
    from scripts import business_dictionary as script
    from app.services.business_dictionary.seed import SEED

    seeded = MetricDraft(**{**SEED[0].__dict__, "key": KEY})
    monkeypatch.setattr(script, "SEED", (seeded,))
    await _wipe()
    assert await script.seed(OWNER) == [f"{KEY} v1"]
    assert await script.seed(OWNER) == []
    assert (await dictionary.version(KEY, 1)).status == "draft"
    assert await dictionary.published(KEY) is None
    await _wipe()


def test_the_script_reads_its_commands():
    from scripts.business_dictionary import parse

    args = parse(["publish", "fill_rate", "1", "--as", OWNER])
    assert (args.command, args.key, args.version, args.as_) == ("publish", "fill_rate", 1, OWNER)


# ---- review, 22 Dec 2026 ----

async def test_review_an_edit_in_progress_makes_the_approval_wait(clean, monkeypatch):
    """An edit checks it is a draft and pauses; meanwhile the version is approved and published.
    The edit must not land on the published version."""
    import asyncio

    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    paused, resume = asyncio.Event(), asyncio.Event()
    real = dictionary._check_aliases_free

    async def pause_then_check(db, draft):
        paused.set()
        await resume.wait()
        await real(db, draft)

    monkeypatch.setattr(dictionary, "_check_aliases_free", pause_then_check)
    edited = MetricDraft(**{**DRAFT.__dict__, "output": "lines_in_full_rate"})
    edit = asyncio.ensure_future(dictionary.update_draft(KEY, 1, edited, by=OWNER))
    await paused.wait()
    monkeypatch.setattr(dictionary, "_check_aliases_free", real)
    lifecycle = asyncio.ensure_future(_approve_and_publish())
    await asyncio.sleep(0.2)
    # the approval waits for the edit in progress, so the version it approves is the edited one
    assert not lifecycle.done()
    resume.set()
    await asyncio.gather(edit, lifecycle)
    served = await dictionary.published(KEY)
    assert (served.output, served.approved_by) == ("lines_in_full_rate", OWNER)


async def test_review_an_edit_after_approval_is_refused(clean):
    await dictionary.create_draft(DRAFT, by=OWNER, now=NOW)
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    edited = MetricDraft(**{**DRAFT.__dict__, "output": "lines_in_full_rate"})
    with pytest.raises(DictionaryError, match="approved"):
        await dictionary.update_draft(KEY, 1, edited, by=OWNER)
    assert (await dictionary.version(KEY, 1)).output == "fill_rate"


async def _approve_and_publish() -> None:
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)


async def test_review_two_metrics_can_never_both_be_published_under_one_word(clean):
    twin_key = KEY + "_twin"
    first = MetricDraft(**{**DRAFT.__dict__, "aliases": ("service-level",)})
    second = MetricDraft(**{**DRAFT.__dict__, "key": twin_key, "name": "Twin",
                            "output": "lines_in_full_rate", "aliases": ("SERVICE level",)})
    await dictionary.grant_publisher(OWNER, scope="*", granted_by="server operator", now=NOW)
    # both drafts are written while neither is published, so the draft check cannot catch it
    await dictionary.create_draft(first, by=OWNER, now=NOW)
    await dictionary.create_draft(second, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 1, by=OWNER, now=NOW)
    await dictionary.approve(twin_key, 1, by=OWNER, now=NOW)
    await dictionary.publish(KEY, 1, by=OWNER, now=NOW)
    with pytest.raises(DictionaryError, match="service level"):
        await dictionary.publish(twin_key, 1, by=OWNER, now=NOW)
    assert await dictionary.published(twin_key) is None
    assert (await dictionary.find_by_term("Service Level")).key == KEY
    async with async_session() as db:
        await db.execute(delete(DictionaryMetric).where(DictionaryMetric.metric_key == twin_key))
        await db.commit()


# ---- second review, 22 Dec 2026 ----

async def test_review2_a_word_never_resolves_to_a_version_that_dropped_it(clean, monkeypatch):
    """v1 answers to "service level"; v2 drops that word and is published while a lookup is
    between reading the word and reading the version. The lookup must return v1 or nothing,
    never v2; once v2 is served, the word finds nothing."""
    v1 = MetricDraft(**{**DRAFT.__dict__, "aliases": ("service level",)})
    v2 = MetricDraft(**{**DRAFT.__dict__, "aliases": ()})
    await dictionary.create_draft(v1, by=OWNER, now=NOW)
    await _published()
    await dictionary.create_draft(v2, by=OWNER, now=NOW)
    await dictionary.approve(KEY, 2, by=OWNER, now=NOW)

    real_published = dictionary.published

    async def publish_v2_first(key, **kwargs):
        await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
        return await real_published(key, **kwargs)

    monkeypatch.setattr(dictionary, "published", publish_v2_first)
    found = await dictionary.find_by_term("service level")
    monkeypatch.setattr(dictionary, "published", real_published)
    assert found is None or (found.version == 1 and "service level" in found.aliases)

    if (await dictionary.version(KEY, 2)).status != "published":
        await dictionary.publish(KEY, 2, by=OWNER, now=NOW)
    assert await dictionary.find_by_term("service level") is None
    assert (await dictionary.find_by_term("fill rate")).version == 2
