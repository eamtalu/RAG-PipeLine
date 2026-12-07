"""Who is looking at test data, and the scope their questions read (step 90).

A person of a live data space is in Test while they have a `teams_test_modes` row; it names the
linked test space and the company. The scope of their questions is that space and company, limited
to the sites of their own live record: an Admin reads every site, a Supervisor of Brighton reads
Brighton only (chunk 314; test site ids equal live ones), and a Supervisor none of whose sites is in
the test company reads nothing, never every site instead (owner, 7 Dec 2026). Used by commands.py,
the consumer (app/teams_consumer.py) and pages.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.customer import Customer, LogSpaceEnvironment
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.persistence.repositories.site_repository import SiteRepository
from app.services import access, scoped_data


#: The roles that may look at test data, as the access service names them (owner, 7 Dec 2026:
#: Admins and Supervisors; an Ops manager or a Picker stays on live data).
TEST_ROLES = ("admin", "supervisor")

#: What a person whose role may not look at test data is told.
NOT_ALLOWED = "only an Admin or a Supervisor may look at test data"

#: What a person in Test is told when none of their own sites is a site of the test company.
NO_SITE_IN_COMPANY = "none of your sites is in this test company, so there is no test data to show"

#: What a person in Test is told when the site selected is not one of their sites in the test
#: company (chunk 317), such as a live site the test space has not.
SITE_NOT_IN_COMPANY = "this site is not one of your sites in this test company, so there is no test data to show"


@dataclass(frozen=True)
class TestView:
    """What one person in Test looks at: the space, the company and the words that say so."""

    space: str
    company: str

    @property
    def label(self) -> str:
        """The words on an answer and in the history.

        >>> TestView("acme-test", "940").label
        'Test · 940'
        """
        return f"Test · {self.company}"


def label_of(company: str) -> str:
    """The label for a test company.

    >>> label_of("920")
    'Test · 920'
    """
    return TestView("", company).label


def may_switch(record: access.AccessRecord | None) -> bool:
    """Whether a record may look at test data: an active Admin or Supervisor (chunk 314).

    (active admin) -> True ; (active supervisor) -> True ; (ops_manager, deactivated, or None) -> False
    """
    return record is not None and record.is_active and record.role_code in TEST_ROLES


async def current(db: AsyncSession, customer_code: str, user_object_id: str) -> TeamsTestMode | None:
    """The person's Test row, or None when they are on live data."""
    return (await db.execute(select(TeamsTestMode).where(
        TeamsTestMode.customer_code == customer_code,
        TeamsTestMode.user_object_id == user_object_id))).scalar_one_or_none()


async def linked_space(db: AsyncSession, customer_code: str) -> str | None:
    """The test space linked to a live space, or None; the first by code when there are several.

    ("acme" with "acme-test" linked) -> "acme-test" ; (no link) -> None
    """
    return await db.scalar(select(Customer.customer_code).where(
        Customer.test_of == customer_code, Customer.environment == LogSpaceEnvironment.test)
        .order_by(Customer.customer_code).limit(1))


async def view_for(db: AsyncSession, customer_code: str, user_object_id: str) -> TestView | None:
    """What the person looks at in Test, or None on live data."""
    row = await current(db, customer_code, user_object_id)
    return TestView(row.test_space, row.company) if row else None


async def readable_sites(db: AsyncSession, record: access.AccessRecord,
                         view: TestView) -> tuple[str, ...] | None:
    """The test company's sites a person may read, in switcher order; None for a person of every site.

    (Admin) -> None ; (Supervisor of BRI, BRI a site of 940) -> ("BRI",) ;
    (Supervisor of BRI, BRI not in acme-test or only of 920) -> ()
    """
    if record.all_sites:
        return None
    # Step 1: Only their own sites that the test space has, because test site ids equal live ones
    repo = SiteRepository(db)
    own = set(record.site_ids)
    mine = [row.site_id for row in await repo.list_active(view.space) if row.site_id in own]
    # Step 2: Keep a site that stands for the chosen company, or for no pair at all (its own
    # warehouse), because a site of another company alone would read none of this company's rows
    places = await repo.places_of(view.space, mine)
    return tuple(site for site in mine
                 if site not in places or any(company == view.company for company, _ in places[site]))


async def landing_sites(db: AsyncSession, record: access.AccessRecord,
                        view: TestView) -> tuple[str, ...] | None:
    """The sites a person may land on after a switch; None when they may land on All sites.

    (Admin) -> None ; (Supervisor of BRI) -> ("BRI",) ; (Supervisor of no test site) -> () ;
    (every site, but view_all_sites taken away) -> every active test site
    """
    sites = await readable_sites(db, record, view)
    if sites is None and record.state("view_all_sites") != "allowed":
        sites = tuple(row.site_id for row in await SiteRepository(db).list_active(view.space))
    return sites


async def scope_for(db: AsyncSession, record: access.AccessRecord | None,
                    customer_code: str) -> scoped_data.DataScope | None:
    """The scope a person in Test reads, or None when they are on live data.

    (Admin in Test on 940) -> DataScope("acme-test", all_sites, company "940") ;
    (Supervisor of BRI in Test on 940) -> DataScope("acme-test", sites ("BRI",), company "940") ;
    (Supervisor of a site 940 has not) -> closed, NO_SITE_IN_COMPANY ;
    (940 disabled since) -> that scope closed ; (on live, or no record) -> None
    """
    if record is None:
        return None
    view = await view_for(db, customer_code, record.object_id)
    if view is None:
        return None
    # Step 1: The right to be here is checked on every read, so a role taken away ends Test too
    if not may_switch(record):
        return scoped_data.DataScope(customer_code=view.space, closed_reason=NOT_ALLOWED)
    # Step 2: The person's own live sites carry over, because test site ids equal live ones, so a
    # Supervisor of Brighton never reads London in Test; none of them there reads nothing, never all
    sites = await readable_sites(db, record, view)
    if sites == ():
        return scoped_data.DataScope(customer_code=view.space, closed_reason=NO_SITE_IN_COMPANY)
    # Step 3: The company is kept only while it is enabled in the test space
    return await scoped_data.sites_scope(db, view.space, all_sites=sites is None, site_ids=sites or (),
                                         company=view.company)


async def active_views(db: AsyncSession) -> list[tuple[str, TestView]]:
    """Every (live space, what is looked at) someone is in Test on, once each, in a stable order.

    (two people on acme-test 940, one on 920) -> [("acme", 920), ("acme", 940)]
    """
    rows = (await db.execute(select(TeamsTestMode.customer_code, TeamsTestMode.test_space,
                                    TeamsTestMode.company).distinct())).all()
    return sorted((live, TestView(space, company)) for live, space, company in rows)


async def is_watched(db: AsyncSession, view: TestView) -> bool:
    """Whether anyone, in any live space, is in Test on this test space and company now.

    (u-adm2 still on acme-test 940) -> True ; (the last person left 940 for 920 or Live) -> False
    """
    return bool(await db.scalar(select(exists().where(TeamsTestMode.test_space == view.space,
                                                      TeamsTestMode.company == view.company))))
