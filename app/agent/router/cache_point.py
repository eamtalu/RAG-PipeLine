"""The prompt cache point: one mark after our own fixed text (chunk 396).

Every answer call starts with the same front: the built-in tool descriptions, then the system
instructions. A provider that caches prompts keeps everything up to a mark and bills a later
call that starts the same way at a fraction of the input price. This module places that one
mark, on the system text, in the form the provider reads. A provider sends the tools before the
system text, so one mark there covers both.

Nothing after the front is marked: the conversation, the question and tool results change from
call to call. The guarded model calls this when tools are bound, for a model the settings name;
the classifier's call and the topic gate never pass through it.
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import SystemMessage

#: Bedrock's Converse API: a block of its own after the text
CONVERSE = "converse"
#: Anthropic's Messages API: a property of the text block
ANTHROPIC = "anthropic"
_MARKS = ("cachePoint", "cache_control")


def mark_fixed_front(messages: Any, style: str | None) -> Any:
    """The same messages with the system text marked as the end of the cached front; the
    caller's own list and messages are left as they were.

    ([system "You answer from tools.", question], "converse") -> [system [{"type": "text",
    "text": "You answer..."}, {"cachePoint": {"type": "default"}}], question] ;
    (no system message, or style None, or not a list of messages) -> the input unchanged
    """
    if style is None or not isinstance(messages, list):
        return messages
    for index, message in enumerate(messages):
        if isinstance(message, SystemMessage):
            marked = _marked(message.content, style)
            if marked is None:
                return messages
            return [*messages[:index], SystemMessage(content=marked), *messages[index + 1:]]
    return messages


def _marked(content: Any, style: str) -> list[dict[str, Any]] | None:
    """A system text as blocks ending in the mark; None when it is already marked or empty.

    ("You answer.", "anthropic") -> [{"type": "text", "text": "You answer.", "cache_control":
    {"type": "ephemeral"}}] ; (blocks that already hold a mark) -> None
    """
    blocks = [{"type": "text", "text": content}] if isinstance(content, str) else [
        dict(block) if isinstance(block, dict) else {"type": "text", "text": str(block)}
        for block in content]
    if not blocks or any(mark in block for block in blocks for mark in _MARKS):
        return None
    if style == CONVERSE:
        return [*blocks, {"cachePoint": {"type": "default"}}]
    return [*blocks[:-1], {**blocks[-1], "cache_control": {"type": "ephemeral"}}]
