"""The labelled questions a classifier model is measured on.

A file holds a glossary, a library of subjects and the cases. Each case is one message with the
subjects on offer and the label a person gave it: its scope, kind of work, the tool groups it
cannot be answered without, and which subject it refers to. A malformed case is refused with
its id, so a typing mistake in the file can never become a quietly wrong measurement.

The model is shown neutral subject ids (s1, s2, ...) in the order the case lists them, so the
name a subject has in the file cannot give the answer away.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping

import yaml

from app.agent.intent.classifier import SubjectOption
from app.agent.intent.decision import AMBIGUOUS, IN_SCOPE
from app.agent.intent.scores import CAPABILITIES, SCOPES, STANDALONE, WORK_KINDS

SPLITS = ("tune", "test")
CASE_KEYS = frozenset(
    {"id", "split", "q", "subjects", "scope", "work", "needs", "focus", "unsupported"}
)


@dataclass(frozen=True, slots=True)
class EvalCase:
    """One labelled message. `work` is None when the message asks for no work the system does."""

    id: str
    split: str  # tune | test
    question: str
    subjects: tuple[SubjectOption, ...]
    scope: str
    work: str | None
    needs: frozenset[str]  # the tool groups the answer cannot do without
    focus: str  # a shown subject id | standalone | ambiguous
    is_unsupported: bool


@dataclass(frozen=True, slots=True)
class CaseSet:
    glossary: Mapping[str, tuple[str, ...]]
    cases: tuple[EvalCase, ...]

    def of_split(self, split: str) -> tuple[EvalCase, ...]:
        return tuple(case for case in self.cases if case.split == split)


SENTENCES, FIELDS = "sentences", "fields"


def load_cases(path: Path, *, subject_format: str = SENTENCES) -> CaseSet:
    """The cases of a YAML file, refused with a named reason when malformed.

    (tests/evals/classifier.yaml) -> CaseSet(glossary={"sites": (...)}, cases=(EvalCase, ...))
    """
    return parse_cases(yaml.safe_load(Path(path).read_text()), subject_format=subject_format)


def parse_cases(raw: Mapping[str, Any], *, subject_format: str = SENTENCES) -> CaseSet:
    """The cases of a loaded file.

    ({"subjects": {"shorts": "..."}, "cases": [{"id": "c1", "subjects": ["shorts"],
    "focus": "shorts", ...}]}) -> the case shows the model subject "s1" and expects focus "s1" ;
    (a case with split "holdout") -> ValueError naming the case and "split" ;
    (subject_format "fields") -> each subject is shown as its line of `subject_fields`, the
    form production sends; a subject with no such line is refused by name
    """
    library = _library(raw, subject_format)
    cases: list[EvalCase] = []
    seen: set[str] = set()
    for entry in raw.get("cases") or ():
        case = _parse_case(entry, library)
        if case.id in seen:
            raise ValueError(f"case {case.id!r} is listed twice")
        seen.add(case.id)
        cases.append(case)
    glossary = {kind: tuple(names) for kind, names in (raw.get("glossary") or {}).items()}
    return CaseSet(glossary=glossary, cases=tuple(cases))


def _library(raw: Mapping[str, Any], subject_format: str) -> dict[str, str]:
    """Subject name to the text the classifier is shown, in the format asked for.

    ("sentences") -> the `subjects` map ; ("fields") -> the `subject_fields` line of every
    subject, or the subject's own text when that is already a line of fields
    """
    sentences = dict(raw.get("subjects") or {})
    if subject_format == SENTENCES:
        return sentences
    if subject_format != FIELDS:
        raise ValueError(f"subject_format must be {SENTENCES!r} or {FIELDS!r}")
    fields = dict(raw.get("subject_fields") or {})
    library = {}
    for name, sentence in sentences.items():
        line = fields.get(name) or (sentence if sentence.startswith("site=") else None)
        if line is None:
            raise ValueError(f"subject {name!r} has no line in subject_fields")
        library[name] = line
    return library


def _parse_case(entry: Mapping[str, Any], library: Mapping[str, str]) -> EvalCase:
    """One case, checked field by field.

    ({"id": "c1", "split": "tune", "q": "...", "scope": "in_scope", "work": "lookup",
    "needs": ["analytics"]}) -> EvalCase(focus="standalone", subjects=()) ;
    ({"work": "poetry", ...}) -> ValueError "case 'c1': work must be one of [...]"
    """
    where = f"case {entry.get('id')!r}"
    unknown = sorted(set(entry) - CASE_KEYS)
    if unknown:
        raise ValueError(f"{where}: unknown keys {unknown}")
    _require(entry.get("split") in SPLITS, where, f"split must be one of {list(SPLITS)}")
    _require(entry.get("scope") in SCOPES, where, f"scope must be one of {list(SCOPES)}")
    work, is_unsupported = entry.get("work"), bool(entry.get("unsupported", False))
    _require(work is None or work in WORK_KINDS, where, f"work must be one of {list(WORK_KINDS)}")
    # Step 1: A warehouse question must say what work it is, because a case without a label
    # would be left out of the under-routing count and make the result look better than it is.
    if entry["scope"] == IN_SCOPE and not is_unsupported:
        _require(work is not None, where, "an in_scope case needs its work")
    needs = frozenset(entry.get("needs") or ())
    _require(needs <= set(CAPABILITIES), where, f"needs must be among {list(CAPABILITIES)}")
    # Step 2: Swap the library names for neutral ids, otherwise a name such as "shorts_brighton"
    # would tell the model which subject a question about Brighton refers to.
    names = list(entry.get("subjects") or ())
    for name in names:
        _require(name in library, where, f"subject {name!r} is not in the subjects library")
    shown = {name: f"s{position}" for position, name in enumerate(names, start=1)}
    focus = entry.get("focus", STANDALONE)
    _require(
        focus in (STANDALONE, AMBIGUOUS) or focus in shown,
        where, f"focus must be standalone, ambiguous or one of the case's subjects {names}",
    )
    return EvalCase(
        id=str(entry["id"]),
        split=entry["split"],
        question=str(entry["q"]),
        subjects=_marked_latest(tuple(SubjectOption(id=shown[name], summary=library[name])
                                      for name in names)),
        scope=entry["scope"],
        work=work,
        needs=needs,
        focus=shown.get(focus, focus),
        is_unsupported=is_unsupported,
    )


def _marked_latest(subjects: tuple[SubjectOption, ...]) -> tuple[SubjectOption, ...]:
    """The subjects with the youngest one marked latest, read from the age every line of fields
    ends with ("| 2 min ago"), as the shortlist marks it in production (chunk 406). Lines
    without an age (the sentence format) mark none, which leaves the older-subject rule out.

    ((s1 "| 9 min ago", s2 "| 3 min ago")) -> s2 marked ; (two sentences) -> none marked
    """
    ages = [_minutes_ago(subject.summary) for subject in subjects]
    if not subjects or None in ages:
        return subjects
    youngest = min(ages)
    return tuple(replace(subject, is_latest=age == youngest)
                 for subject, age in zip(subjects, ages))


def _minutes_ago(summary: str) -> int | None:
    """The age a line of fields ends with, in minutes; None when it has none.

    >>> _minutes_ago("site=BRI | the person named: route=14 | 3 min ago"), _minutes_ago("Route 14")
    (3, None)
    >>> _minutes_ago("site=BRI | 2 h ago")
    120
    """
    match = re.search(r"\|\s*(\d+)\s*(min|h|days?)\s+ago\s*$", summary)
    if not match:
        return None
    return int(match.group(1)) * {"min": 1, "h": 60}.get(match.group(2), 24 * 60)


def _require(is_met: bool, where: str, problem: str) -> None:
    if not is_met:
        raise ValueError(f"{where}: {problem}")
