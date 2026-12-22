"""The C6 validator: a fact must match its evidence, and a relation must be proven by its facts.

- A fact is made from a governed tool's result (`fact_of`) and checked against that very result
  (`fact_problem`): metric and version, site, window, value, unit, source, mapping version and
  evidence id. A fact that differs is rejected, never shown.
- A relation cites fact ids only (`checked_relations`). "At the same time" (correlation) needs
  the facts' windows to overlap, and the stated overlap to be exactly that intersection; "caused"
  (cause) also needs mechanism evidence: observation facts showing how. A cause without it is
  downgraded to a correlation; a relation whose windows do not overlap is dropped.

Example (plan C6): f1 "H-07 offline 14:00-16:00 Thu", f2 "route 14 planned 14:10, left 16:10
Thu" -> correlation with overlap 14:10-16:00 ; a cause only with f3 "route 14's load scans queued
on H-07 from 14:02, sent 16:01".
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from app.agent.workflows.weekly_review.contracts import Fact, Relation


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
                freshness=provenance.get("fresh_at") or provenance.get("read_at"))


def evidence_id_of(result: Mapping) -> str:
    """The id that names a governed result: definition, site, window, source and mapping."""
    definition, provenance, window = result["definition"], result["provenance"], result["window"]
    return (f"{definition['key']}@v{definition['version']}:{result['site']}:"
            f"{window['from']}..{window['to']}:{provenance['source']}:"
            f"m{provenance['mapping_version']}")


def fact_problem(fact: Fact, result: Mapping) -> str | None:
    """Why a fact does not match the result it claims to come from, or None."""
    try:
        own = fact_of(fact.id.rsplit("-", 1)[0], int(fact.id.rsplit("-", 1)[1]), result)
    except (KeyError, TypeError, ValueError, IndexError):
        return "the evidence is not a governed result"
    differ = [name for name in ("metric", "metric_version", "site", "start", "end", "value",
                                "unit", "evidence_id", "source", "mapping_version")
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
    ids = tuple(dict.fromkeys(relation.fact_ids))
    if len(ids) < 2 or any(fid not in facts for fid in ids):
        return None, f"dropped a relation citing unknown or too few facts {list(ids)}"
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
    # Step 3: A cause needs mechanism evidence, observations other than the related facts;
    # without it the relation stays a correlation.
    if relation.kind == "cause":
        mechanism = [fid for fid in relation.mechanism_evidence_ids
                     if fid in facts and fid not in ids and facts[fid].kind == "observation"]
        if not mechanism:
            return (replace(relation, kind="correlation", fact_ids=ids,
                            mechanism_evidence_ids=()),
                    f"downgraded a cause of {list(ids)} to a correlation: no mechanism evidence")
        return replace(relation, fact_ids=ids, mechanism_evidence_ids=tuple(mechanism)), ""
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
