"""The weekly review's workers and Review (Gate 2 step J, part 2).

- Stock reads each saved metric id through a governed reader (`GovernedReader`: the executor's
  scope check, then the governed metrics tool) and keeps a fact only when it matches its
  evidence (`evidence.fact_problem`).
- Deliveries and Handhelds have no published definition yet (owner, parked 22 Dec 2026): they
  say "not defined yet" and read nothing; no rule or result is invented for them.
- Review is handed the sections and the steps that are missing. A proposer may suggest
  relations between facts by their ids, never a figure; the C6 validator keeps only the ones
  the facts prove; the brief is written here, by code, from validated facts and relations.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Mapping, Protocol, Sequence

from app.agent.orchestration.handoff import Handoff
from app.agent.runtime.governed import format_value
from app.agent.workflows.weekly_review import evidence
from app.agent.workflows.weekly_review.contracts import Brief, Relation, StepResult, Week

#: a refusal that means the metric has no published definition or mapping for this site
NOT_DEFINED_REASONS = frozenset({"no_published_metric", "no_coverage"})
#: why each parked section has no definition (plan "Reports and KPIs: observations parked")
PARKED = {
    "deliveries": "delivery performance is parked until its definition is decided",
    "handhelds": "handheld offline intervals are parked until their definition is decided",
}
#: the sections of a brief, in the order a person reads them
SECTIONS = ("stock", "deliveries", "handhelds")


class GovernedReader(Protocol):
    """Reads one published metric for the week's site and days, through the executor."""

    async def read(self, metric: str, start: str, end: str) -> Mapping[str, Any]:
        """The governed tool's result: a figure naming its definition, or a refusal."""


class RelationProposer(Protocol):
    """Suggests relations between the sections' facts, by fact ids only."""

    async def propose(self, sections: Sequence[StepResult]) -> Sequence[Any]:
        """Relations or their records; anything else is dropped by the validator."""


class NoRelations:
    """Proposes nothing: the brief then states the sections' facts alone."""

    async def propose(self, sections: Sequence[StepResult]) -> Sequence[Any]:
        return ()


async def stock_section(week: Week, reader: GovernedReader) -> StepResult:
    """The Stock section: one checked fact per saved metric that could be read.

    (fill rate published, 0.9 at BRI) -> ok with one fact ; (one metric not published, one
    source down) -> failed, the reason naming both ; (nothing to count) -> empty
    """
    facts, undefined, unreadable = [], [], []
    for number, metric in enumerate(week.stock_metrics, start=1):
        # Step 1: Read through the governed path only, so the executor's scope check and the
        # published definition apply to every figure of the brief.
        result = await reader.read(metric, week.start, week.end)
        if "error" in result:
            bucket = undefined if result.get("unsupported") in NOT_DEFINED_REASONS else unreadable
            bucket.append(metric)
            continue
        # Step 2: Keep the fact only when it matches its evidence and the week asked for,
        # otherwise the brief could state a figure for another site or window.
        fact = evidence.fact_of("stock", number, result)
        window = result.get("window") or {}
        if (evidence.fact_problem(fact, result) or fact.site != week.site
                or (window.get("from"), window.get("to")) != (week.start, week.end)):
            unreadable.append(metric)
            continue
        facts.append(fact)
    # Step 3: Say what happened, keeping "nothing to count" apart from "could not check".
    reason = "; ".join([f"{m} is not defined yet" for m in undefined]
                       + [f"{m} could not be read" for m in unreadable])
    if facts:
        has_value = any(fact.value is not None for fact in facts)
        return StepResult(worker="stock", status="ok" if has_value else "empty",
                          reason=reason, facts=tuple(facts))
    if unreadable:
        return StepResult(worker="stock", status="failed", reason=reason)
    if undefined:
        return StepResult(worker="stock", status="not_defined", reason=reason)
    return StepResult(worker="stock", status="empty", reason="no metrics are saved for Stock")


async def undefined_section(worker: str, week: Week, reader: GovernedReader) -> StepResult:
    """A parked section: not defined yet, and nothing is read for it."""
    return StepResult(worker=worker, status="not_defined",
                      reason=f"not defined yet: {PARKED[worker]}")


async def review(handoff: Handoff, proposer: RelationProposer) -> Brief:
    """The brief: the sections' validated facts, the relations they prove, and what is missing.

    (Stock ok with fill rate 0.9, Deliveries not defined, Handhelds timed out) -> "Stock: ...
    90% ..." / "Deliveries: not defined yet: ..." / "Handhelds: not available this week: the
    source did not answer in time" ; (a proposal stating "99%") -> never in the text
    """
    sections = tuple(s for s in handoff.outputs if isinstance(s, StepResult))
    facts = {fact.id: fact for section in sections for fact in section.facts}
    # Step 1: Keep only the relations the facts prove; the proposal's own words are dropped.
    proposed = [_relation(item) for item in await proposer.propose(sections)]
    relations, _notes = evidence.checked_relations([r for r in proposed if r], facts)
    # Step 2: Write every sentence from the facts and relations, so no figure appears that a
    # validated fact does not hold.
    by_worker = {section.worker: section for section in sections}
    missing = {item.step: item for item in handoff.missing}
    lines = [_section_lines(name, by_worker.get(name), missing.get(name)) for name in SECTIONS]
    lines += [_relation_line(relation) for relation in relations]
    return Brief(text="\n".join(lines), sections=sections, relations=relations)


def _section_lines(name: str, section: StepResult | None, missing) -> str:
    """One section of the brief in words."""
    title = name.capitalize()
    if missing is not None or section is None:
        message = missing.message if missing is not None else "the step gave no section"
        return f"{title}: not available this week: {message}"
    if section.status == "not_defined":
        return f"{title}: {section.reason}"
    if section.status == "failed":
        return f"{title}: could not be checked: {section.reason}"
    if section.status == "empty":
        return f"{title}: nothing to count this week" + (
            f" ({section.reason})" if section.reason else "")
    facts = [f"- {_fact_line(fact)}" for fact in section.facts]
    note = [f"- {section.reason}"] if section.reason else []
    return "\n".join([f"{title}:", *facts, *note])


def _fact_line(fact) -> str:
    """A fact in words: the metric, site, days and value, with its definition and source."""
    first = fact.start[:10]
    last = (date.fromisoformat(fact.end[:10]) - timedelta(days=1)).isoformat()
    return (f"{fact.metric} at {fact.site}, {first} to {last}: "
            f"{format_value(fact.value, fact.unit)} (definition {fact.metric} "
            f"v{fact.metric_version}, source {fact.source}, mapping v{fact.mapping_version})")


def _relation_line(relation: Relation) -> str:
    """A validated relation in words, citing its facts by id."""
    facts = " and ".join(relation.fact_ids)
    span = f"from {relation.overlap_start} to {relation.overlap_end}"
    if relation.kind == "cause":
        return (f"- {facts}: one caused the other {span}, shown by "
                f"{', '.join(relation.mechanism_evidence_ids)}")
    return f"- {facts} happened at the same time, {span} (a correlation, not a cause)"


def _relation(item) -> Relation | None:
    """A proposed relation, or None when it is not one; extra fields are ignored."""
    if isinstance(item, Relation):
        return item
    try:
        return Relation(kind=str(item["kind"]), fact_ids=tuple(str(i) for i in item["fact_ids"]),
                        overlap_start=str(item["overlap_start"]),
                        overlap_end=str(item["overlap_end"]),
                        mechanism_evidence_ids=tuple(
                            str(i) for i in item.get("mechanism_evidence_ids") or ()))
    except (KeyError, TypeError, AttributeError):
        return None
