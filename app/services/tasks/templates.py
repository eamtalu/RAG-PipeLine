"""Routine templates: what an Admin publishes for people to adopt (chunk 299).

A template is the shape of a routine (what it asks, a suggested time, how it is shown), published
for one company, for every site or for the sites named. It is not a routine: no row of
`teams_task_templates` is ever claimed by the routine clock, and it names no owner, destination or
site of its publisher. Adopting one is the ordinary `task_create` naming the template, which makes
the adopter's own routine in their own scope. Used by commands.py, which checks who is asking,
and by the mirror sweep for the company's ROUTINE_TEMPLATES row.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.task import SHOW_AS, TASK_KINDS, TeamsTask, TeamsTaskTemplate
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services import access, scoped_data
from app.services.tasks import reviews, specs
from app.services.teams import scope_label
from app.services.teams.mirror import ChangeTracker, MirrorWriter, write_company_row

#: What a template carries of a routine. Never its owner, its sites or where it is sent.
FIELDS = ("kind", "title", "when", "query_text", "note", "show_as")
#: The most live templates one company's row lists.
MAX_LISTED = 100


def clean_fields(payload: Mapping[str, Any]) -> dict[str, Any]:
    """The routine a template carries, checked as a routine is; ValueError naming what is wrong.

    >>> clean_fields({"kind": "schedule", "title": " Short ", "query_text": "what is short?",
    ...               "when": {"kind": "recurring", "weekdays": [0], "time": "07:00"},
    ...               "target": "channel", "site_id": "BRI"})
    {'kind': 'schedule', 'title': 'Short', 'query_text': 'what is short?', \
'when': {'kind': 'recurring', 'weekdays': [0], 'time': '07:00'}, 'note': None, 'show_as': 'table'}
    >>> clean_fields({"kind": "reminder", "title": "Lock up", "when": {"kind": "once", "at": "x"}})["when"] is None
    True
    """
    kind = str(payload.get("kind") or "schedule")
    if kind not in TASK_KINDS:
        raise ValueError("kind must be reminder or schedule")
    title = str(payload.get("title") or "").strip()[:200]
    if not title:
        raise ValueError("a template needs a title")
    show_as = str(payload.get("show_as") or "table")
    if show_as not in SHOW_AS:
        raise ValueError("show_as must be table, chart or summary")
    query = str(payload.get("query_text") or "").strip()
    if kind == "schedule" and not query:
        raise ValueError("a schedule needs the question it runs")
    # Step 1: Only a repeating time is worth suggesting; a one-off date means nothing to the
    # next person, so it is left out and they set their own
    when = dict(payload.get("when") or {})
    spec = specs.validate(when) if when.get("kind") == "recurring" else None
    return {"kind": kind, "title": title, "query_text": query or None, "when": spec,
            "note": payload.get("note") or None, "show_as": show_as}


def fields_from_task(task: TeamsTask) -> dict[str, Any]:
    """What a routine gives a template made from it: what it asks, when and how it is shown.

    (Ada's "Short products", weekdays 07:00, posted to a group, saved for Brighton) -> its
    kind, title, question, time, note and display ; nothing of Ada, the group or Brighton
    """
    return {"kind": task.kind, "title": task.title, "query_text": task.query_text, "when": dict(task.when or {}),
            "note": task.note, "show_as": task.show_as}


async def clean_sites(db: AsyncSession, customer_code: str, site_ids: Sequence[str] | None) -> list[str] | None:
    """The sites a template is for, sorted, or None for every site; ValueError for an unknown one.

    (None) -> None ; (["LON", "BRI"]) -> ["BRI", "LON"] ; (["ZZZ"]) -> ValueError naming ZZZ
    """
    if site_ids is None:
        return None
    wanted = sorted({str(s).strip() for s in site_ids if str(s).strip()})
    if not wanted:
        raise ValueError("name at least one site, or leave the sites out for every site")
    known = await scope_label.site_names(db, customer_code)
    unknown = [s for s in wanted if s not in known]
    if unknown:
        raise ValueError(f"there is no site {', '.join(unknown)} in this data space")
    return wanted


async def publish(db: AsyncSession, customer_code: str, *, actor: access.Actor, company: str,
                  site_ids: list[str] | None, fields: dict[str, Any], now: datetime) -> TeamsTaskTemplate:
    """Write one template. It makes no routine, so nothing runs because of it.

    (Ada, "701", None, Short products) -> a row for every site of 701, published by Ada
    """
    made = TeamsTaskTemplate(
        id=uuid.uuid4(), customer_code=customer_code, company=company, site_ids=site_ids,
        fields={name: fields.get(name) for name in FIELDS}, published_by=actor.object_id,
        published_by_name=actor.name, created_at=now)
    db.add(made)
    await db.flush()
    return made


async def get(db: AsyncSession, customer_code: str, template_id: str) -> TeamsTaskTemplate | None:
    try:
        key = uuid.UUID(str(template_id))
    except (ValueError, AttributeError):
        return None
    row = await db.get(TeamsTaskTemplate, key)
    return row if row is not None and row.customer_code == customer_code else None


def is_visible_to(template: TeamsTaskTemplate, record: access.AccessRecord | None, *, company: str | None) -> bool:
    """Whether a person may be offered a template: it is live, of the company in use, and about
    every site or about a site the person has.

    (every site's, Sam of Alpha, "701") -> True ; (Beta's, Sam of Alpha) -> False ;
    (Alpha's, Sam, company in use "702") -> False ; (a retired one) -> False
    """
    if record is None or not record.is_active or template.retired_at is not None:
        return False
    if not company or template.company != company:
        return False
    return template.site_ids is None or record.all_sites or any(s in record.site_ids for s in template.site_ids)


def adopted_sites(template: TeamsTaskTemplate, saved_sites: Sequence[str]) -> list[str]:
    """The sites a routine made from a template is saved with: the adopter's own, kept inside
    the template's when it is for chosen sites.

    (every site's, ["AAA"]) -> ["AAA"] ; (Alpha's, ["AAA", "BBB"]) -> ["AAA"] ; (Alpha's, ["BBB"]) -> []
    """
    if template.site_ids is None:
        return list(saved_sites)
    return [s for s in saved_sites if s in set(template.site_ids)]


def refusal_for(template: TeamsTaskTemplate | None, record: access.AccessRecord, *, company: str | None,
                view_site_id: str | None, names: Mapping[str, str]) -> str | None:
    """Why this person may not adopt this template in this view, or None when they may.

    (Alpha's template, Lee on Beta) -> "this template is not for Beta" ;
    (a retired one) -> "this template was retired" ; (701's while 702 is in use) -> names 701
    """
    if template is None:
        return "that template no longer exists"
    if template.retired_at is not None:
        return "this template was retired"
    if template.company != company:
        return f"this template belongs to company {template.company}, which is not the company in use now"
    # Step 1: On one site the template must be about that site, whoever asks: an Admin who has
    # every site still makes Beta's routine from a template that is for Beta
    if view_site_id and template.site_ids is not None and view_site_id not in template.site_ids:
        return f"this template is not for {names.get(view_site_id, view_site_id)}"
    if not is_visible_to(template, record, company=company):
        return "this template is not for any of your sites"
    return None


async def live(db: AsyncSession, customer_code: str, company: str) -> list[TeamsTaskTemplate]:
    """The company's templates that were not retired, by title, at most MAX_LISTED."""
    rows = (await db.execute(select(TeamsTaskTemplate).where(
        TeamsTaskTemplate.customer_code == customer_code, TeamsTaskTemplate.company == company,
        TeamsTaskTemplate.retired_at.is_(None)).order_by(TeamsTaskTemplate.created_at).limit(MAX_LISTED))).scalars()
    return sorted(rows, key=lambda t: str(t.fields.get("title") or "").lower())


def payload(template: TeamsTaskTemplate, tz: ZoneInfo, *, names: Mapping[str, str]) -> dict:
    """One template as the Library draws it, with the label of its scope.

    (Alpha's "Short products", weekdays 07:00) -> {..., "site_ids": ["AAA"],
    "scope_label": "Company 701 · Alpha", "when_text": "Every weekday at 07:00"}
    """
    fields = template.fields or {}
    when = fields.get("when")
    return {
        "id": str(template.id), "title": fields.get("title"), "kind": fields.get("kind"),
        "query_text": fields.get("query_text"), "note": fields.get("note"), "show_as": fields.get("show_as"),
        "when": when, "when_text": specs.when_text(when, tz) if when else None,
        "company": template.company,
        "site_ids": list(template.site_ids) if template.site_ids is not None else None,
        "scope_label": scope_label.text(template.company, template.site_ids, names=names),
        "published_by_name": template.published_by_name,
        "published_at": template.created_at.isoformat() if template.created_at else None,
    }


async def company_payload(db: AsyncSession, customer_code: str, *, now: datetime) -> dict:
    """The ROUTINE_TEMPLATES row: the live templates of the company in use, and the published
    reviews a person schedules for themselves (chunk 424); neither when no company is in use, so
    nothing of another company is ever offered.

    ("acme" with 701 in use and 2 live templates) -> {"company": "701", "templates": [2],
    "reviews": [Daily review, Weekly review]}
    """
    company = await scoped_data.company_for(db, customer_code)
    rows = await live(db, customer_code, company) if company else []
    tz = ZoneInfo(await get_customer_timezone(db, customer_code))
    names = await scope_label.site_names(db, customer_code)
    return {"company": company, "as_of": now.isoformat(),
            "templates": [payload(t, tz, names=names) for t in rows],
            "reviews": reviews.catalog() if company else []}


async def mirror_company(db: AsyncSession, mirror: MirrorWriter, customer_code: str, *,
                         tracker: ChangeTracker | None = None, now: datetime | None = None) -> bool:
    """Rewrite the company's ROUTINE_TEMPLATES row; whether it was written (unchanged is skipped)."""
    now = now or datetime.now(timezone.utc)
    row = await company_payload(db, customer_code, now=now)
    return await write_company_row(mirror, tracker, "routine_templates", customer_code, company=row["company"],
                                   payload=row, as_of=row["as_of"], now=now.timestamp())

