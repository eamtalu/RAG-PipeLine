"""The check of a tool's arguments against the tool's own input schema (chunk 398).

A model fills in a tool's arguments; nothing made sure they fit before the tool's code ran.
`checked_arguments` does, for exactly the schema keywords the tools use. A value that is
plainly the right thing in the wrong type is converted (the text "7" for a whole number); an
empty optional value is left out; everything else is a problem, named in a sentence the model
can act on. Nothing missing is ever filled in, and the result is checked like any other value.
The registry calls it before a tool's runner, so refused arguments never reach the tool.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

#: every schema keyword this check understands; a test fails when a tool uses another one
KNOWN_KEYWORDS = frozenset({
    "type", "properties", "required", "additionalProperties", "enum", "items", "minItems",
    "maxItems", "maxLength", "description",
})
_WHOLE = re.compile(r"^-?\d+$")
_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_BOOLEANS = {"true": True, "false": False}


def checked_arguments(
    schema: Mapping[str, Any], args: Any,
) -> tuple[dict[str, Any] | None, list[str]]:
    """The arguments as the tool may be given them, or the problems that stop it.

    >>> checked_arguments({"type": "object", "properties": {"days": {"type": "integer"}},
    ...                    "required": ["days"]}, {"days": "7"})
    ({'days': 7}, [])
    >>> checked_arguments({"type": "object", "properties": {"days": {"type": "integer"}},
    ...                    "required": ["days"]}, {"days": "many"})
    (None, ['days must be a whole number (got "many")'])
    """
    if not isinstance(args, Mapping):
        return None, ["the arguments must be an object of named values"]
    properties: Mapping[str, Any] = schema.get("properties") or {}
    required = tuple(schema.get("required") or ())
    clean: dict[str, Any] = {}
    problems: list[str] = []
    for name, value in args.items():
        # Step 1: Refuse a name the tool does not have when its schema is closed, because a
        # model that invents an argument believes it changed what the tool reads.
        if name not in properties:
            if schema.get("additionalProperties") is False:
                problems.append(f"{name} is not an argument of this tool")
            else:
                clean[name] = value
            continue
        # Step 2: Leave an empty optional value out, never fill it in: absent is what the
        # tool's own default handles.
        if value is None:
            continue
        fitted, problem = _fitted(name, value, properties[name])
        if problem:
            problems.append(problem)
        else:
            clean[name] = fitted
    problems += [f"{name} is required" for name in required if name not in clean
                 and not any(p.startswith(f"{name} ") for p in problems)]
    return (None, problems) if problems else (clean, [])


def _fitted(name: str, value: Any, rule: Mapping[str, Any]) -> tuple[Any, str | None]:
    """One value converted when that is safe and checked against its rule.

    ("days", "7", {"type": "integer"}) -> (7, None) ;
    ("site", "LDS", {"type": "string", "enum": ["BRI"]}) -> (None, "site must be one of BRI")
    """
    kind = rule.get("type")
    value, problem = _typed(name, value, kind)
    if problem:
        return None, problem
    if "enum" in rule and value not in rule["enum"]:
        return None, f"{name} must be one of {', '.join(map(str, rule['enum']))} (got {_shown(value)})"
    if kind == "string" and "maxLength" in rule and len(value) > rule["maxLength"]:
        return None, f"{name} is longer than {rule['maxLength']} characters"
    if kind == "array":
        return _fitted_list(name, value, rule)
    return value, None


def _typed(name: str, value: Any, kind: str | None) -> tuple[Any, str | None]:
    """The value in the type its rule names, converted only when the text says exactly that.

    ("days", " 14 ", "integer") -> (14, None) ; ("days", 7.5, "integer") -> (None, "days must
    be a whole number ...") ; ("on", "true", "boolean") -> (True, None)
    """
    text = value.strip() if isinstance(value, str) else None
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if kind == "integer":
        if text is not None and _WHOLE.match(text):
            return int(text), None
        if is_number and float(value).is_integer():
            return int(value), None
        return None, f"{name} must be a whole number (got {_shown(value)})"
    if kind == "number":
        if text is not None and _NUMBER.match(text):
            return (int(text) if _WHOLE.match(text) else float(text)), None
        return (value, None) if is_number else (None, f"{name} must be a number (got {_shown(value)})")
    if kind == "boolean":
        if text is not None and text.lower() in _BOOLEANS:
            return _BOOLEANS[text.lower()], None
        return (value, None) if isinstance(value, bool) else (
            None, f"{name} must be true or false (got {_shown(value)})")
    if kind == "string":
        return (value, None) if isinstance(value, str) else (None, f"{name} must be text (got {_shown(value)})")
    if kind == "array":
        return (list(value), None) if isinstance(value, (list, tuple)) else (
            None, f"{name} must be a list (got {_shown(value)})")
    if kind == "object":
        return (value, None) if isinstance(value, Mapping) else (None, f"{name} must be an object")
    return value, None


def _fitted_list(name: str, values: list, rule: Mapping[str, Any]) -> tuple[Any, str | None]:
    """A list checked for its length and each of its items.

    ("where", ["a", 2], items string) -> (None, "where[1] must be text ...")
    """
    if len(values) < rule.get("minItems", 0):
        return None, f"{name} needs at least {rule['minItems']} item(s)"
    if "maxItems" in rule and len(values) > rule["maxItems"]:
        return None, f"{name} takes at most {rule['maxItems']} item(s)"
    fitted = []
    for index, item in enumerate(values):
        clean, problem = _fitted(f"{name}[{index}]", item, rule.get("items") or {})
        if problem:
            return None, problem
        fitted.append(clean)
    return fitted, None


def _shown(value: Any) -> str:
    """A value as it is quoted back to the model, kept short.

    >>> _shown("many")
    '"many"'
    """
    text = f'"{value}"' if isinstance(value, str) else str(value)
    return text if len(text) <= 40 else text[:37] + "..."
