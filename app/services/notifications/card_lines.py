"""The scope and attribution lines every channel card carries (chunk 306b, Phase 4 Triggers).

The owner, 6 Dec 2026: a scoped card shows the real scope of its result, never the dashboard or the
destination ("Company 915 · Brighton"; a warehouse with no site "Company 911 · Warehouse BRI"; a
system-wide alert none), and who is behind it ("Rule owner: Amin Talukder" for an automated result,
"Run by: Amin Talukder" for a manual run, "Source: eSmart Eye" for an ownerless system alert), with
display names only. A card's builder leaves two hints in its payload, `card_scope` and `card_by`; the
outbox turns them into the first facts when the card is queued (`dispatcher.enqueue`), the one door both
apps use, so Teams and web cards read alike and a card already queued never changes.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.log_transaction import LogTransaction
from app.persistence.models.notification_group import NotificationGroup
from app.persistence.models.tenant_site import TenantSite, TenantSitePlace
from app.services import access
from app.services.notifications.events import NotificationEvent
from app.services.teams import scope_label

SCOPE = "Scope"
SOURCE = ("Source", "eSmart Eye")
LABELS = ("Rule owner", "Run by")
#: The facts every card shows first, in this order.
LEAD = ("Scope", "Rule owner", "Run by", "Source")
#: Sites or warehouses a digest or rollup names before it counts the rest.
MAX_SCOPES = 5


def facts_of(payload: dict | None) -> list[tuple[str, object]]:
    """The facts a card shows: its ordered `facts`, or else its plain payload values; the one rule
    the Teams adapter and `finish` share, so adding lines never drops what a card showed before.

    >>> facts_of({"facts": {"A": 1, "B": ""}})
    [('A', 1)]
    >>> facts_of({"facts": {"Method": "M", "Source": "eSmart Eye", "Scope": "Company 915"}})
    [('Scope', 'Company 915'), ('Source', 'eSmart Eye'), ('Method', 'M')]
    >>> facts_of({"agent": "stock", "source": {"x": 1}, "url": "u", "site_id": "BRI"})
    [('agent', 'stock'), ('site_id', 'BRI')]
    """
    payload = payload or {}
    facts = payload.get("facts")
    if isinstance(facts, dict):
        shown = [(k, v) for k, v in facts.items() if v not in (None, "")]
        # Step 1: The scope and attribution lead, whatever order the stored JSON came back in
        # (Postgres JSONB does not keep key order)
        return sorted(shown, key=lambda kv: LEAD.index(kv[0]) if kv[0] in LEAD else len(LEAD))
    return [(k, v) for k, v in payload.items()
            if k not in ("facts", "url") and isinstance(v, (str, int, float, bool)) and v not in (None, "")]


def _is_display_name(name: str | None) -> bool:
    """Whether a name may be shown: present, and not an email or a login id.

    >>> _is_display_name("Amin Talukder"), _is_display_name("amin@example.test"), _is_display_name(None)
    (True, False, False)
    >>> _is_display_name("4dee4097-8b42-4fbf-888d-fd9c42170680")
    False
    """
    if not name or "@" in name:
        return False
    try:
        uuid.UUID(name)
        return False
    except ValueError:
        return True


async def _site_of(db: AsyncSession, customer_code: str, company: str | None, warehouse: str) -> str | None:
    """The site a company and warehouse belong to, or None when no site stands for them."""
    places = (await db.execute(select(TenantSitePlace.site_id, TenantSitePlace.company).where(
        TenantSitePlace.customer_code == customer_code, TenantSitePlace.warehouse == warehouse))).all()
    # Step 1: An exact pair wins over a pair for any company, so 911/BRI never borrows 915's Brighton
    for site_id, pair_company in places:
        if company is not None and pair_company == company:
            return site_id
    for site_id, pair_company in places:
        if pair_company is None:
            return site_id
    # Step 2: A site with no pairs stands for the warehouse of its own id, under any company
    site = await db.get(TenantSite, (customer_code, warehouse))
    if site is not None:
        has_pairs = await db.scalar(select(TenantSitePlace.id).where(
            TenantSitePlace.customer_code == customer_code, TenantSitePlace.site_id == warehouse).limit(1))
        if has_pairs is None:
            return site.site_id
    return None


async def scope_of_place(db: AsyncSession, customer_code: str, company: str | None,
                         warehouse: str | None) -> str | None:
    """The scope line of one company and warehouse; None when there is neither.

    (915, BRI) -> "Company 915 · Brighton" ; (911, BRI unmapped) -> "Company 911 · Warehouse BRI" ;
    (915, None) -> "Company 915" ; (None, None) -> None
    """
    if not warehouse:
        return f"Company {company}" if company else None
    site = await _site_of(db, customer_code, company, warehouse)
    if site is None:
        return f"Company {company} · Warehouse {warehouse}" if company else f"Warehouse {warehouse}"
    names = await scope_label.site_names(db, customer_code)
    return scope_label.text(company, [site], names=names) if company else names.get(site, site)


async def scope_of_places(db: AsyncSession, customer_code: str,
                          places: Iterable[Sequence[str | None]]) -> str | None:
    """One line for many results: each company with its sites, unmapped warehouses as they are.

    ([915/BRI, 915/LON, 911/BRI]) -> "Company 911 · Warehouse BRI; Company 915 · Brighton, London" ;
    (seven unmapped) -> "...; +2 more" ; (nothing scoped) -> None
    """
    names = await scope_label.site_names(db, customer_code)
    by_company: dict[str | None, list[str]] = {}
    # Step 1: Resolve each distinct pair once, keeping sites and unmapped warehouses apart per company
    for company, warehouse in sorted({(p[0], p[1]) for p in places}, key=lambda p: (p[0] or "", p[1] or "")):
        if not company and not warehouse:
            continue
        if not warehouse:
            by_company.setdefault(company, [])
            continue
        site = await _site_of(db, customer_code, company, warehouse)
        by_company.setdefault(company, []).append(site if site is not None else f"Warehouse {warehouse}")
    # Step 2: One phrase per company, five sites or warehouses at most in all, then a count, so a
    # flood still fits one line
    phrases: list[str] = []
    room, hidden = MAX_SCOPES, 0
    for company, where in sorted(by_company.items(), key=lambda item: item[0] or ""):
        items = [names[s] for s in names if s in where] + sorted(w for w in set(where) if w not in names)
        kept, hidden = items[:room], hidden + max(0, len(items) - room)
        room -= len(kept)
        head = f"Company {company}" if company else ""
        if kept or not items:
            phrases.append(" · ".join(p for p in (head, ", ".join(kept)) if p))
    if not phrases:
        return None
    return "; ".join(phrases) + (f" +{hidden} more" if hidden else "")


async def _scope_line(db: AsyncSession, customer_code: str, hint: dict) -> str | None:
    """The scope line a builder's hint asks for."""
    if hint.get("label"):
        return str(hint["label"])
    if "places" in hint:
        return await scope_of_places(db, customer_code, hint["places"] or [])
    if "transaction_id" in hint:
        try:
            txn = await db.scalar(select(LogTransaction).where(
                LogTransaction.customer_code == customer_code, LogTransaction.id == uuid.UUID(str(hint["transaction_id"]))))
        except ValueError:
            txn = None
        return await scope_of_place(db, customer_code, txn.company, txn.warehouse) if txn is not None else None
    if "site_ids" in hint:
        names = await scope_label.site_names(db, customer_code)
        return scope_label.text(hint.get("company"), hint["site_ids"], names=names)
    return await scope_of_place(db, customer_code, hint.get("company"), hint.get("warehouse"))


async def _name_of(db: AsyncSession, customer_code: str, object_id: str | None) -> str | None:
    if not object_id:
        return None
    record = await access.access_record_for(db, customer_code, object_id)
    return record.display_name if record is not None else None


async def _attribution(db: AsyncSession, customer_code: str, hint: dict) -> tuple[str, str]:
    """The attribution line a builder's hint asks for; "Source: eSmart Eye" when nobody can be named."""
    label = hint.get("label")
    if label not in LABELS:
        return SOURCE
    names: list[str] = []
    if hint.get("name"):
        names = [str(hint["name"])]
    elif hint.get("object_id"):
        names = [n for n in [await _name_of(db, customer_code, str(hint["object_id"]))] if n]
    elif hint.get("group_ids"):
        ids = []
        for raw in hint["group_ids"]:
            try:
                ids.append(uuid.UUID(str(raw)))
            except ValueError:
                continue
        makers = (await db.execute(select(NotificationGroup.created_by).where(
            NotificationGroup.id.in_(ids)))).scalars().all() if ids else []
        for maker in dict.fromkeys(m for m in makers if m):
            name = await _name_of(db, customer_code, maker)
            if name:
                names.append(name)
    shown = [n for n in names if _is_display_name(n)]
    return (label, ", ".join(shown)) if shown else SOURCE


async def finish(db: AsyncSession, event: NotificationEvent) -> NotificationEvent:
    """The event with its scope and attribution as the first facts, and the hints removed.

    (hints 915/BRI, owner Amin) -> facts {"Scope": "Company 915 · Brighton", "Rule owner": "Amin Talukder", ...} ;
    (no hints) -> {"Source": "eSmart Eye", ...}
    """
    payload = dict(event.payload or {})
    scope_hint, by_hint = payload.pop("card_scope", None), payload.pop("card_by", None)
    facts = dict(facts_of(payload))
    lines: dict = {}
    scope = await _scope_line(db, event.customer_code, scope_hint) if isinstance(scope_hint, dict) else None
    if scope:
        lines[SCOPE] = scope
    label, name = await _attribution(db, event.customer_code, by_hint if isinstance(by_hint, dict) else {})
    lines[label] = name
    payload["facts"] = {**lines, **{k: v for k, v in facts.items() if k not in lines}}
    return event.model_copy(update={"payload": payload})
