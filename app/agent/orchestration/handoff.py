"""What a later workflow stage is given: the typed results that exist and the steps missing.

A step of a later stage is declared to take `Handoff[Section]`, never a bare `Section`: that is
what it really receives, and the plan check (`workflow.check_plan`) and the runner check the
same declaration (`accepts`). A missing step is named with an approved failure code and a safe
message, never an exception's text, because the next agent and the person's report read it.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Generic, TypeVar, get_args, get_origin

T = TypeVar("T")

#: the only reasons a step can be missing; the message is what a report may show
FAILURE_MESSAGES = {
    "timeout": "the source did not answer in time",
    "error": "the step could not be completed",
    "wrong_result": "the step returned a result of the wrong kind",
    "interrupted": "the step was interrupted and its retries are used up",
    "not_run": "not run: the stage before it had nothing to hand on",
    "access_withdrawn": "not run: access to the run was withdrawn",
    "workflow_changed": ("not resumed: the workflow changed since this run started; "
                         "start a fresh run"),
}


@dataclass(frozen=True, slots=True)
class Missing:
    """A step without a result: its key and an approved failure code."""

    step: str
    failure: str

    def __post_init__(self) -> None:
        if self.failure not in FAILURE_MESSAGES:
            raise ValueError(f"unknown failure code {self.failure!r}")

    @property
    def message(self) -> str:
        return FAILURE_MESSAGES[self.failure]


@dataclass(frozen=True)
class Handoff(Generic[T]):
    """The previous stage's results of one declared type, and the steps that gave none."""

    item_type: type
    outputs: tuple[Any, ...]
    received: tuple[str, ...]
    missing: tuple[Missing, ...]

    def to_record(self) -> dict:
        return {"received": list(self.received),
                "missing": [{"step": m.step, "failure": m.failure} for m in self.missing]}


def is_handoff_of(declared: Any, item_type: type) -> bool:
    """Whether an agent declared to take `declared` takes the hand-off of `item_type` results.

    >>> class Section: ...
    >>> is_handoff_of(Handoff[Section], Section), is_handoff_of(Section, Section)
    (True, False)
    """
    return get_origin(declared) is Handoff and get_args(declared) == (item_type,)


def accepts(declared: Any, given: Any) -> bool:
    """Whether a value is what an agent declared it takes; a hand-off by its item type.

    >>> class Section: ...
    >>> empty = Handoff(Section, (), (), ())
    >>> accepts(Handoff[Section], empty), accepts(Section, empty)
    (True, False)
    """
    if get_origin(declared) is Handoff:
        return isinstance(given, Handoff) and given.item_type is get_args(declared)[0]
    return isinstance(given, declared)


def type_name(declared: Any) -> str:
    """A declared type as people read it.

    >>> class Section: ...
    >>> type_name(Section), type_name(Handoff[Section])
    ('Section', 'Handoff[Section]')
    """
    if get_origin(declared) is Handoff:
        return f"Handoff[{get_args(declared)[0].__name__}]"
    return declared.__name__
