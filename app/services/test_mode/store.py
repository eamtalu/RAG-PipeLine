"""Who is looking at test data, and the scope their questions read (step 90).

A person of a live data space is in Test while they have a `teams_test_modes` row; it names the
linked test space and the company. The scope of their questions is that space and company, every
enabled site of it (only Admins switch, and an Admin has every site). Used by commands.py, the
consumer (app/teams_consumer.py) and pages.py.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.customer import Customer, LogSpaceEnvironment
from app.persistence.models.teams_test_mode import TeamsTestMode
from app.services import access, scoped_data


#: The role that may look at test data, as the access service names it.
ADMIN_ROLE = "admin"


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
    """Whether a record may look at test data: an active Admin (owner, 5 Dec 2026)."""
    return record is not None and record.is_active and record.role_code == ADMIN_ROLE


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


async def scope_for(db: AsyncSession, record: access.AccessRecord | None,
                    customer_code: str) -> scoped_data.DataScope | None:
    """The scope a person in Test reads, or None when they are on live data.

    (Admin in Test on 940) -> DataScope("acme-test", all_sites, company "940") ;
    (940 disabled since) -> that scope closed ; (on live, or no record) -> None
    """
    if record is None:
        return None
    view = await view_for(db, customer_code, record.object_id)
    if view is None:
        return None
    # Step 1: The right to be here is checked on every read, so a role taken away ends Test too
    if not may_switch(record):
        return scoped_data.DataScope(customer_code=view.space, closed_reason="only an Admin may look at test data")
    # Step 2: The company is kept only while it is enabled in the test space
    return await scoped_data.sites_scope(db, view.space, all_sites=True, site_ids=(), company=view.company)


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
