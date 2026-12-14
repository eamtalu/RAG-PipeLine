"""Typed answer blocks lifted off the tool trace (stage D, step 5).

The model asks for a chart, a table or follow-ups by calling the presentation tools; this module
turns those calls, in order, into the blocks the wire contract carries, validated once more and
capped. A call the tool already refused (its result names `problems`) is not a block. The guards
read the same calls: every number in a chart or table must appear in a data tool's result.
"""

from __future__ import annotations

import json
import logging
import re

from app.agent.presentation.charts import (
    GROUPED_TOOLS,
    auto_chart,
    auto_heatmap,
    auto_kpis,
    auto_people_table,
    auto_story_table,
    usable_result,
)
from app.agent.presentation.entities import entities_from_trace
from app.services.analytics_agent.action_tools import ACTION_TOOL_NAMES
from app.services.analytics_agent.presentation_tools import (
    CHART_FROM_DATA,
    PRESENTATION_TOOL_NAMES,
    SUGGEST_FOLLOWUPS,
    block_from_call,
)

#: The calls that draw rather than read: the presentation tools and the action tools (step 8).
DRAWING_TOOL_NAMES = PRESENTATION_TOOL_NAMES | ACTION_TOOL_NAMES

logger = logging.getLogger(__name__)

MAX_BLOCKS = 8  # equal to the wire contract's cap; one block per kind keeps the bound
#: The blocks in reading order: who it is about, the key figures, the picture, the records, what
#: it means, then the things to act on and the follow-ups.
ORDER = ("entities", "kpis", "chart", "heatmap", "table", "findings", "form", "receipt", "choice", "followups")
#: The presentation arguments whose words the figure guards read (step 19), as whole strings so
#: `evidence.figures` keeps its own comma, date and ordinal handling.
TEXT_KEYS = ("values", "findings", "reasoning", "recommendations", "reasons", "limitations")
_NUMBER = re.compile(r"-?\d+(?:\.\d+)?")


def is_presentation_call(call: dict) -> bool:
    """Whether a trace entry is a presentation call rather than a data call.

    >>> is_presentation_call({"tool": "show_chart"}), is_presentation_call({"tool": "aggregate_releases"})
    (True, False)
    """
    return call.get("tool") in DRAWING_TOOL_NAMES


def data_trace(trace: list[dict]) -> list[dict]:
    """The data calls only, so a presentation call never counts as evidence of a data call.

    >>> [t["tool"] for t in data_trace([{"tool": "show_chart"}, {"tool": "list_releases"}])]
    ['list_releases']
    """
    return [t for t in trace if not is_presentation_call(t)]


def _refused(call: dict) -> bool:
    return str(call.get("result", call.get("result_preview", ""))).lstrip().startswith('{"problems"')


def blocks_from_trace(trace: list[dict], *, only_grounded: bool = False) -> list[dict]:
    """The blocks the presentation calls describe, in order, at most MAX_BLOCKS, one per kind
    (the last chart wins, the last table wins, the last follow-ups win), plus the entities the
    data calls named (step 14c). With `only_grounded`, only the blocks whose numbers were copied
    from a data result (a `chart_from_data` chart, the shape the lift draws from the data, the
    entities), the ones a withheld answer may still carry (step 19).

    >>> blocks_from_trace([{"tool": "suggest_followups", "input": {"items": ["Why?"]}, "result": "{}"}])
    [{'type': 'followups', 'items': ['Why?']}]
    >>> blocks_from_trace([{"tool": "aggregate_releases", "input": {}, "result": "{}"}])
    []
    >>> blocks_from_trace([{"tool": "suggest_followups", "input": {"items": ["Why?"]}, "result": "{}"}], only_grounded=True)
    []
    """
    by_type: dict[str, dict] = {}
    latest: tuple[str, dict] | None = None  # the last usable data result so far (step 19)
    # the last grouped result, the one a chart can be drawn from, and whether the model asked it
    # for a ranking; a list read after it does not replace it (step 25)
    chart_source: tuple[str, dict] | None = None
    chart_asked_sort = False
    called: set[str] = set()  # the data tools that answered before this point, for a finding's source
    for call in trace:
        if not is_presentation_call(call):
            usable = usable_result(call)
            if usable is not None:
                latest = (str(call.get("tool")), usable)
                if latest[0] in GROUPED_TOOLS:
                    chart_source = latest
                    chart_asked_sort = bool((call.get("input") or {}).get("sort"))
            if not _refused(call) and not str(call.get("result", "")).lstrip().startswith('{"error"'):
                called.add(str(call.get("tool")))
            continue
        if _refused(call) or (only_grounded and call["tool"] != CHART_FROM_DATA):
            continue
        try:
            if call["tool"] in ACTION_TOOL_NAMES:
                # an action tool's block is in its result: the runner built it from the records
                block = json.loads(call.get("result") or "{}").get("block")
                if not block:
                    continue
            else:
                block = block_from_call(call["tool"], call.get("input") or {}, data=latest, called=frozenset(called))
        except Exception as exc:  # noqa: BLE001 - a bad call is dropped and logged, never raised
            logger.warning("agent.block_dropped tool=%s reason=%s", call["tool"], str(exc)[:160])
            continue
        by_type[block["type"]] = block
    # The shape the data has wins (step 19, fix of 14 November): a day-by-hour grid is always a
    # heat map, replacing a model's line of hours; a trend over time always gets its chart, beside
    # a model's table; a ranking or a single total is drawn only when the model drew nothing.
    # These come from the data result itself, so the guards hold and a withheld answer keeps them.
    # The chart comes from the last grouped result, so reading the release list after a ranking
    # (for per-line detail) no longer loses the ranking's chart (step 25).
    if latest is not None:
        heatmap = auto_heatmap(*latest)
        if heatmap is not None:
            by_type.pop("chart", None)
            by_type["heatmap"] = heatmap.model_dump(mode="json")
        elif "chart" not in by_type and "heatmap" not in by_type:
            # with a model's table only a trend earns a chart; without one, a ranking does too
            chart = auto_chart(*chart_source, asked_sort=chart_asked_sort and "table" not in by_type) if chart_source else None
            if chart is not None:
                by_type["chart"] = chart.model_dump(mode="json")
    if latest is not None and "kpis" not in by_type and not any(k in by_type for k in ("chart", "table", "heatmap")):
        kpis = auto_kpis(*latest)
        if kpis is not None:
            by_type["kpis"] = kpis.model_dump(mode="json")
    # who was active and when (fix of 14 November): the people from the tool's own list, when the
    # model wrote them as bullets instead of drawing a table; the totals above stay beside it
    if latest is not None and "table" not in by_type:
        # ...and the story of one delivery (step 21): its transactions in time order
        table = auto_people_table(*latest) or auto_story_table(*latest)
        if table is not None:
            by_type["table"] = table.model_dump(mode="json")
    # the watchable things the data calls named (step 14c), read from the results, never the text
    entities = entities_from_trace(trace)
    if entities is not None and "entities" not in by_type:
        by_type["entities"] = entities
    ordered = [by_type[k] for k in ORDER if k in by_type]
    return ordered[:MAX_BLOCKS]


def _items(value) -> list:
    """An argument as a list: a list or tuple as it is, nothing as empty, any single value as one
    item, so a model that sends `rows: 5` is read, never crashes the run.

    >>> _items([1, 2]), _items(None), _items(5), _items("x")
    ([1, 2], [], [5], ['x'])
    """
    if value is None or value == "":
        return []
    return list(value) if isinstance(value, (list, tuple)) else [value]


def presentation_figures(trace: list[dict]) -> str:
    """Every number a presentation call carries, as one text the figure guards can read.

    >>> presentation_figures([{"tool": "show_chart", "input": {"labels": ["Mon"], "series_values": [[41, 3.5]]}}])
    '41 3.5'
    >>> presentation_figures([{"tool": "show_kpis", "input": {"labels": ["Lines"], "values": ["1,375"]}}])
    '\\n1,375'
    """
    numbers: list[str] = []
    lines: list[str] = []
    for call in trace:
        if not is_presentation_call(call):
            continue
        args = call.get("input")
        if not isinstance(args, dict):
            continue
        # chart values are numbers the model typed: each is checked exactly
        for item in _items(args.get("series_values")):
            for cell in _items(item):
                numbers.extend(_NUMBER.findall(str(cell)))
        # table cells are words, one per line, so "1,928" stays one figure and a date or a time is
        # read as one (fix of 14 November: "1,928" was checked as "1" and "928" and withheld)
        for row in _items(args.get("rows")):
            lines.extend(str(cell) for cell in _items(row) if str(cell).strip())
        # the words of the key figures and the findings (step 19) go through whole, one per line
        for key in TEXT_KEYS:
            lines.extend(str(x) for x in _items(args.get(key)) if str(x).strip())
    return " ".join(numbers) + ("\n" + "\n".join(lines) if lines else "")


def verified_trace(trace: list[dict], results: list[str], question: str = "") -> list[dict]:
    """The trace without the drawing calls that carry a figure no tool result contains, so the
    blocks drawn from it show only verified numbers (chunk 257). Data calls are all kept.

    (data call; show_table with real cells; state_findings with an invented total) ->
    (data call; show_table)
    """
    from app.agent.presentation import evidence

    return [call for call in trace
            if not is_presentation_call(call)
            or not evidence.ungrounded(presentation_figures([call]), results, question)]


def grounded_blocks_from_trace(trace: list[dict]) -> list[dict]:
    """The blocks a withheld answer may still carry: those drawn from the data itself.

    >>> grounded_blocks_from_trace([{"tool": "show_table", "input": {"title": "t", "columns": ["a"], "rows": [["1"]]}, "result": "{}"}])
    []
    """
    return blocks_from_trace(trace, only_grounded=True)


_LIST_MARK = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")
_RULE = re.compile(r"^\s*(?:-{3,}|\*{3,}|_{3,})\s*$")


def _previous_line(lines: list[str], index: int) -> int | None:
    """The index of the last non-blank line before `index`, or None.

    >>> _previous_line(["a", "", "b"], 2), _previous_line(["", "b"], 1)
    (0, None)
    """
    return next((i for i in range(index - 1, -1, -1) if lines[i].strip()), None)


def _is_followup_lead(line: str) -> bool:
    """Whether a line only introduces a list of follow-ups: a lead-in ending with a colon, a
    heading that names follow-ups, or a bullet that names them (a fact bullet ending in a colon
    stays, because its sub-points are facts).

    >>> _is_followup_lead("**Follow-up questions:**"), _is_followup_lead("## Follow-ups"), _is_followup_lead("- a:")
    (True, True, False)
    >>> _is_followup_lead("- Suggested follow-ups:")
    True
    """
    if _LIST_MARK.match(line):
        text = _LIST_MARK.sub("", line).strip().strip("*_`").strip()
        return text.endswith(":") and "follow" in text.lower()
    text = line.strip().lstrip("#").strip().strip("*_`").strip()
    return text.endswith(":") or (line.lstrip().startswith("#") and "follow" in text.lower())


def _followup_key(line: str) -> str:
    """A line as a follow-up compares: no list mark, no emphasis, no end mark, lower case.

    >>> _followup_key("- **Which picker was fastest today?**  ")
    'which picker was fastest today'
    """
    text = _LIST_MARK.sub("", line).strip().strip("*_`").strip()
    return " ".join(text.rstrip("?.! ").lower().split())


def strip_followup_lines(text: str, trace: list[dict]) -> str:
    """The answer text without the follow-up questions the chips already carry (step 23): the
    lines that repeat a `suggest_followups` item, and a closing run of them with its lead-in.

    >>> t = [{"tool": "suggest_followups", "input": {"items": ["Show by route"]}, "result": "{}"}]
    >>> strip_followup_lines("5 late.\\n\\nYou could ask:\\n- Show by route\\n- Why so late?", t)
    '5 late.'
    >>> strip_followup_lines("5 late.\\n\\nWant the same for May?", t)
    '5 late.\\n\\nWant the same for May?'
    """
    # Step 1: Only an answer whose chips carry follow-ups loses any text, otherwise a question the
    # model asks the person (with no chip to tap) would vanish
    chips = {_followup_key(str(item)) for call in trace if call.get("tool") == SUGGEST_FOLLOWUPS
             for item in _items((call.get("input") or {}).get("items"))}
    chips.discard("")
    if not chips:
        return text
    lines = text.split("\n")
    is_chip = [bool(line.strip()) and _followup_key(line) in chips for line in lines]
    # Step 2: The closing block of follow-ups (chip lines and questions) goes as a whole when it
    # repeats a chip or has two or more lines, so a reworded chip does not stay behind
    block: list[int] = []
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i].strip()
        if not line:
            continue
        if is_chip[i] or line.endswith("?"):
            block.append(i)
            continue
        break
    dropped = {i for i, chip in enumerate(is_chip) if chip}
    if block and (len(block) >= 2 or any(is_chip[i] for i in block)):
        dropped.update(block)
        # Step 3: Its lead-in ("You could ask:", "**Follow-up questions:**", "## Follow-ups") and
        # a rule above it go with it, because alone they point at nothing
        lead = _previous_line(lines, min(block))
        if lead is not None and _is_followup_lead(lines[lead]):
            dropped.add(lead)
            rule = _previous_line(lines, lead)
            if rule is not None and _RULE.match(lines[rule]):
                dropped.add(rule)
    if not dropped:
        return text
    kept = "\n".join(line for i, line in enumerate(lines) if i not in dropped)
    return re.sub(r"\n{3,}", "\n\n", kept).strip()


# a markdown image: "![](chart)", "![Units short](https://...)"; a plain [link](...) is not one
_IMAGE_MARK = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")


def strip_image_marks(text: str) -> str:
    """The answer without markdown image marks, which nothing draws (chunk 333: the model wrote
    "![](chart)" for the chart beside it, and the screen and the PDF showed it as text).

    >>> strip_image_marks("Two short.\\n\\n![](chart)\\n\\nLeft out.")
    'Two short.\\n\\nLeft out.'
    >>> strip_image_marks("A [link](https://example.invalid) stays.")
    'A [link](https://example.invalid) stays.'
    """
    if "![" not in text:
        return text
    # Step 1: Take each mark off with the spaces before it, so "short. ![x](y) See" keeps one space
    cleaned = re.sub(r"[ \t]*" + _IMAGE_MARK.pattern, "", text)
    # Step 2: Close the gap a mark on its own line leaves, otherwise the text shows an empty
    # paragraph where the mark was
    lines = [line.rstrip() for line in cleaned.split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def drop_followup_lead(text: str) -> str:
    """The text without a closing line that only introduces follow-ups ("Suggested follow-ups:"),
    left behind when the table stripper removed the list under it (step 24); a plain lead such
    as "The products short today are:" stays, because the rendered table follows it.

    >>> drop_followup_lead("Two items were short.\\n\\nSuggested follow-ups:")
    'Two items were short.'
    >>> drop_followup_lead("The products short today are:")
    'The products short today are:'
    """
    lines = text.rstrip().split("\n")
    last = _previous_line(lines, len(lines))
    if last is None or "follow" not in lines[last].lower() or not _is_followup_lead(lines[last]):
        return text
    return "\n".join(lines[:last]).strip()
