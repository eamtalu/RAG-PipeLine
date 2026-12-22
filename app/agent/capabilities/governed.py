"""The governed-tool contract, checked by the executor (Gate 2 step J, owner 22 Dec 2026).

A tool that produces a governed business answer - a KPI, a count, a list or breakdown, or a
business status - declares the dictionary definition it uses (`ToolSpec.governed_definition`):
"resolved" when it resolves a published key from its input, as `get_metric` does, or a fixed key.
Its successful result must name the definition key and exact published version, and its
provenance (the source or builder and the mapping version). The executor checks every successful
result of such a tool here; one that does not keep the contract becomes an error, so the model
never receives a governed-looking figure that names no definition.

The duties stay apart: the classifier proposes what the person wants; the tool resolves and
enforces the definition; the executor checks the tenant, company and site before any read.
"""

from __future__ import annotations

import json

#: a tool that resolves its definition from its input
RESOLVED = "resolved"


def checked_governed_result(declared: str | None, tool: str, result: str) -> str:
    """The result as it may reach the model: unchanged when it keeps the contract (or the tool
    is not governed, or the result is a refusal), else an error naming what is missing.

    (None, "get_transaction", '{"rows": ...}') -> unchanged ;
    ("resolved", "get_metric", '{"value": 0.9}') -> '{"error": "get_metric gave no published
    definition ..."}' ; ("units_short", ..., a result for fill_rate) -> error naming both
    """
    if declared is None:
        return result
    # Step 1: Read the result once; a refusal is known by its error key wherever it stands, and
    # leaves with its reason only (second review of step J part 1).
    try:
        out = json.loads(result)
    except ValueError:
        out = None
    if isinstance(out, dict) and "error" in out:
        return bare_refusal(out)
    # Step 2: A success must name its published definition and provenance, or it is withheld.
    problem = "the result is not a JSON object" if not isinstance(out, dict) else _problem(
        declared, out)
    if problem is None:
        return result
    return json.dumps({"error": f"{tool} gave no published definition: {problem}; "
                                "the result is withheld"})


def _problem(declared: str, out: dict) -> str | None:
    """What the result lacks, or None. ('resolved', a result naming fill_rate v1 and its
    provenance) -> None ; (a result with no definition) -> "no definition key and version" """
    definition, provenance = out.get("definition"), out.get("provenance")
    if not (isinstance(definition, dict) and _is_text(definition.get("key"))
            and _is_version(definition.get("version"))):
        return "no definition key and published version"
    if declared != RESOLVED and definition["key"] != declared:
        return f"it declares {declared} but names {definition['key']}"
    if not (isinstance(provenance, dict) and _is_text(provenance.get("source"))
            and _is_version(provenance.get("mapping_version"))):
        return "no provenance (source and mapping version)"
    return None


#: the only fields a refusal may carry, so a refusal never smuggles a figure or rows
REFUSAL_FIELDS = ("error", "unsupported", "detail")


def bare_refusal(out: dict) -> str:
    """A refusal with its data stripped and a non-empty error (reviews of step J part 1).

    >>> bare_refusal({"error": "x", "unsupported": "y", "value": 0.9})
    '{"error": "x", "unsupported": "y"}'
    >>> bare_refusal({"error": None, "value": 0.9})
    '{"error": "the governed tool refused"}'
    """
    kept = {k: out[k] for k in REFUSAL_FIELDS if _is_text(out.get(k))}
    kept.setdefault("error", "the governed tool refused")
    return json.dumps({k: kept[k] for k in REFUSAL_FIELDS if k in kept})


def _is_text(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_version(value) -> bool:
    """A published version: a whole number from 1. (1) -> True ; (True), ("draft") -> False"""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1
