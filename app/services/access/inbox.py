"""The in-app bell (chunk 273, slice 5 of the pin screen and access request plan): what needs one
person or concerns them, as one list the edge shows under the bell in the top bar.

Built from small sources, each a function of the customer's facts, the person and their access
record, so a new kind of item is one new source here and nothing new on screen (owner, 1 Dec
2026). The facts are read once per customer, so the mirror builds every person's list from one
read. Used by the access mirror (`edge_mirror.mirror_customer`), which writes each list as the
person's `user_inbox` row. It lives in the access package because its sources read the access
requests, which only this package may touch (chunk 219); a source from another feature would be
handed in by its caller rather than imported here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.access import AccessApproval
from app.persistence.models.tenant_site import TenantSite
from app.services.access.authorization import records, roles
from app.services.access.authorization.matrix import ALLOWED
from app.services.access.people import access_requests

#: The most items one person's list carries; older ones drop off.
MAX_ITEMS = 20
#: How long a person sees the outcome of their own request.
OUTCOME_DAYS = 14
#: Where an item about a waiting request opens: the Admin tab's Approvals section.
OPENS_APPROVALS = "approvals"


@dataclass(frozen=True)
class InboxItem:
    """One line under the bell: what it is, its words, when it happened and where it opens."""

    id: str
    kind: str
    title: str
    line: str | None
    at: datetime
    opens: str | None

    def as_payload(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title, "line": self.line,
                "at": self.at.isoformat(), "opens": self.opens}


@dataclass(frozen=True)
class CustomerFacts:
    """What every source reads, loaded once per customer."""

    role_names: dict[str, str]
    site_names: dict[str, str]
    waiting: list[AccessApproval]
    decided: list[AccessApproval]


async def load_facts(db: AsyncSession, customer_code: str, *, now: datetime,
                     pending: list[AccessApproval] | None = None) -> CustomerFacts:
    """The customer's names and its access and role requests waiting or decided lately.

    (acme, Jo's request pending, Sue's declined yesterday) -> waiting [Jo's], decided [Sue's] ;
    (pending given) -> waiting taken from exactly that list, as the approvals row was (chunk 275)
    """
    kinds = access_requests.DECIDED_BY_USER_MANAGERS
    # Step 1: The waiting requests from the list the approvals row was written from, when given,
    # so the bell never lists a request the Approvals page does not
    statuses = ("approved", "declined") if pending is not None else ("pending", "approved", "declined")
    rows = list((await db.execute(
        select(AccessApproval).where(
            AccessApproval.customer_code == customer_code, AccessApproval.kind.in_(kinds),
            AccessApproval.status.in_(statuses),
            (AccessApproval.status == "pending")
            | (AccessApproval.decided_at >= now - timedelta(days=OUTCOME_DAYS))))).scalars())
    if pending is not None:
        rows = [r for r in pending if r.kind in kinds] + rows
    sites = (await db.execute(select(TenantSite.site_id, TenantSite.name).where(
        TenantSite.customer_code == customer_code))).all()
    return CustomerFacts(
        role_names=await roles.role_names(db, customer_code),
        site_names={site_id: name for site_id, name in sites},
        waiting=[r for r in rows if r.status == "pending"],
        decided=[r for r in rows if r.status != "pending"])


def requests_waiting(facts: CustomerFacts, object_id: str,
                     record: records.AccessRecord | None) -> list[InboxItem]:
    """The access and role requests of other people waiting for someone who may create users.

    (Ada admin, Jo asked for access) -> ["Jo Bloggs asks for access"] ; (Sue supervisor) -> [] ;
    (Sue's own role request, seen by Sue) -> []
    """
    if record is None or not record.is_active:
        return []
    if record.state(access_requests.DECIDING_CAPABILITY) != ALLOWED:
        return []
    items = []
    for row in facts.waiting:
        if row.requested_by == object_id:
            continue
        name = row.requested_by_name or "Someone"
        if row.kind == access_requests.KIND:
            title, line = f"{name} asks for access", _granted_text(row.payload, facts)
        else:
            title, line = f"{name} asks to be {_role(row.payload, facts)}", row.detail or None
        items.append(InboxItem(id=f"waiting:{row.reference}", kind="request_waiting", title=title,
                               line=line, at=row.created_at, opens=OPENS_APPROVALS))
    return items


def own_outcomes(facts: CustomerFacts, object_id: str,
                 record: records.AccessRecord | None) -> list[InboxItem]:
    """How the person's own access or role requests were decided, for the last 14 days.

    (Sue, role request declined "two Ops managers") -> ["Your request to be Ops manager was
    declined", line the reason] ; (Jo, access approved) -> ["Your eSmart Eye access was approved"]
    """
    items = []
    for row in facts.decided:
        if row.requested_by != object_id or row.decided_at is None:
            continue
        granted = {**row.payload, **(row.changes or {})}
        is_approved = row.status == "approved"
        if row.kind == access_requests.KIND:
            title = ("Your eSmart Eye access was approved" if is_approved
                     else "Your eSmart Eye access request was declined")
            line = _granted_text(granted, facts) if is_approved else row.note
        else:
            asked, given = _role(row.payload, facts), _role(granted, facts)
            title = f"Your request to be {asked} was {row.status}"
            line = (f"Approved as {given}" if given != asked else None) if is_approved else row.note
        items.append(InboxItem(id=f"decided:{row.reference}", kind="request_decided", title=title,
                               line=line, at=row.decided_at, opens=None))
    return items


#: Every source of the bell, in no particular order: the list is sorted newest first.
Source = Callable[[CustomerFacts, str, "records.AccessRecord | None"], list[InboxItem]]
SOURCES: tuple[Source, ...] = (requests_waiting, own_outcomes)


def newest_first(items: Iterable[InboxItem]) -> list[InboxItem]:
    """The items newest first, at most MAX_ITEMS of them.

    (25 items) -> the 20 newest ; ([]) -> []
    """
    return sorted(items, key=lambda item: item.at, reverse=True)[:MAX_ITEMS]


def build(facts: CustomerFacts, object_id: str,
          record: records.AccessRecord | None) -> list[InboxItem]:
    """One person's list from every source, newest first."""
    return newest_first(item for source in SOURCES for item in source(facts, object_id, record))


async def items_for(db: AsyncSession, customer_code: str, object_id: str, *,
                    now: datetime) -> list[dict]:
    """One person's list as the edge row carries it.

    (Ada admin, Jo's request pending) -> [{"title": "Jo Bloggs asks for access", ...}]
    """
    facts = await load_facts(db, customer_code, now=now)
    record = await records.access_record_for(db, customer_code, object_id)
    return [item.as_payload() for item in build(facts, object_id, record)]


def _role(payload: dict, facts: CustomerFacts) -> str:
    code = payload.get("role") or ""
    return facts.role_names.get(code, code)


def _granted_text(payload: dict, facts: CustomerFacts) -> str:
    sites = ("All sites" if payload.get("all_sites")
             else ", ".join(facts.site_names.get(s, s) for s in payload.get("site_ids") or []))
    return f"{_role(payload, facts)} · {sites}"
