"""The weekly review's typed values (plan C6): the week, facts, relations, sections and brief.

Each can be stored and given back after a crash (`to_record` / `from_record`), so the
orchestrator can resume a run from its stored sections.

```
Fact(id, kind: figure|observation, metric, site, window(start, end), value, unit, evidence_id)
Relation(kind: correlation|cause, fact_ids, overlap(start, end), mechanism_evidence_ids)
StepResult(worker, status: ok|empty|failed|not_defined, reason, facts: Fact[])
```
"""

from __future__ import annotations

from dataclasses import asdict, dataclass

#: what a section's status means: ok (facts found), empty (nothing to count), failed (could
#: not check), not_defined (no published definition yet; nothing was read)
STATUSES = ("ok", "empty", "failed", "not_defined")


@dataclass(frozen=True)
class Week:
    """One site's week to review: the tenant, the site, the days and the saved metric ids."""

    customer_code: str
    site: str
    #: first and last day, YYYY-MM-DD, inclusive
    start: str
    end: str
    #: the published metric ids the Stock section reads (plan C10: a saved metric id, never a
    #: question to classify again)
    stock_metrics: tuple[str, ...] = ()
    #: the WMS company the firing was frozen with (chunk 418), stored with the run, so a resume
    #: under another company never reuses this one's figures
    company: str | None = None

    def __post_init__(self) -> None:
        # a metric named twice would be read, retried and stated twice (eighth review of J)
        if len(set(self.stock_metrics)) != len(self.stock_metrics):
            raise ValueError("a week names a saved metric twice")

    def to_record(self) -> dict:
        return {**asdict(self), "stock_metrics": list(self.stock_metrics)}

    @classmethod
    def from_record(cls, data: dict) -> "Week":
        return cls(**{**data, "stock_metrics": tuple(data.get("stock_metrics") or ())})


#: the metric of an observation that the device-health rule found a scanner's check due
#: (chunk 423, owner Q1 c): its own cut-off time reached 60 minutes, or it had 3 local gaps
HANDHELD_CHECK_DUE = "handheld_check_due"


@dataclass(frozen=True)
class Fact:
    """One checked fact with everything it rests on (C6, C10)."""

    id: str
    #: figure (a governed metric's value) or observation (something seen at a time)
    kind: str
    metric: str
    metric_version: int
    site: str
    #: the window as instants with a zone, [start, end)
    start: str
    end: str
    value: float | int | None
    unit: str
    evidence_id: str
    source: str
    mapping_version: int
    #: the connector that read the source and its version (Gate 2 step N, plan 9b)
    adapter: str | None
    adapter_version: str | None
    #: the source's own watermark, when it keeps one
    fresh_at: str | None
    #: when the read ran; never shown as the data's age
    read_at: str | None
    #: whether the source counted every line (none without an expected quantity)
    is_complete: bool = True
    #: the one thing an observation is about, such as handheld "H-07" or route "14"; None for
    #: a figure of a whole site (chunk 418: an action names it, so it must be a checked field)
    entity: str | None = None

    def to_record(self) -> dict:
        return asdict(self)

    @classmethod
    def from_record(cls, data: dict) -> "Fact":
        return cls(**data)


@dataclass(frozen=True)
class Relation:
    """Two or more facts related by their ids: at the same time, or one causing another."""

    kind: str
    fact_ids: tuple[str, ...]
    overlap_start: str
    overlap_end: str
    #: the facts showing how one caused the other; a cause needs at least one
    mechanism_evidence_ids: tuple[str, ...] = ()

    def to_record(self) -> dict:
        return {**asdict(self), "fact_ids": list(self.fact_ids),
                "mechanism_evidence_ids": list(self.mechanism_evidence_ids)}

    @classmethod
    def from_record(cls, data: dict) -> "Relation":
        return cls(**{**data, "fact_ids": tuple(data["fact_ids"]),
                      "mechanism_evidence_ids": tuple(data.get("mechanism_evidence_ids") or ())})


@dataclass(frozen=True)
class StepResult:
    """One worker's section: its status, the reason in words, and its checked facts."""

    worker: str
    status: str
    reason: str
    facts: tuple[Fact, ...] = ()
    #: a section that kept some figures while another of its reads could not be checked
    has_failures: bool = False

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"unknown section status {self.status!r}")

    @property
    def is_failed(self) -> bool:
        """A section, or one of its reads, that could not be checked; it makes the run partial
        (orchestrator), so a report never reads as complete while something was not checked."""
        return self.status == "failed" or self.has_failures

    def to_record(self) -> dict:
        return {"worker": self.worker, "status": self.status, "reason": self.reason,
                "facts": [fact.to_record() for fact in self.facts],
                "has_failures": self.has_failures}

    @classmethod
    def from_record(cls, data: dict) -> "StepResult":
        return cls(worker=data["worker"], status=data["status"], reason=data["reason"],
                   facts=tuple(Fact.from_record(f) for f in data.get("facts") or ()),
                   has_failures=bool(data.get("has_failures")))


@dataclass(frozen=True)
class Brief:
    """The review: the sections and relations it rests on, and its text written by code."""

    text: str
    sections: tuple[StepResult, ...] = ()
    relations: tuple[Relation, ...] = ()

    def to_record(self) -> dict:
        return {"text": self.text, "sections": [s.to_record() for s in self.sections],
                "relations": [r.to_record() for r in self.relations]}

    @classmethod
    def from_record(cls, data: dict) -> "Brief":
        return cls(text=data["text"],
                   sections=tuple(StepResult.from_record(s) for s in data.get("sections") or ()),
                   relations=tuple(Relation.from_record(r)
                                   for r in data.get("relations") or ()))
