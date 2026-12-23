"""The C6 validator: a fact must match its evidence, and a relation must be proven by its facts.

- A fact is made from a governed tool's result (`fact_of`) and checked against that very result
  (`fact_problem`): metric and version, site, window, value, unit, source, mapping version and
  evidence id. A fact that differs is rejected, never shown.
- A relation cites fact ids only (`checked_relations`), and only observed events can be related:
  totals over one reporting window are not events. "At the same time" (correlation) needs the
  events' windows to overlap, and the stated overlap to be exactly that intersection. "Caused"
  needs typed mechanism evidence linking the very device, route and events in order; none
  exists yet, so every cause is kept as a correlation only (review of step J part 2).

Example (plan C6): f1 "H-07 offline 14:00-16:00 Thu", f2 "route 14 planned 14:10, left 16:10
Thu" -> correlation with overlap 14:10-16:00 ; a cause later, once typed evidence such as f3
"route 14's load scans queued on H-07 from 14:02, sent 16:01" exists.
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from app.agent.workflows.weekly_review.contracts import HANDHELD_CHECK_DUE, Fact, Relation


def fact_of(worker: str, number: int, result: Mapping) -> Fact:
    """The fact a governed metric result states, with its evidence id.

    (stock, 1, fill_rate v1 at BRI 18 Sep = 0.9 from wms mapping v1) -> Fact(id "stock-1",
    evidence_id "fill_rate@v1:BRI:2026-09-18..2026-09-18:wms:m1")
    """
    definition, provenance = result["definition"], result["provenance"]
    start, end = _instants(result["window"])
    return Fact(id=f"{worker}-{number}", kind="figure", metric=definition["key"],
                metric_version=definition["version"], site=result["site"],
                start=start, end=end, value=result.get("value"),
                unit=(result.get("metric") or {}).get("unit", ""),
                evidence_id=evidence_id_of(result), source=provenance["source"],
                mapping_version=provenance["mapping_version"],
                adapter=provenance.get("adapter"),
                adapter_version=provenance.get("adapter_version"),
                fresh_at=provenance.get("fresh_at"), read_at=provenance.get("read_at"),
                is_complete=bool(result.get("is_complete", True)))


def check_due_facts(worker: str, number: int, result: Mapping) -> tuple[Fact, ...]:
    """One observation per scanner the handheld offline result says is due a check, made from
    that very result: its id is the figure's number times 100 plus the scanner's place.

    (handhelds, 1, H07 due with 95 min, H02 not) -> (Fact(id "handhelds-101", kind
    observation, metric handheld_check_due, entity "H07", value 95),)
    """
    # a read cut at its limit may have lost the gaps that made another scanner's gap site-wide,
    # so it proposes no check; its figures are still stated, marked incomplete (review of 423)
    if not result.get("is_complete", True) or (result.get("evidence") or {}).get(
            "is_complete") is False:
        return ()
    figure = fact_of(worker, number, result)
    due = [device for device in (result.get("evidence") or {}).get("devices") or ()
           if device.get("needs_check") is True and device.get("device")]
    return tuple(replace(figure, id=f"{worker}-{number * 100 + place}", kind="observation",
                         metric=HANDHELD_CHECK_DUE, value=device["local_minutes"],
                         unit="minutes", entity=str(device["device"]))
                 for place, device in enumerate(due, start=1))


def evidence_id_of(result: Mapping) -> str:
    """The id of one read: its definition, site, window, source, mapping and the time of its
    data, so two reads of the same period that differ never share an id (review of step J
    part 2)."""
    definition, provenance, window = result["definition"], result["provenance"], result["window"]
    # a fingerprint of the whole captured result: two reads that differ in anything, the value
    # included, never share an id (second review of step J part 2)
    captured = hashlib.sha256(json.dumps(result, sort_keys=True, default=str).encode())
    return (f"{definition['key']}@v{definition['version']}:{result['site']}:"
            f"{window['from']}..{window['to']}:{provenance['source']}:"
            f"m{provenance['mapping_version']}:{captured.hexdigest()[:16]}")


def fact_problem(fact: Fact, result: Mapping) -> str | None:
    """Why a fact does not match the result it claims to come from, or None."""
    try:
        own = fact_of(fact.id.rsplit("-", 1)[0], int(fact.id.rsplit("-", 1)[1]), result)
    except (KeyError, TypeError, ValueError, IndexError):
        return "the evidence is not a governed result"
    differ = [name for name in ("kind", "metric", "metric_version", "site", "start", "end",
                                "value", "unit", "evidence_id", "source", "mapping_version",
                                "adapter", "adapter_version", "fresh_at", "read_at",
                                "is_complete", "entity")
              if getattr(fact, name) != getattr(own, name)]
    return f"the fact's {', '.join(differ)} differ from its evidence" if differ else None


def checked_relations(proposed: Iterable[Relation],
                      facts: Mapping[str, Fact]) -> tuple[tuple[Relation, ...], list[str]]:
    """The relations the facts prove, and a note for every one dropped or downgraded."""
    kept: list[Relation] = []
    notes: list[str] = []
    for relation in proposed:
        checked, note = _checked(relation, facts)
        if note:
            notes.append(note)
        if checked is None:
            continue
        # a relation said twice (a downgraded cause can repeat a correlation) is kept once
        if checked in kept:
            notes.append(f"dropped a repeated relation of {list(checked.fact_ids)}")
            continue
        kept.append(checked)
    return tuple(kept), notes


def _checked(relation: Relation, facts: Mapping[str, Fact]) -> tuple[Relation | None, str]:
    """One relation as the facts allow it, with a note when it was dropped or changed."""
    # Step 1: Cite known facts only, at least two different ones, because a relation stands on
    # its facts and nothing else.
    # the facts in a fixed order, so one relation said in any order is one relation
    ids = tuple(sorted(dict.fromkeys(relation.fact_ids)))
    if len(ids) < 2 or any(fid not in facts for fid in ids):
        return None, f"dropped a relation citing unknown or too few facts {list(ids)}"
    # only events can happen at the same time: totals over one reporting window are not
    # events, so they are never related (review of step J part 2)
    if any(facts[fid].kind != "observation" for fid in ids):
        return None, f"dropped a relation of {list(ids)}: only observed events can be related"
    if relation.kind not in ("correlation", "cause"):
        return None, f"dropped a relation of unknown kind {relation.kind!r}"
    # Step 2: Prove "at the same time" from the windows themselves, and hold the stated overlap
    # to exactly that intersection, so it can never be widened or invented.
    start = max(_instant(facts[fid].start) for fid in ids)
    end = min(_instant(facts[fid].end) for fid in ids)
    if start >= end:
        return None, f"dropped a relation of {list(ids)}: their windows do not overlap"
    try:
        stated = (_instant(relation.overlap_start), _instant(relation.overlap_end))
    except ValueError:
        return None, f"dropped a relation of {list(ids)}: its overlap is not a time"
    if stated != (start, end):
        return None, f"dropped a relation of {list(ids)}: its overlap is not their windows'"
    # the overlap in one notation (UTC), so equal instants written differently are one relation
    relation = replace(relation, overlap_start=start.astimezone(timezone.utc).isoformat(),
                       overlap_end=end.astimezone(timezone.utc).isoformat())
    # Step 3: No cause stands yet: mechanism evidence must be typed to link the very device,
    # route and events in order, and no such evidence exists until the handheld definitions
    # are published; until then a cause is kept as a correlation only (review of step J).
    if relation.kind == "cause":
        return (replace(relation, kind="correlation", fact_ids=ids, mechanism_evidence_ids=()),
                f"downgraded a cause of {list(ids)} to a correlation: no typed mechanism "
                "evidence exists yet")
    return replace(relation, fact_ids=ids, mechanism_evidence_ids=()), ""


def _instants(window: Mapping) -> tuple[str, str]:
    """A window of whole days as instants in its zone: [first day 00:00, last day + 1).

    >>> _instants({"from": "2026-09-18", "to": "2026-09-18", "timezone": "Europe/London"})
    ('2026-09-18T00:00:00+01:00', '2026-09-19T00:00:00+01:00')
    """
    tz = ZoneInfo(window["timezone"])
    first, last = date.fromisoformat(window["from"]), date.fromisoformat(window["to"])
    return (datetime.combine(first, time.min, tzinfo=tz).isoformat(),
            datetime.combine(last + timedelta(days=1), time.min, tzinfo=tz).isoformat())


def _instant(value: str) -> datetime:
    """An instant with a zone; one without a zone is refused (ValueError)."""
    instant = datetime.fromisoformat(value)
    if instant.tzinfo is None:
        raise ValueError("no time zone")
    return instant
