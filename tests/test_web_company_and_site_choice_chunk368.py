"""Chunk 368: the web app chooses a company and a site, and every read follows the choice.

The standalone web app has no sign-in. Until now it read the data space's one enabled company
and every site, and a data space with two enabled companies (a test space) read nothing at
all: "more than one company is enabled for this data and none has been chosen".

The web app now sends its choice with each request, `X-Data-Company` and `X-Data-Site`, and
the one dependency every operational web route uses (`get_company_session`) builds the scope
from it. Made-up company numbers on purpose.

Pinned here
-----------
    company    a chosen company is read only while it is enabled for the data space ; none
               chosen keeps yesterday's rule (one enabled -> that one, two -> nothing)
    site       a chosen site limits the read to the pairs that site stands for ; none chosen
               is every site ; a site the data space does not have reads nothing and says so
    options    a route lists what may be chosen: enabled companies, active sites
    as before  no header sent -> exactly the scope chunk 291 pinned
"""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.api import deps
from app.api.v1 import analytics_at_risk as at_risk_api
from app.api.v1 import data_scope as data_scope_api
from app.config.database import async_session
from app.persistence.models.tenant_company import DISABLED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository
from app.services import scoped_data
from app.services.analytics_at_risk import RULE_VERSION, delivery_store, model, state_store
from app.services.scoped_data.session import SCOPE
from tests import at_risk_fixtures as fx
from tests.company_fixtures import enabled_company

CC = "test_c368"
DEP = datetime(2026, 10, 2, 10, 30, tzinfo=timezone.utc)
NOW = DEP - timedelta(minutes=90)


@pytest.fixture(autouse=True)
async def clean(monkeypatch):
    await fx.wipe(CC)
    await fx.seed_tenant(CC)
    monkeypatch.setattr(at_risk_api, "_now", lambda: NOW)
    yield
    await fx.wipe(CC)


async def _companies(*enabled: str, disabled: tuple[str, ...] = (), names: dict | None = None):
    async with async_session() as db:
        rows = [enabled_company(CC, company) for company in enabled]
        rows += [TenantCompany(customer_code=CC, company=company, state=DISABLED,
                               first_seen_at=NOW, last_seen_at=NOW) for company in disabled]
        for row in rows:
            row.name = (names or {}).get(row.company)
        db.add_all(rows)
        await db.commit()


async def _sites(**pairs_of_site) -> None:
    """_sites(AAA=[("701", "AAA")], BBB=[("701", "BBB")]) - each site and the pairs it stands for."""
    async with async_session() as db:
        repo = SiteRepository(db)
        for order, (site_id, pairs) in enumerate(pairs_of_site.items(), start=1):
            await repo.upsert(CC, site_id, f"Site {site_id}", sort_order=order)
            await repo.set_places(CC, site_id, pairs)
        await db.commit()


@asynccontextmanager
async def _web_session(company: str | None = None, site: str | None = None):
    """The session a web route gets when the web app sends this choice."""
    choice = deps.DataChoice(company=company, site_id=site)
    async with async_session() as db:
        async for limited in deps.get_company_session(customer=CC, db=db, choice=choice):
            yield limited


def _scope(db):
    return db.info.get(SCOPE)


# ==================================================== 1. the company


async def test_with_two_enabled_companies_and_no_choice_nothing_is_read_as_before():
    await _companies("701", "702")
    async with _web_session() as db:
        assert scoped_data.company_of(db) is None
        assert "more than one company" in scoped_data.closed_note(db)


async def test_a_chosen_company_opens_a_space_with_two_enabled_companies():
    await _companies("701", "702")
    async with _web_session(company="702") as db:
        assert (scoped_data.company_of(db), scoped_data.closed_note(db)) == ("702", "")
        assert _scope(db).all_sites and _scope(db).is_unsigned


async def test_a_company_that_is_not_enabled_reads_nothing_and_says_why():
    await _companies("701", "702", disabled=("703",))
    for wrong in ("703", "999"):
        async with _web_session(company=wrong) as db:
            assert scoped_data.company_of(db) is None, wrong
            assert "not enabled" in scoped_data.closed_note(db), wrong


async def test_with_one_enabled_company_a_choice_changes_nothing_or_closes():
    await _companies("701", disabled=("702",))
    async with _web_session(company="701") as db:
        assert scoped_data.company_of(db) == "701"
    async with _web_session(company="702") as db:
        assert scoped_data.company_of(db) is None, "a choice never widens to a disabled company"


# ==================================================== 2. the site


async def test_no_site_chosen_is_every_site():
    await _companies("701")
    await _sites(AAA=[("701", "AAA")], BBB=[("701", "BBB")])
    async with _web_session() as db:
        assert _scope(db).all_sites and _scope(db).selected_site is None


async def test_a_chosen_site_limits_the_scope_to_the_pairs_it_stands_for():
    await _companies("701", "702")
    await _sites(AAA=[("701", "AAA"), ("702", "AAA")], BBB=[("701", "BBB"), ("702", "BBB")])
    async with _web_session(company="702", site="BBB") as db:
        scope = _scope(db)
        assert (scope.company, scope.site_ids, scope.selected_site) == ("702", ("BBB",), "BBB")
        assert not scope.all_sites
        assert {(p.company, p.warehouse) for p in scope.places} == {("701", "BBB"), ("702", "BBB")}


async def test_a_site_the_data_space_does_not_have_reads_nothing_and_says_why():
    await _companies("701")
    await _sites(AAA=[("701", "AAA")])
    async with _web_session(site="ZZZ") as db:
        assert scoped_data.company_of(db) is None
        assert "not a site" in scoped_data.closed_note(db)


async def test_a_space_with_no_company_recorded_can_still_be_cut_to_a_site():
    await _sites(AAA=[], BBB=[])
    async with _web_session() as db:
        assert not scoped_data.is_limited(db), "no choice, no company: reads as it always did"
    async with _web_session(site="BBB") as db:
        scope = _scope(db)
        assert (scope.site_ids, scope.company, scope.is_closed) == (("BBB",), None, False)


# ==================================================== 3. a real read follows the choice


def _state(number: str, company: str, warehouse: str) -> model.DeliveryState:
    return model.DeliveryState(
        delivery_number=number, route="R1", customer_name="Shop", customer_number="1",
        departure_at=DEP, lines_expected=5, lines_confirmed=1, lines_picked=1, lines_short=0,
        packages_created=2, packages_loaded=0, last_pick_at=DEP - timedelta(hours=4),
        last_load_at=None, warehouse=warehouse, company=company)


async def _plant() -> None:
    """One delivery in each of two companies and two warehouses."""
    async with async_session() as db:
        for company in ("701", "702"):
            states = [_state(f"{company}-{wh}", company, wh) for wh in ("AAA", "BBB")]
            await delivery_store.apply(db, CC, states, now=NOW, tz=fx.LONDON,
                                       clock_for=fx.clock_before_departure(60),
                                       rule_version=RULE_VERSION, company=company)
        await state_store.touch(db, CC, last_evaluated_at=NOW, open_rows=4)
        await db.commit()


async def _board(company=None, site=None) -> tuple[list[str], str]:
    async with _web_session(company=company, site=site) as db:
        board = await at_risk_api.read_board(window="today", tier=None, include_closed=False,
                                             limit=500, customer=CC, db=db)
    return sorted(d["delivery_number"] for d in board["deliveries"]), board["scope_note"]


async def test_the_board_shows_the_chosen_company_and_site_only():
    await _companies("701", "702")
    await _sites(AAA=[("701", "AAA"), ("702", "AAA")], BBB=[("701", "BBB"), ("702", "BBB")])
    await _plant()

    assert (await _board())[0] == [], "two companies, none chosen: nothing, as before"
    assert (await _board(company="702"))[0] == ["702-AAA", "702-BBB"]
    assert (await _board(company="702", site="BBB"))[0] == ["702-BBB"]
    assert (await _board(company="701", site="AAA"))[0] == ["701-AAA"]


# ==================================================== 4. what may be chosen


async def test_the_options_list_enabled_companies_and_active_sites():
    await _companies("701", "702", disabled=("703",), names={"702": "Training"})
    await _sites(BBB=[("701", "BBB")], AAA=[("701", "AAA")])
    async with async_session() as db:
        await SiteRepository(db).upsert(CC, "OLD", "Closed site", sort_order=9, active=False)
        await db.commit()

    async with async_session() as db:
        options = await data_scope_api.read_options(customer=CC, db=db)

    assert options["companies"] == [{"company": "701", "name": None},
                                    {"company": "702", "name": "Training"}]
    assert [s["site_id"] for s in options["sites"]] == ["BBB", "AAA"], "in the configured order"
    assert options["sites"][0] == {"site_id": "BBB", "name": "Site BBB"}
    assert options["needs_company"] is True


async def test_one_enabled_company_needs_no_choice():
    await _companies("701")
    async with async_session() as db:
        options = await data_scope_api.read_options(customer=CC, db=db)
    assert options["needs_company"] is False and len(options["companies"]) == 1


# ==================================================== 5. the headers


def test_the_choice_is_read_from_two_headers_and_blank_means_none():
    assert deps.get_data_choice(" 702 ", " BBB ") == deps.DataChoice(company="702", site_id="BBB")
    assert deps.get_data_choice("", "   ") == deps.DataChoice()
    assert deps.get_data_choice(None, None) == deps.DataChoice()


def test_a_header_that_cannot_be_a_company_or_a_site_is_refused():
    for company, site in (("7" * 17, None), (None, "B" * 17), ("70;1", None), (None, "BR I")):
        with pytest.raises(HTTPException) as refused:
            deps.get_data_choice(company, site)
        assert refused.value.status_code == 400


# ==================================================== 6. the assistant follows the choice


async def test_the_assistants_scope_is_built_from_the_same_choice():
    """Both Ask routes build their scope themselves; they must not fall back to "none chosen"."""
    await _companies("701", "702")
    await _sites(AAA=[("701", "AAA"), ("702", "AAA")])
    async with async_session() as db:
        chosen = deps.made_choice(deps.DataChoice(company="702", site_id="AAA"))
        scope = await scoped_data.space_scope(db, CC, company=chosen.company,
                                              site_id=chosen.site_id)
        nothing = deps.made_choice(object())
        closed = await scoped_data.space_scope(db, CC, company=nothing.company,
                                               site_id=nothing.site_id)

    assert (scope.company, scope.site_ids, scope.is_closed) == ("702", ("AAA",), False)
    assert closed.is_closed, "a route called with no choice reads nothing in a two-company space"
