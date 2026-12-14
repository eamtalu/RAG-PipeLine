"""Chunk 331 (review, 14 Dec 2026): title calls run one at a time.

The short title (chunk 330) is a background model call made after a conversation's first answer.
It is outside the router's bulkhead and the consumer's slots, so a burst of new conversations
would send that many extra calls to the model at once, beside the calls that answer questions.
Now a title call waits for the one title slot, for a bounded time, then falls back to the tidied
question; a question never waits for a title.
"""

import asyncio

import pytest

from app.services.teams import titles


@pytest.mark.asyncio
async def test_a_burst_of_titles_reaches_the_model_one_at_a_time():
    slots = titles.TitleSlots(limit=1, max_wait_seconds=5.0, poll_seconds=0.01)
    running, most = 0, 0

    async def invoke(prompt: str) -> str:
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.05)
        running -= 1
        return "Products short today"

    got = await asyncio.gather(
        *(titles.short_title(f"question {i}?", "8 short.", invoke=invoke, slots=slots) for i in range(4))
    )
    assert most == 1
    assert got == ["Products short today"] * 4


@pytest.mark.asyncio
async def test_a_title_that_waits_too_long_keeps_the_question():
    slots = titles.TitleSlots(limit=1, max_wait_seconds=0.05, poll_seconds=0.01)
    calls = []

    async def slow(prompt: str) -> str:
        calls.append(prompt)
        await asyncio.sleep(0.3)
        return "Slow title"

    first, second = await asyncio.gather(
        titles.short_title("which products were short today?", "x", invoke=slow, slots=slots),
        titles.short_title("how many picks today?", "x", invoke=slow, slots=slots),
    )
    assert first == "Slow title"
    assert second == "How many picks today"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_the_slot_is_freed_when_the_model_fails():
    slots = titles.TitleSlots(limit=1, max_wait_seconds=1.0, poll_seconds=0.01)

    async def broken(prompt: str) -> str:
        raise RuntimeError("model down")

    assert await titles.short_title("picks today?", "x", invoke=broken, slots=slots) == "Picks today"
    assert slots.running == 0
