"""A conversation's short title, written once after its first answer (chunk 330).

The Ask page lists conversations by a short name, such as "Products short today", rather than the
raw first question (edge step 142, SPEC section 3). One small model call writes it; a failed, slow or
rambling reply keeps a tidied form of the question. `retitle_conversation` stores it in the
conversation's existing `title` column and mirrors the person's history again; a title changed
since (a later rename) is never overwritten. Used by app/teams_question_steps.py.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

#: The longest title the sidebar shows on one line without cutting most words.
MAX_TITLE_CHARS = 48
#: A reply with more words than this is a sentence, not a title.
MAX_TITLE_WORDS = 7
#: How long the title may take; the answer is already posted, so this only bounds the background task.
TITLE_TIMEOUT_SECONDS = 15.0

Invoke = Callable[[str], Awaitable[str]]


def fallback_title(question: str) -> str:
    """The question tidied into a title: one line, capitalised, no question mark, cut at a word.

    >>> fallback_title("  which products were short today?  ")
    'Which products were short today'
    >>> len(fallback_title("show me every product that was short on any release this week at every site")) <= 48
    True
    """
    text = " ".join(question.split()).rstrip("?.! ")
    text = text[:1].upper() + text[1:]
    if len(text) <= MAX_TITLE_CHARS:
        return text
    cut = text[: MAX_TITLE_CHARS - 1].rsplit(" ", 1)[0].rstrip(",;:- ")
    return f"{cut}…"


def clean_title(reply: str, question: str) -> str:
    """The model's reply tidied into a title, or the question's own when the reply is not one.

    >>> clean_title('"Products short today."', "q")
    'Products short today'
    >>> clean_title("Title: Top Pickers This Week", "q")
    'Top pickers this week'
    >>> clean_title("", "how many picks today?")
    'How many picks today'
    """
    # Step 1: Keep the first line without a label, quotes or a closing stop, because models add them
    line = (reply or "").strip().splitlines()[0] if (reply or "").strip() else ""
    line = re.sub(r"^(title|short title)\s*:\s*", "", line, flags=re.I).strip().strip("\"'`*").strip()
    line = line.rstrip(".!?").strip()
    # Step 2: A reply too long or wordy is a sentence, not a title; the question's own form is better
    if not line or len(line) > MAX_TITLE_CHARS or len(line.split()) > MAX_TITLE_WORDS:
        return fallback_title(question)
    # Step 3: Sentence case, because models write Title Case anyway; codes and acronyms stay
    words = line.split()
    words = [words[0][:1].upper() + words[0][1:]] + [
        w.lower() if re.fullmatch(r"[A-Z][a-z]+", w) else w for w in words[1:]]
    return " ".join(words)


def title_prompt(question: str, headline: str) -> str:
    """The one instruction the small model gets.

    >>> "whcih products" in title_prompt("whcih products were short today", "8 short.")
    True
    """
    return (
        "Write a short title for a conversation in a warehouse app, 2 to 5 words, sentence case, "
        "no quotes and no full stop. Fix spelling. Reply with the title only.\n\n"
        f"Question: {question.strip()}\n"
        f"Answer: {headline.strip()[:300]}"
    )


async def short_title(question: str, headline: str, *, invoke: Invoke,
                      timeout_seconds: float = TITLE_TIMEOUT_SECONDS) -> str:
    """The conversation's short title from one model call; the question's own form on any failure.

    (question "whcih products were short today", model says "Products short today") -> that ; (model fails) -> question tidied
    """
    try:
        reply = await asyncio.wait_for(invoke(title_prompt(question, headline)), timeout=timeout_seconds)
    except Exception as error:  # a title is a nicety: any failure keeps the question
        logger.info("titles.fallback reason=%s", type(error).__name__)
        return fallback_title(question)
    return clean_title(reply, question)


def default_invoke() -> Invoke:
    """The small model call the titles use: the topic gate's model when one is set, else the pinned one."""
    from langchain_core.messages import HumanMessage

    from app.agent.gateway.context import snapshot_settings
    from app.agent.runtime.grounded import make_model

    model = snapshot_settings().model
    small = dataclasses.replace(model, name=model.gate_model or model.name, max_tokens=40, think=False)
    chat = make_model(small)

    async def invoke(prompt: str) -> str:
        reply = await chat.ainvoke([HumanMessage(content=prompt)])
        content = reply.content
        return content if isinstance(content, str) else " ".join(str(part.get("text", "")) for part in content if isinstance(part, dict))

    return invoke


async def retitle_conversation(customer_code: str, conversation_id: str, *, question: str,
                               headline: str, after: Callable[[], Awaitable[None]] | None = None,
                               invoke: Invoke | None = None) -> bool:
    """Give a new conversation its short title once, then let `after` mirror the history again.

    (new conversation titled by its question) -> True, title "Products short today" ; (renamed since) -> False
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsConversationRepository

    # Step 1: Ask for the title first, outside any transaction, because the call can take seconds
    title = await short_title(question, headline, invoke=invoke or default_invoke())
    if title == question[:200]:
        return False
    # Step 2: Store it only over the question it replaces, so a rename made meanwhile wins
    async with async_session() as db:
        changed = await TeamsConversationRepository(db).try_set_title(
            customer_code, conversation_id, was=question[:200], title=title)
    if changed and after is not None:
        await after()
    return changed
