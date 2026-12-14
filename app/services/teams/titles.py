"""A conversation's short title, written once after its first answer (chunk 330).

The Ask page lists conversations by a short name, such as "Products short today", rather than the
raw first question (edge step 142, SPEC section 3). One small model call writes it; a failed, slow or
rambling reply keeps a tidied form of the question. The model call itself is the channel's
(app/teams_question_steps.py title_model_call), because only channels may import the agent package. `retitle_conversation` stores it in the
conversation's existing `title` column and mirrors the person's history again; a title changed
since (a later rename) is never overwritten. Used by app/teams_question_steps.py.
"""

from __future__ import annotations

import asyncio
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


class TitleSlots:
    """How many title calls may reach the model at once, and how long one waits for its turn.

    A counter rather than an `asyncio.Semaphore`, as in `app/agent/router/health.py`: a semaphore
    binds to the first event loop that waits on it, and the tests run one loop each; the loop is
    single-threaded, so a counter changed between awaits is race-free.
    """

    def __init__(self, *, limit: int = 1, max_wait_seconds: float = 30.0, poll_seconds: float = 0.25):
        self.limit, self.max_wait_seconds, self.poll_seconds = limit, max_wait_seconds, poll_seconds
        self.running = 0

    async def try_take(self) -> bool:
        """Wait for a free slot and take it; False when none came free in time.

        (no title running) -> True at once ; (one running for longer than the wait) -> False
        """
        waited = 0.0
        while self.running >= self.limit:
            if waited >= self.max_wait_seconds:
                return False
            await asyncio.sleep(self.poll_seconds)
            waited += self.poll_seconds
        self.running += 1
        return True

    def release(self) -> None:
        self.running = max(0, self.running - 1)


#: Chunk 331: title calls reach the model one at a time, so a burst of new conversations adds one
#: small call beside the answers, not one per conversation.
TITLE_SLOTS = TitleSlots()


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
                      timeout_seconds: float = TITLE_TIMEOUT_SECONDS,
                      slots: TitleSlots | None = None) -> str:
    """The conversation's short title from one model call; the question's own form on any failure.

    (question "whcih products were short today", model says "Products short today") -> that ;
    (model fails, or no title slot came free in time) -> question tidied
    """
    slots = slots or TITLE_SLOTS
    # Step 1: Wait for the one title slot, so a burst never sends many title calls to the model
    # beside the calls that answer questions; a long wait keeps the question as the title
    if not await slots.try_take():
        logger.info("titles.fallback reason=busy")
        return fallback_title(question)
    # Step 2: One bounded call; the slot is freed however it ends
    try:
        reply = await asyncio.wait_for(invoke(title_prompt(question, headline)), timeout=timeout_seconds)
    except Exception as error:  # a title is a nicety: any failure keeps the question
        logger.info("titles.fallback reason=%s", type(error).__name__)
        return fallback_title(question)
    finally:
        slots.release()
    return clean_title(reply, question)


async def retitle_conversation(customer_code: str, conversation_id: str, *, question: str,
                               headline: str, invoke: Invoke,
                               after: Callable[[], Awaitable[None]] | None = None) -> bool:
    """Give a new conversation its short title once, then let `after` mirror the history again.

    (new conversation titled by its question) -> True, title "Products short today" ; (renamed since) -> False
    """
    from app.config.database import async_session
    from app.persistence.repositories.teams_repository import TeamsConversationRepository

    # Step 1: Ask for the title first, outside any transaction, because the call can take seconds
    title = await short_title(question, headline, invoke=invoke)
    if title == question[:200]:
        return False
    # Step 2: Store it only over the question it replaces, so a rename made meanwhile wins
    async with async_session() as db:
        changed = await TeamsConversationRepository(db).try_set_title(
            customer_code, conversation_id, was=question[:200], title=title)
    if changed and after is not None:
        await after()
    return changed
