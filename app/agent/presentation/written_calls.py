"""Presentation calls the model wrote out as text instead of calling (step 19).

On 14 November the live model drew its chart with a real `chart_from_data` call and then wrote
`state_findings findings: [...] reasoning: [...]` and `suggest_followups items: [...]` as prose, so
the reader saw raw arguments where the findings should have been. This module lifts such passages
off the answer: each becomes a synthetic trace entry (`written: True`) that the lift validates and
turns into a block exactly as a real call, and the figure guards read as they read a real call.
Pure, doctested.
"""

from __future__ import annotations

import json
import re

from app.services.analytics_agent.presentation_tools import PRESENTATION_TOOL_NAMES

#: a line that opens a written-out call: the tool name alone, or followed by its first argument
_OPENER = re.compile(r"^\s*(?P<tool>[a-z_]+)(?:\s*[:(]?\s*(?P<rest>[a-z_]+\s*[:=].*))?\s*$")
#: an argument line: `key: value` or `key = value` or `key=value`
_ARG = re.compile(r"^\s*(?P<key>[a-z_]+)\s*[:=]\s*(?P<value>.*)$")
#: several arguments on one line: `title: "..." kind: "bar" measure: "picked"`
_INLINE_ARG = re.compile(r"(?P<key>[a-z_]+)\s*[:=]\s*(?P<value>\"(?:[^\"\\\\]|\\\\.)*\"|\[[^\]]*\]|[^\s]+)")


def _parse_value(raw: str):
    """A written value as the argument it means: JSON when it reads as JSON, else the bare words.

    >>> _parse_value('["a", "b"]'), _parse_value('"bar"'), _parse_value("picked"), _parse_value("")
    (['a', 'b'], 'bar', 'picked', '')
    """
    text = raw.strip().rstrip(",")
    if not text:
        return ""
    if text[0] in "[{\"":
        try:
            return json.loads(text)
        except ValueError:
            return text.strip("\"")
    return text


def _args_of(line: str) -> dict:
    """Every `key: value` pair on one line.

    >>> _args_of('title: "Top 10" kind: "bar" measure: "picked"')
    {'title': 'Top 10', 'kind': 'bar', 'measure': 'picked'}
    """
    return {m.group("key"): _parse_value(m.group("value")) for m in _INLINE_ARG.finditer(line)}


def lift_written_calls(answer: str, known: frozenset[str] = PRESENTATION_TOOL_NAMES) -> tuple[str, list[dict]]:
    """The answer without the written-out calls, and those calls as synthetic trace entries.

    >>> text, calls = lift_written_calls('Lead.\\n\\nsuggest_followups\\nitems: ["Why?"]\\n\\nMore.')
    >>> text, [(c["tool"], c["input"], c["written"]) for c in calls]
    ('Lead.\\n\\nMore.', [('suggest_followups', {'items': ['Why?']}, True)])
    >>> lift_written_calls("No calls here, just 3 words.")[1]
    []
    """
    kept: list[str] = []
    calls: list[dict] = []
    lines = answer.split("\n")
    i = 0
    while i < len(lines):
        opener = _OPENER.match(lines[i])
        tool = opener.group("tool") if opener else None
        if tool not in known:
            kept.append(lines[i])
            i += 1
            continue
        # Step 1: Gather the call's arguments from the opener's tail and the `key: value` lines that
        # follow, until a blank line or a line that is neither, so the sentences after it stay
        args: dict = _args_of(opener.group("rest") or "")
        i += 1
        while i < len(lines):
            line = lines[i]
            arg = _ARG.match(line)
            if not line.strip() or arg is None or arg.group("key") in known:
                break
            args.update(_args_of(line) or {arg.group("key"): _parse_value(arg.group("value"))})
            i += 1
        if args:
            calls.append({"tool": tool, "input": args, "result": "{}", "result_preview": "{}", "written": True})
        else:
            kept.append(lines[i - 1])  # a bare tool name with nothing after it is just a word
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip()
    return text, calls


#: A line that only names a block the model meant to show ("[Line chart: Deliveries per day]",
#: "**[Table]**"): the block itself is drawn from the calls, so the line is noise in the text.
_PLACEHOLDER = re.compile(
    r"^[ \t]*[*_]*\[\s*(?:(?:line|bar|pie|area|column|trend)\s+)?(?:chart|graph|table|heat\s*map|kpis?|tiles?|findings)\b"
    r"[^\]\n]*\][*_]*[ \t]*$\n?", re.I | re.M)


def strip_placeholders(answer: str) -> str:
    """The answer without lines that only name a block, such as "[Line chart: …]" (step 24).

    >>> strip_placeholders("Lead.\\n\\n[Line chart: Deliveries per day]\\n\\n- Fact")
    'Lead.\\n\\n- Fact'
    >>> strip_placeholders("Item 104441 [milk] was over-picked.")
    'Item 104441 [milk] was over-picked.'
    """
    if "[" not in answer:
        return answer
    return re.sub(r"\n{3,}", "\n\n", _PLACEHOLDER.sub("", answer)).strip()



def _instruction_texts() -> tuple[str, ...]:
    """The sentences tools hand the model as instructions, which must never reach the person."""
    from app.services.analytics_agent.activity_tools import DRAWN_FOR_YOU

    return (DRAWN_FOR_YOU,)


def strip_instruction_echoes(answer: str) -> str:
    """The answer without any instruction a tool result gave the model, whole or sentence by
    sentence, because a model sometimes copies it into its reply (chunk 258: live on 29 Nov 2026
    the heat map instruction ended an answer word for word).

    >>> strip_instruction_echoes("No logins on Sunday.")
    'No logins on Sunday.'
    """
    cleaned = answer
    for text in _instruction_texts():
        # Step 1: the whole instruction first, then each of its sentences, so a partial copy
        # goes too and a sentence of the person's answer that only mentions a heat map stays
        pieces = [text] + [p if p.endswith(".") else p + "." for p in text.split(". ")]
        for piece in pieces:
            cleaned = cleaned.replace(piece, "")
    if cleaned == answer:
        return answer
    lines = [line.rstrip() for line in cleaned.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
