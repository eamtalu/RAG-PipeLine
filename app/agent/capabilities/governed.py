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
    if declared is None or result.lstrip().startswith('{"error"'):
        return result
    problem = _problem(declared, result)
    if problem is None:
        return result
    return json.dumps({"error": f"{tool} gave no published definition: {problem}; "
                                "the result is withheld"})


def _problem(declared: str, result: str) -> str | None:
    """What the result lacks, or None. ('resolved', a result naming fill_rate v1 and its
    provenance) -> None ; (a result with no definition) -> "no definition key and version" """
    try:
        out = json.loads(result)
    except ValueError:
        return "the result is not a JSON object"
    if not isinstance(out, dict):
        return "the result is not a JSON object"
    definition, provenance = out.get("definition"), out.get("provenance")
    if not (isinstance(definition, dict) and definition.get("key")
            and isinstance(definition.get("version"), int)):
        return "no definition key and version"
    if declared != RESOLVED and definition["key"] != declared:
        return f"it declares {declared} but names {definition['key']}"
    if not (isinstance(provenance, dict) and provenance.get("source")
            and provenance.get("mapping_version") is not None):
        return "no provenance (source and mapping version)"
    return None
