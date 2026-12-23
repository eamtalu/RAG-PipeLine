"""The weekly review's workers and Review (Gate 2 step J, part 2).

- Stock reads each saved metric id through a governed reader (`GovernedReader`: the executor's
  scope check, then the governed metrics tool) and keeps a fact only when it matches its
  evidence (`evidence.fact_problem`).
- Deliveries reads the two delivery performance metrics the same way (chunk 422, owner 23 Dec
  2026): on time and went, from the at-risk rules; until they are published it says "not
  defined yet", as Stock does for an unpublished metric.
- Handhelds reads the two handheld offline metrics the same way (chunk 423, owner 23 Dec 2026):
  the scanners' own cut-off minutes and the site-wide outages, with one observation per scanner
  whose check is due and a line per site-wide outage; a site with no telemetry says so.
- Review is handed the sections and the steps that are missing. A proposer may suggest
  relations between facts by their ids, never a figure; the C6 validator keeps only the ones
  the facts prove; the brief is written here, by code, from validated facts and relations.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

from app.agent.orchestration.handoff import Handoff
from app.agent.orchestration.orchestrator import RetryWithProgress
from app.agent.runtime.governed import format_value
from app.agent.workflows.weekly_review import evidence
from app.agent.workflows.weekly_review.contracts import (
    Brief,
    Fact,
    Relation,
    StepResult,
    Week,
)

#: a refusal that means the metric has no published definition or mapping for this site
NOT_DEFINED_REASONS = frozenset({"no_published_metric", "no_coverage"})
#: why each parked section has no definition (plan "Reports and KPIs: observations parked");
#: none is parked since chunk 423
PARKED: dict[str, str] = {}
#: the metrics the Deliveries section reads, every week (chunk 422)
DELIVERY_METRICS = ("deliveries_on_time", "deliveries_went")
#: the metrics the Handhelds section reads, every week (chunk 423)
HANDHELD_METRICS = ("handhelds_offline_minutes", "handhelds_site_wide_outages")
#: the sections of a brief, in the order a person reads them
SECTIONS = ("stock", "deliveries", "handhelds")


class GovernedReader(Protocol):
    """Reads one published metric for a week's site and days, through the executor."""

    async def read(self, week: Week, metric: str) -> Mapping[str, Any]:
        """The governed tool's result for this very week: a figure naming its definition, or a
        refusal; a reader whose scope is not the week's refuses before reading."""


class RelationProposer(Protocol):
    """Suggests relations between the sections' facts, by fact ids only."""

    async def propose(self, sections: Sequence[StepResult]) -> Sequence[Any]:
        """Relations or their records; anything else is dropped by the validator."""


class NoRelations:
    """Proposes nothing: the brief then states the sections' facts alone."""

    async def propose(self, sections: Sequence[StepResult]) -> Sequence[Any]:
        return ()


@dataclass(frozen=True)
class StockProgress:
    """What a Stock attempt checked before asking for its retry: the facts kept, the reads
    settled (their notes) and the reads still to try, stored by the orchestrator between
    attempts so the retry, after a restart too, re-reads only what failed."""

    facts: tuple[Fact, ...]
    notes: Mapping[str, tuple[str, ...]]
    pending: tuple[str, ...]
    #: the delivery counts each kept figure rests on, by metric (chunk 422), so a retry still
    #: compares a figure it reads again with one an earlier attempt kept
    counts: Mapping[str, tuple] = field(default_factory=dict)

    def to_record(self) -> dict:
        return {"facts": [fact.to_record() for fact in self.facts],
                "notes": {key: list(value) for key, value in self.notes.items()},
                "pending": list(self.pending),
                "counts": {metric: list(value) for metric, value in self.counts.items()}}

    @classmethod
    def from_record(cls, data: dict) -> "StockProgress":
        return cls(facts=tuple(Fact.from_record(f) for f in data.get("facts") or ()),
                   notes={k: tuple(v) for k, v in (data.get("notes") or {}).items()},
                   pending=tuple(data.get("pending") or ()),
                   counts={k: tuple(v) for k, v in (data.get("counts") or {}).items()})


async def stock_section(week: Week, reader: GovernedReader, *, is_last_attempt: bool = True,
                        progress: StockProgress | None = None) -> StepResult:
    """The Stock section: one checked fact per saved metric that could be read (see
    `metrics_section`)."""
    return await metrics_section("stock", week.stock_metrics, week, reader,
                                 is_last_attempt=is_last_attempt, progress=progress)


async def deliveries_section(week: Week, reader: GovernedReader, *, is_last_attempt: bool = True,
                             progress: StockProgress | None = None) -> StepResult:
    """The Deliveries section: on time and went for the week's site, through the governed path
    (chunk 422). Both figures must rest on the same deliveries: read at different moments (a
    delivery closed between them), neither is stated (review of chunk 422).

    (both published, Brighton 72.7% and 90.2%) -> ok with two facts ; (not published) ->
    not_defined ; (on time over 10 deliveries, went over 14) -> failed
    """
    return await _read_together("deliveries", DELIVERY_METRICS, _counts_of, week, reader,
                                is_last_attempt=is_last_attempt, progress=progress)


async def handhelds_section(week: Week, reader: GovernedReader, *, is_last_attempt: bool = True,
                            progress: StockProgress | None = None) -> StepResult:
    """The Handhelds section: the scanners' own cut-off minutes and the site-wide outages for
    the week's site, through the governed path (chunk 423), with one observation per scanner
    whose check is due and a line per site-wide outage. Both figures must rest on the same
    scanners' gaps, as the delivery figures must.

    (H07 95 min due, one outage Tue 14:05) -> ok, two figures and one observation ; (no
    telemetry) -> empty, "no handheld telemetry yet" ; (not published) -> not_defined
    """
    return await _read_together("handhelds", HANDHELD_METRICS, _gaps_of, week, reader,
                                is_last_attempt=is_last_attempt, progress=progress,
                                observe=evidence.check_due_facts)


async def _read_together(worker: str, metrics: Sequence[str], basis_of, week: Week,
                         reader: GovernedReader, *, is_last_attempt: bool,
                         progress: StockProgress | None, observe=None) -> StepResult:
    """A section of figures that must rest on one reading: each figure's basis (its counts or
    gaps) is kept, across a retry too, and figures read at different moments are not stated
    (review of chunk 422). (on time over 9 fine, went over 10) -> failed"""
    # the basis of the figures an earlier attempt kept, and of every figure read now
    counts: dict[str, tuple] = dict(progress.counts) if progress else {}

    class _Recording:
        async def read(self, read_week: Week, metric: str) -> Mapping[str, Any]:
            result = await reader.read(read_week, metric)
            if isinstance(result, Mapping) and "value" in result:
                counts[metric] = basis_of(result)
            return result

    try:
        section = await metrics_section(worker, metrics, week, _Recording(),
                                        is_last_attempt=is_last_attempt, progress=progress,
                                        observe=observe)
    except RetryWithProgress as retry:
        # keep the basis with the saved figures, so the retry compares against it
        retry.progress["counts"] = {metric: list(value) for metric, value in counts.items()}
        raise
    if len(set(counts.values())) > 1:
        return StepResult(worker=worker, status="failed",
                          reason=f"the {worker} figures were read at different moments")
    return section


def _gaps_of(result: Mapping[str, Any]) -> tuple:
    """What two handheld figures of one week must share: whether telemetry exists, the
    scanners' own gaps and the outages. ({devices [H07 95]}) -> (True, "[...]", "[...]")"""
    found = result.get("evidence") or {}
    return (found.get("has_data"),
            json.dumps(found.get("devices"), sort_keys=True, default=str),
            json.dumps(found.get("outages"), sort_keys=True, default=str),
            json.dumps(found.get("unplaced_outages"), sort_keys=True, default=str))


#: the counts two delivery figures of one week must share
DELIVERY_COUNTS = ("fine", "held", "missed", "unknown")


def _counts_of(result: Mapping[str, Any]) -> tuple:
    """The delivery counts a figure rests on. ({evidence fine 9, held 0, missed 1, unknown 0})
    -> (9, 0, 1, 0)"""
    evidence = result.get("evidence") or {}
    return tuple(evidence.get(key) for key in DELIVERY_COUNTS)


async def metrics_section(worker: str, metrics: Sequence[str], week: Week, reader: GovernedReader,
                          *, is_last_attempt: bool = True,
                          progress: StockProgress | None = None, observe=None) -> StepResult:
    """A section of governed figures: one checked fact per metric that could be read.

    (fill rate published, 0.9 at BRI) -> ok with one fact ; (not published) -> not_defined ;
    (no source for the period, or only lines with no expected quantity) -> failed ; (nothing
    to count) -> empty ; (a read timed out, a retry still to come) -> RetryWithProgress, so
    the orchestrator retries only that read from its stored attempt count ; (timed out on the
    last attempt beside a good figure) -> ok, the figure kept, the failure named, run partial
    """
    # Step 1: Start from what an earlier attempt checked, so a retry re-reads only the reads
    # that failed and never throws away a figure already read (sixth review of step J part 2).
    facts = list(progress.facts) if progress else []
    notes = {key: list((progress.notes if progress else {}).get(key, ()))
             for key in ("undefined", "uncovered", "unreadable", "incomplete", "unassessable",
                         "beside")}
    to_read = set(progress.pending) if progress else set(metrics)
    pending = []
    for number, metric in enumerate(metrics, start=1):
        if metric not in to_read:
            continue
        # Step 2: Read through the governed path only, so the executor's scope check and the
        # published definition apply to every figure of the brief.
        result = await reader.read(week, metric)
        # the step's one retry goes to its first failed read only (C5, C7); any other failed
        # read is named at once (seventh review of step J part 2)
        if _is_retryable(result) and not is_last_attempt and not pending:
            pending.append(metric)
            continue
        fact = _checked_fact(worker, week, number, metric, result, notes)
        if fact is not None:
            facts.append(fact)
            # what the result shows that is not its figure, such as a scanner due a check, is
            # made from the very result the figure was checked against (chunk 423)
            if observe is not None and number == 1:
                facts.extend(observe(worker, number, result))
    # Step 3: A source that timed out or could not be reached is the step's one retry (C5,
    # C7), counted and stored by the orchestrator, so a restart never gives a fresh budget;
    # on the last attempt the figures read stand and the failure is named.
    if pending:
        raise RetryWithProgress(StockProgress(
            facts=tuple(facts), notes={k: tuple(v) for k, v in notes.items()},
            pending=tuple(pending)).to_record())
    facts.sort(key=lambda fact: int(fact.id.rsplit("-", 1)[1]))
    return _section(worker, facts, notes)


#: why a step's last attempt ended, in safe fixed words, by its approved failure code
LAST_ATTEMPT_ENDED = {
    "interrupted": "the step was interrupted",
    "timeout": "the source did not respond in time",
}


def stock_from_progress(progress: StockProgress, *, failure: str,
                        worker: str = "stock") -> StepResult:
    """The section a step leaves when its attempts ran out after saving progress: the figures
    already checked kept, the unfinished reads named with the real reason, and no source read
    again (seventh and eighth reviews of step J part 2).

    (90% kept, short lines pending, "timeout") -> ok, has_failures, "short_lines could not be
    read: the source did not respond in time" ; ("interrupted") -> "... the step was
    interrupted"
    """
    notes = {key: list(progress.notes.get(key, ()))
             for key in ("undefined", "uncovered", "unreadable", "incomplete", "unassessable",
                         "beside")}
    words = LAST_ATTEMPT_ENDED.get(failure, "it could not be read")
    notes["unreadable"] += [f"{metric} could not be read: {words}"
                            for metric in progress.pending]
    facts = sorted(progress.facts, key=lambda fact: int(fact.id.rsplit("-", 1)[1]))
    return _section(worker, list(facts), notes)


def _checked_fact(worker: str, week: Week, number: int, metric: str,
                  result: Mapping[str, Any], notes: dict) -> Fact | None:
    """The fact a result states when it can be kept, else None with the reason filed."""
    if "error" in result:
        _sort_refusal(metric, result, notes)
        return None
    # a count over no line that could be assessed is not a zero (second review)
    if _is_unassessable(result):
        notes["unassessable"].append(metric)
        return None
    # keep the fact only when it is the saved metric, matches its evidence and is the week
    # asked for, otherwise the brief could state another metric, site or window
    fact = evidence.fact_of(worker, number, result)
    window = result.get("window") or {}
    if (fact.metric != metric or evidence.fact_problem(fact, result) or fact.site != week.site
            or (window.get("from"), window.get("to")) != (week.start, week.end)):
        notes["unreadable"].append(f"{metric} could not be read: the result did not match "
                                   "what was asked")
        return None
    if not fact.is_complete:
        notes["incomplete"].append(metric)
    # deliveries the board lost sight of are counted beside the figure, never in it (chunk 422)
    found = result.get("evidence") or {}
    unknown = found.get("unknown")
    if isinstance(unknown, int) and not isinstance(unknown, bool) and unknown > 0:
        notes["beside"].append(f"{metric}: {unknown} unknown, left out")
    # a site with no handheld telemetry has no figure, and each site-wide outage is a line of
    # its own, never a scanner's fault (chunk 423)
    if found.get("has_data") is False:
        notes["beside"].append("no handheld telemetry yet")
    if found.get("outages"):
        notes["beside"].append(_outages_line(found["outages"],
                                             (result.get("window") or {}).get("timezone")))
    # an outage at a warehouse code two sites both list is no site's: said apart (review of 423)
    for outage in found.get("unplaced_outages") or ():
        notes["beside"].append(f"warehouse {outage.get('place')}, listed by more than one site: "
                               + _outages_line([outage], (result.get("window") or {}).get(
                                   "timezone")).split(": ", 1)[1])
    return fact


def _outages_line(outages: Sequence[Mapping[str, Any]], timezone_name: str | None) -> str:
    """The week's site-wide outages in one line, in the window's own time zone.

    ([Tue 22 Dec 14:05Z for 10 min, 3 scanners]) -> "1 site-wide outage: Tue 22 Dec 14:05, 10
    min, 3 scanners"
    """
    zone = ZoneInfo(timezone_name or "UTC")
    words = [f"{datetime.fromisoformat(o['from']).astimezone(zone):%a %d %b %H:%M}, "
             f"{o['minutes']} min, {len(o['devices'])} scanners" for o in outages]
    noun = "site-wide outage" if len(outages) == 1 else "site-wide outages"
    return f"{len(outages)} {noun}: " + "; ".join(words)


#: why a source failed, in safe fixed words; a raw message could carry a host or a token
READ_FAILURES = {
    "timed_out": "the source did not respond in time",
    "upstream_failed": "the source could not be reached",
    "contract_broken": "the source sent data that failed its checks",
    "partial": "the source's answer was cut short",
    "stale": "the source's data is too old",
    "no_history": "the source has no history for this period",
}


def _is_unassessable(result: Mapping[str, Any]) -> bool:
    """Whether the figure rests on pick lines none of which could be judged.

    ({"evidence": {"pick_lines": 3, "lines_unknown": 3}}) -> True ; (2 of 3 known) -> False
    """
    counts = result.get("evidence") or {}
    lines, unknown = counts.get("pick_lines"), counts.get("lines_unknown")
    return isinstance(lines, int) and isinstance(unknown, int) and lines > 0 and unknown >= lines


#: the source failures worth the one retry (plan C5): the read may work a moment later
RETRYABLE = frozenset({"timed_out", "upstream_failed"})


def _is_retryable(result: Mapping[str, Any]) -> bool:
    """Whether a refusal is a source that timed out or could not be reached.

    ({"unsupported": "source_unavailable", "detail": "timed_out: slow"}) -> True ;
    (no_published_metric) -> False
    """
    detail = str(result.get("detail") or "").split(":", 1)[0]
    return result.get("unsupported") == "source_unavailable" and detail in RETRYABLE


def _sort_refusal(metric: str, result: Mapping[str, Any], notes: dict) -> None:
    """File a refusal under its meaning."""
    reason = result.get("unsupported")
    if reason == "no_published_metric":
        notes["undefined"].append(metric)
    elif reason == "no_coverage":
        notes["uncovered"].append(metric)
    else:
        # the stable reason in fixed words, never the refusal's own detail text
        kind = str(result.get("detail") or "").split(":", 1)[0]
        words = READ_FAILURES.get(kind, "it could not be read")
        notes["unreadable"].append(f"{metric} could not be read: {words}")


def _section(worker: str, facts: list, notes: dict) -> StepResult:
    """The section's status and reason: no figure, nothing to count and could not check are
    kept apart (review of step J part 2)."""
    reason = "; ".join([f"{m} is not defined yet" for m in notes["undefined"]]
                       + [f"{m} has no source for this period" for m in notes["uncovered"]]
                       + list(notes["unreadable"])
                       + [f"{m} is incomplete: " + (
                           "the telemetry read was cut at its limit" if m in HANDHELD_METRICS
                           else "some lines had no expected quantity")
                          for m in notes["incomplete"]]
                       + [f"{m}: no lines could be assessed (none had an expected quantity)"
                          for m in notes["unassessable"]]
                       + list(dict.fromkeys(notes.get("beside", ()))))
    valued = [fact for fact in facts if fact.value is not None]
    # a metric that could not be checked beside good figures: the figures stand, and the
    # section says it is not whole, so the run ends partial (third review of step J part 2)
    has_failures = bool(notes["uncovered"] or notes["unreadable"] or notes["unassessable"])
    if valued:
        return StepResult(worker=worker, status="ok", reason=reason, facts=tuple(facts),
                          has_failures=has_failures)
    if (notes["uncovered"] or notes["unreadable"] or notes["incomplete"]
            or notes["unassessable"]):
        return StepResult(worker=worker, status="failed", reason=reason, facts=tuple(facts))
    if notes["undefined"]:
        return StepResult(worker=worker, status="not_defined", reason=reason)
    if facts:
        return StepResult(worker=worker, status="empty", reason=reason, facts=tuple(facts))
    return StepResult(worker=worker, status="empty", reason=f"no metrics are saved for {worker}")


async def undefined_section(worker: str, week: Week, reader: GovernedReader) -> StepResult:
    """A parked section: not defined yet, and nothing is read for it."""
    return StepResult(worker=worker, status="not_defined",
                      reason=f"not defined yet: {PARKED[worker]}")


async def review(handoff: Handoff, proposer: RelationProposer) -> Brief:
    """The brief: the sections' validated facts, the relations they prove, and what is missing.

    (Stock ok with fill rate 0.9, Deliveries not defined, Handhelds timed out) -> "Stock: ...
    90% ..." / "Deliveries: not defined yet: ..." / "Handhelds: not available: the
    source did not answer in time" ; (a proposal stating "99%") -> never in the text
    """
    sections = tuple(s for s in handoff.outputs if isinstance(s, StepResult))
    facts = {fact.id: fact for section in sections for fact in section.facts}
    # Step 1: Keep only the relations the facts prove; the proposal's own words are dropped.
    proposed = [_relation(item) for item in await _proposals(proposer, sections)]
    relations, _notes = evidence.checked_relations([r for r in proposed if r], facts)
    # Step 2: Write every sentence from the facts and relations, so no figure appears that a
    # validated fact does not hold.
    by_worker = {section.worker: section for section in sections}
    missing = {item.step: item for item in handoff.missing}
    lines = [_section_lines(name, by_worker.get(name), missing.get(name)) for name in SECTIONS]
    lines += [_relation_line(relation) for relation in relations]
    return Brief(text="\n".join(lines), sections=sections, relations=relations)


async def _proposals(proposer: RelationProposer, sections) -> list:
    """The proposer's suggestions; none when it fails, because relations are optional and the
    checked sections stand on their own (review of step J part 2)."""
    try:
        proposed = await proposer.propose(sections)
        return list(proposed) if isinstance(proposed, (list, tuple)) else []
    except Exception:  # noqa: BLE001 - an optional step: the brief is kept without relations
        return []


def _section_lines(name: str, section: StepResult | None, missing) -> str:
    """One section of the brief in words."""
    title = name.capitalize()
    if missing is not None or section is None:
        message = missing.message if missing is not None else "the step gave no section"
        return f"{title}: not available: {message}"
    if section.status == "not_defined":
        return f"{title}: {section.reason}"
    if section.status == "failed":
        # C5: a section with no figure reads "not available", with its safe reason; the brief's
        # heading names the day or week it covers (chunk 423)
        return f"{title}: not available: {section.reason}"
    if section.status == "empty":
        # a week with only unknown deliveries has no figure, which is not an empty week
        if section.facts and section.reason:
            return f"{title}: no figure ({section.reason})"
        return f"{title}: nothing to count" + (
            f" ({section.reason})" if section.reason else "")
    facts = [f"- {_fact_line(fact)}" for fact in section.facts]
    note = [f"- {section.reason}"] if section.reason else []
    return "\n".join([f"{title}:", *facts, *note])


def _fact_line(fact) -> str:
    """A fact in words: the metric, site, period and value, with its definition and source."""
    return (f"{fact.metric} at {fact.site}, {_period(fact)}: "
            f"{format_value(fact.value, fact.unit)} (definition {fact.metric} "
            f"v{fact.metric_version}, source {fact.source}, mapping v{fact.mapping_version})")


def _period(fact) -> str:
    """A figure's whole days, or an observation's own times (review of step J part 2).

    (figure 18 Sep 00:00 to 19 Sep 00:00) -> "2026-09-18 to 2026-09-18" ; (observation 17 Dec
    14:00Z to 16:00Z) -> "2026-12-17 14:00 UTC to 2026-12-17 16:00 UTC"
    """
    if fact.kind == "observation":
        # both ends in UTC, so an event across a clock change never reads backwards
        start = datetime.fromisoformat(fact.start).astimezone(timezone.utc)
        end = datetime.fromisoformat(fact.end).astimezone(timezone.utc)
        return f"{start:%Y-%m-%d %H:%M} UTC to {end:%Y-%m-%d %H:%M} UTC"
    last = (date.fromisoformat(fact.end[:10]) - timedelta(days=1)).isoformat()
    return f"{fact.start[:10]} to {last}"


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
