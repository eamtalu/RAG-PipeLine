"""Chunk 387: the mixed-topic follow-up, end to end (an acceptance test for routing).

Sam, with Brighton selected, asks about short releases, then about a handheld request, then
about a route. Then: "Back to the short releases. What about yesterday?". The run must carry
the short-releases subject and Brighton, leave the two unrelated turns out, and fetch
yesterday's figures again with a real tool call.

Everything is real except the two models: the gateway, the run plan, the tool registry and its
tools on planted data, the Postgres subject store. The classifier and the answer model are
scripted, so the test says exactly what each was sent.
"""

import json

from langchain_core.messages import AIMessage
from sqlalchemy import delete

from app.agent.gateway import run_request
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.profiles import load_profile
from app.agent.router.router import ModelRouter
from app.agent.runtime.grounded import GroundedAgent
from app.config.database import async_session
from app.persistence.models.agent_focus_subject import AgentFocusSubject
from app.services.agent_subjects.store import PostgresSubjectStore
from tests.agent_helpers import request_for, tool_registry
from tests.golden import plant
from tests.test_agent_classifier_chunk373 import CapturingModel
from tests.test_agent_intent_chunk373 import _raw
from tests.test_agent_intent_shadow_chunk373 import SMALL, _settings, clean  # noqa: F401
from tests.test_agent_mode_on_chunk385 import ROUTES
from tests.test_agent_model_router_chunk167 import _factory

CC = "test_mixed_topic_387"
CONVERSATION = "conv-brighton"
SHORTS = {"where": ["shortfall<0"], "group_by": ["item_number"], "day": "2026-09-18"}


def _tool(name: str, args: dict) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"id": f"c-{name}", "name": name, "args": args}])


def _classifier(**scores) -> CapturingModel:
    call = {"id": "c1", "name": "record_scores", "args": _raw(**scores)}
    return CapturingModel(script=[AIMessage(content="", tool_calls=[call])], seen=[],
                          messages=[], bound=[])


async def _turn(monkeypatch, n: int, question: str, answer_script: list, *, prior_turns=(),
                **scores):
    """One turn through the gateway with the mode on; returns the result and both models.
    `prior_turns` are the conversation's earlier messages, as the Teams channel hands them in."""
    classifier = _classifier(**scores)
    answer = CapturingModel(script=answer_script, seen=[], messages=[], bound=[])
    _factory(monkeypatch, {SMALL: classifier})
    runtime = GroundedAgent(CC, profile=load_profile("analytics"), registry=tool_registry(),
                            model=answer)
    result = await run_request(
        request_for(CC, question, request_id=f"turn{n}aaa-request", conversation_id=CONVERSATION,
                    site_id="BRI", asked_text=question),
        runtime=runtime, prior_turns=prior_turns,
        run_settings=_settings(mode="on", routes=ROUTES),
        classifier=ShadowClassifier(ModelRouter()),
        subject_store=PostgresSubjectStore(async_session))
    return result, classifier, answer


async def _wipe_subjects():
    async with async_session() as db:
        await db.execute(delete(AgentFocusSubject).where(AgentFocusSubject.customer_code == CC))
        await db.commit()


def _sent(model: CapturingModel) -> str:
    return "\n".join(str(message.content) for message in model.messages)


def _standalone(shortlist: tuple[str, ...], **over) -> dict:
    focus = {**dict.fromkeys(shortlist, 0.02), "standalone": 1 - 0.02 * len(shortlist)}
    return {"focus": focus, "has_reference": 0.05, **over}


async def test_back_to_the_short_releases_what_about_yesterday(monkeypatch):
    await plant.plant_analytics(CC, week=True)
    await _wipe_subjects()
    try:
        # the conversation as the channel keeps it: every question and every answer, in words
        history: list[dict] = []

        async def turn(n, question, script, **scores):
            result, classifier, answer = await _turn(
                monkeypatch, n, question, script, prior_turns=tuple(history), **scores)
            history.extend([{"role": "user", "content": question},
                            {"role": "assistant", "content": result.answer}])
            return result, classifier, answer

        # ── turn 1: short releases today ────────────────────────────────────
        first, _, _ = await turn(
            1, "which items were short today?",
            [_tool("aggregate_releases", SHORTS),
             AIMessage(content="Two items were short: 100230 and 104568.")],
            **_standalone(()))
        assert first.answer.startswith("Two items were short")
        # ── turn 2: a handheld request, an unrelated topic ──────────────────
        await turn(
            2, "did request 5581590 go through?",
            [_tool("search_transactions", {"reqid": "5581590"}),
             AIMessage(content="Request 5581590 was not found.")],
            **_standalone(("sturn1aaa",),
                          capabilities={"analytics": 0.05, "logs": 0.95, "tasks": 0.02}))
        # ── turn 3: a route, another unrelated topic ────────────────────────
        await turn(
            3, "was route 14 late?",
            [_tool("at_risk_vans", {"route": "14", "day": "2026-09-18"}),
             AIMessage(content="No late van was recorded for route 14.")],
            **_standalone(("sturn1aaa", "sturn2aaa")))
        assert len(history) == 6  # three questions and three answers are handed in on turn 4

        # ── turn 4: back to the first subject ───────────────────────────────
        yesterday = {**SHORTS, "day": "2026-09-17"}
        fourth, classifier, answer = await turn(
            4, "Back to the short releases. What about yesterday?",
            [_tool("aggregate_releases", yesterday),
             AIMessage(content="No item was short on 17 September.")],
            focus={"sturn1aaa": 0.9, "sturn2aaa": 0.03, "sturn3aaa": 0.03, "standalone": 0.04},
            has_reference=0.95)

        # the classifier was offered the three earlier subjects, as fields
        offered = _sent(classifier)
        assert all(subject in offered for subject in ("sturn1aaa", "sturn2aaa", "sturn3aaa"))

        # Neither model was sent a raw earlier turn, although all six were handed to the gateway:
        # not an earlier question in the person's words, and not an earlier answer.
        raw_earlier = ("which items were short today?", "did request 5581590 go through?",
                       "was route 14 late?", "Two items were short", "100230 and 104568",
                       "was not found", "No late van")
        for model_name, text in (("classifier", offered), ("answer model", _sent(answer))):
            for raw in raw_earlier:
                assert raw not in text, f"the {model_name} was sent {raw!r}"

        # the answer model was sent the question and the one chosen subject, with its site
        sent = _sent(answer)
        assert "What about yesterday?" in sent
        assert "where=shortfall<0" in sent and "site=BRI" in sent
        # ... and nothing of the two unrelated subjects either
        for unrelated in ("5581590", "route=14", "route 14"):
            assert unrelated not in sent, unrelated

        # yesterday's figures were fetched again by a real tool call
        (call,) = [c for c in fourth.trace.tool_calls if c["name"] == "aggregate_releases"]
        assert call["ok"] and call["args"]["day"] == "2026-09-17"
        assert fourth.answer.startswith("No item was short on 17 September")
        (event,) = [e for e in fourth.trace.events if e["kind"] == "intent"]
        assert json.loads(event["detail"])["focus"] == "sturn1aaa"
    finally:
        await _wipe_subjects()
        await plant.wipe_analytics(CC)


async def test_the_same_turns_with_routing_off_do_send_the_earlier_messages(monkeypatch):
    """The control: the check above means something only if the earlier turns would be sent
    without routing. With the mode off they are, exactly as today."""
    await plant.plant_analytics(CC, week=True)
    try:
        answer = CapturingModel(script=[AIMessage(content="No item was short.")], seen=[],
                                messages=[], bound=[])
        runtime = GroundedAgent(CC, profile=load_profile("analytics"), registry=tool_registry(),
                                model=answer)
        earlier = ({"role": "user", "content": "was route 14 late?"},
                   {"role": "assistant", "content": "No late van was recorded for route 14."})
        await run_request(request_for(CC, "and yesterday?"), runtime=runtime, prior_turns=earlier,
                          run_settings=_settings(mode="off"))
        assert "was route 14 late?" in _sent(answer)
    finally:
        await plant.wipe_analytics(CC)

