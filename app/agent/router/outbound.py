"""Secrets are replaced in everything that leaves for a model provider.

`scrub_outbound` is called by the guarded model (`app/agent/router/guarded.py`), the one place
every provider call passes, so the rule holds for the question, the history, the subjects in a
prompt, the model's own earlier tool requests and every tool result, whoever built the messages.
It is pure: the caller's messages are never changed, and a message with nothing to replace is
passed on as the same object, so a clean run pays no copy.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import BaseMessage

from app.services.notifications.redact import redact_secrets

#: content blocks that carry binary data, where a text rule could only do damage
_BINARY_BLOCKS = frozenset({"image", "image_url", "file", "document"})


def scrub_outbound(payload: Any) -> Any:
    """What a provider is sent: the same payload with every secret value replaced.

    >>> scrub_outbound("GET /m3api?M3Credentials=abc&CONO=100 failed")
    'GET /m3api?M3Credentials=<redacted>&CONO=100 failed'
    >>> scrub_outbound([("human", "password=abc")])
    [('human', 'password=<redacted>')]
    """
    if isinstance(payload, str):
        return redact_secrets(payload)
    if isinstance(payload, (list, tuple)):
        return _scrubbed_items(payload, _scrub_message)
    return payload  # a prompt value or another input kind: nothing in this code base sends one


def _scrub_message(message: Any) -> Any:
    """One message of any accepted form, scrubbed; the same object when nothing changed.

    (ToolMessage "…Password=abc…") -> a copy with "Password=<redacted>" ;
    (HumanMessage "How many short releases today?") -> the same object
    """
    if not isinstance(message, BaseMessage):
        return _scrub_value(message)  # a (role, text) pair, a dict message or a plain string
    # Step 1: Scrub the text and the blocks, because a tool result or a question is content.
    changes: dict[str, Any] = {}
    content = _scrub_value(message.content)
    if content is not message.content:
        changes["content"] = content
    # Step 2: Scrub the arguments of earlier tool requests, because the model repeats a secret
    # it read in a tool result when it asks for the next tool, and that request is replayed.
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        scrubbed_calls = _scrub_value(tool_calls)
        if scrubbed_calls is not tool_calls:
            changes["tool_calls"] = scrubbed_calls
    return message.model_copy(update=changes) if changes else message


def _scrub_value(value: Any) -> Any:
    """A nested value with every string scrubbed; the same object when nothing changed.

    ({"url": "token=abc", "n": 3}) -> {"url": "token=<redacted>", "n": 3} ;
    ({"type": "image_url", ...}) -> the same object, binary blocks are left alone
    """
    if isinstance(value, str):
        scrubbed = redact_secrets(value)
        return value if scrubbed == value else scrubbed
    if isinstance(value, dict):
        if value.get("type") in _BINARY_BLOCKS:
            return value
        scrubbed = {key: _scrub_value(item) for key, item in value.items()}
        return value if all(scrubbed[key] is value[key] for key in value) else scrubbed
    if isinstance(value, (list, tuple)):
        return _scrubbed_items(value, _scrub_value)
    return value


def _scrubbed_items(items: Any, scrub) -> Any:
    """A list or tuple with `scrub` applied to each item; the same object when nothing changed.

    (["token=abc", 3], _scrub_value) -> ["token=<redacted>", 3] ; (clean list) -> the same list
    """
    scrubbed = [scrub(item) for item in items]
    if all(new is old for new, old in zip(scrubbed, items)):
        return items
    return type(items)(scrubbed) if isinstance(items, tuple) else scrubbed
