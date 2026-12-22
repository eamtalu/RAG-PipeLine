"""The clarification card: an open choice the person answers with one press.

When a follow-up fits two earlier subjects equally, the gateway replies with a card that has
one button per subject, and saves the open choice behind the `ChoiceStore` port: the question,
what was already decided about it, and the subjects on offer. The channel claims the choice
when a button is pressed (once, by the same person, in the same view) and hands it back as
`AgentRequest.resumed_choice`; the gateway then continues the same question with that subject.

The saved decision holds the kind of work and the tool groups only. It holds no answer, no
figure and no subject fields: on resume the subject is read again under today's access.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any, Mapping

from app.agent.context.shortlist import Shortlist
from app.agent.contracts import AgentRequest, ExecutionContext
from app.agent.gateway import replies
from app.agent.gateway.ports import ChoiceStore
from app.agent.intent.scores import STANDALONE
from app.agent.intent.decision import IN_SCOPE, IntentResult

logger = logging.getLogger(__name__)

#: the command a button on the card sends back; the channel knows this kind
RESUME_COMMAND = "ask_focus"
#: how long a card can be answered; after that the person simply asks again
OPEN_FOR = timedelta(minutes=30)
MAX_LABEL = 200


def decision_of(intent: IntentResult, *, command_tool: str | None) -> dict[str, Any]:
    """What was already decided about a question, to be reused when its card is answered.

    (analysis needing logs, focus still unclear) -> {"work": "analysis", "capabilities":
    ["logs"], "command_tool": None}
    """
    return {"work": intent.work, "capabilities": sorted(intent.capabilities),
            "command_tool": command_tool}


def intent_from(decision: Mapping[str, Any], subject_id: str) -> IntentResult:
    """The saved decision with the subject the person chose: nothing is left unclear.

    ({"work": "lookup", "capabilities": ["analytics"], "command_tool": None}, "s1") ->
    IntentResult(in_scope, lookup, {analytics}, focus "s1")
    """
    return IntentResult(
        scope=IN_SCOPE, work=decision["work"], capabilities=frozenset(decision["capabilities"]),
        focus=subject_id, work_override="action" if decision.get("command_tool") else None,
    )


async def open_choice(
    store: ChoiceStore | None, context: ExecutionContext, request: AgentRequest,
    intent: IntentResult, listed: Shortlist, question: str,
) -> dict[str, Any] | None:
    """Save the open choice and return its card, or None when the reply stays plain words.

    (two subjects on offer, a conversation, a store) -> a choice block with two buttons ;
    (no conversation, no store, nothing to offer, or the store fails) -> None
    """
    # the same labels, in the same order, as the question's own lines (chunk 406)
    labels = listed.labels(intent.clarify_options, context.started_at)
    offered = list(labels)
    if store is None or not request.conversation_id or not offered:
        return None
    choice_id = uuid.uuid4().hex
    row = {
        "choice_id": choice_id, "tenant": context.tenant,
        "conversation_id": request.conversation_id, "partition": request.memory_partition,
        "user_id": context.principal.object_id, "site_id": request.site_id,
        "question": question, "subject_ids": [*offered, STANDALONE],
        "decision": decision_of(intent, command_tool=request.command_tool),
        "created_at": context.started_at, "expires_at": context.started_at + OPEN_FOR,
    }
    try:
        # The store notes the data space, company and site from the trusted scope, so that a
        # press in another view, or after access changed, finds nothing to claim.
        await store.open(row, data_scope=request.data_scope)
    except Exception:  # noqa: BLE001 - a card is a convenience; the question in words still goes out
        logger.exception("agent.choice_open_failed trace_id=%s", context.trace_id)
        return None
    return {
        "type": "choice", "question": replies.WHICH_ONE, "allow_typed": True,
        "options": [
            {"id": subject_id, "label": label[:MAX_LABEL], "detail": "",
             "suggested": False,
             "command": {"kind": RESUME_COMMAND,
                         "payload": {"choice_id": choice_id, "subject_id": subject_id}}}
            for subject_id, label in labels.items()
        ] + [
            # the way out of a card: the question is about something new (chunk 404)
            {"id": STANDALONE, "label": replies.NEW_QUESTION, "detail": "", "suggested": False,
             "command": {"kind": RESUME_COMMAND,
                         "payload": {"choice_id": choice_id, "subject_id": STANDALONE}}},
        ],
    }


async def close_open(store: ChoiceStore | None, request: AgentRequest) -> None:
    """Close whatever card is still open in this conversation: a new message is the answer
    to it or a change of subject, and either way the old buttons must stop working.

    (a conversation with an open card) -> it can no longer be claimed ; (no store) -> nothing
    """
    if store is None or not request.conversation_id:
        return
    try:
        await store.close_open(tenant=request.tenant, conversation_id=request.conversation_id,
                               partition=request.memory_partition)
    except Exception:  # noqa: BLE001 - an old card that stays open is stopped by its own expiry
        logger.exception("agent.choice_close_failed request_id=%s", request.request_id)
