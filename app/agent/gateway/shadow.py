"""Shadow mode: the classifier scores a question beside the answer and only records.

With the mode `on` the same classifier is asked before the answer and its result is used
(`app/agent/gateway/routing.py`). With the mode `shadow` every admitted question is scored while today's recipe answers it. The
result is one trace event: what the classifier would have decided, or why it failed. Nothing
here can change or delay an answer beyond the classifier's own time limit, and nothing raises:
shadow mode exists to measure the classifier before it is trusted.

The classifier's model comes through the router like any other: its route is the task
`ask.classify` at tier `small`, the tenant's provider rules apply, and each call is recorded on
the run's trace under its own purpose.
"""

from __future__ import annotations

import json
import logging
from dataclasses import replace
from typing import Any, Sequence

from app.agent.contracts import AgentRequest, ExecutionContext, RunSettings
from app.agent.gateway.routes import candidates_for
from app.agent.intent.classifier import INSTRUCTIONS_VERSION, QuestionClassifier, SubjectOption
from app.agent.intent.decision import IntentResult, Thresholds, decide
from app.agent.intent.scores import ClassifierFailure, ClassifierScores
from app.agent.router.policy import ModelNeeds, ModelPolicy
from app.agent.router.router import ModelRouter
from app.agent.runtime.grounded import make_model
from app.agent.runtime.trace import RunTrace

logger = logging.getLogger(__name__)

SETTING = "AGENT_CLASSIFIER_MODE"
OFF, SHADOW, ON = "off", "shadow", "on"
MODES = (OFF, SHADOW, ON)
TASK, TIER = "ask.classify", "small"
INTENT, CLASSIFIER_FAILED, NO_MODEL = "intent", "classifier_failed", "no_model"
#: the classifier fills in a form, so its model must call tools; its prompt is small
NEEDS = ModelPolicy(needs=ModelNeeds(tools=True, context_tokens=4000), gate="primary")


def classifier_mode_of(raw: str) -> str:
    """The mode the setting names, refused with the setting's name when unknown.

    >>> classifier_mode_of(" Shadow "), classifier_mode_of("")
    ('shadow', 'off')
    """
    mode = (raw or OFF).strip().lower()
    if mode not in MODES:
        raise ValueError(f"{SETTING} must be one of {list(MODES)}, not {raw!r}")
    return mode


def classifier_candidates(run_settings: RunSettings) -> tuple[str, ...]:
    """The models the classifier may use, in order: its route, else the gate's or the run's own.

    (a route for ask.classify at small) -> that tier's models, then each stronger tier's ;
    (no route, a gate model) -> (gate model, primary, fallbacks) ; (neither) -> (primary, ...)
    """
    model = run_settings.model
    own = tuple(dict.fromkeys(m for m in (model.gate_model, model.name, *model.fallback_models) if m))
    return candidates_for(run_settings.routes, TASK, TIER, default=own)


class ShadowClassifier:
    """Scores one question and returns the trace event; one per process, like the router."""

    def __init__(self, router: ModelRouter, thresholds: Thresholds | None = None):
        self._router = router
        self._thresholds = thresholds or Thresholds()

    async def observe(
        self,
        context: ExecutionContext,
        request: AgentRequest,
        run_settings: RunSettings,
        trace: RunTrace,
        subjects: Sequence[SubjectOption] = (),
    ) -> tuple[str, str]:
        """The event to record for this question: ("intent", the decision as JSON) or
        ("classifier_failed", the reason). Never raises.

        (a filled-in form) -> ("intent", '{"scope": "in_scope", "work": "lookup", ...}') ;
        (prose instead of the form) -> ("classifier_failed", "schema") ;
        (no model the tenant allows) -> ("classifier_failed", "no_model")
        """
        _, kind, detail = await self.classify(
            context, request, run_settings, trace, subjects=subjects, mode=SHADOW
        )
        return kind, detail

    async def classify(
        self,
        context: ExecutionContext,
        request: AgentRequest,
        run_settings: RunSettings,
        trace: RunTrace,
        *,
        subjects: Sequence[SubjectOption] = (),
        mode: str,
    ) -> tuple[IntentResult | None, str, str]:
        """What the message is, with the event to record: the result (None when the classifier
        failed), the event's kind and its detail. Never raises.

        (a filled-in form) -> (IntentResult, "intent", the decision as JSON) ;
        (prose, a timeout, no allowed model) -> (None, "classifier_failed", the reason)
        """
        try:
            # Step 1: Pick the classifier's model under the tenant's rules, so that shadow
            # mode can never send a question to a provider the customer did not allow.
            name = self._router.pick(
                NEEDS, context.model, context.resilience,
                candidates=classifier_candidates(run_settings), rules=context.provider_rules,
            ).model
        except ValueError:
            return None, CLASSIFIER_FAILED, NO_MODEL
        model = self._router.guarded(
            make_model(replace(context.model, name=name)), name,
            timeout_seconds=context.budgets.call_timeout_seconds, resilience=context.resilience,
            on_call=lambda **call: trace.record_model_call(**call, purpose=TASK),
        )
        try:
            # Step 2: Offer the earlier subjects of the conversation, so that shadow mode
            # also measures which one a follow-up refers to, and the published business words
            # the channel put on the request, so a newly published metric is known by name.
            scores = await QuestionClassifier(model).score(
                request.text, subjects=subjects, glossary=request.glossary,
                timeout_seconds=run_settings.classifier_timeout_seconds,
            )
        except ClassifierFailure as failure:
            return None, CLASSIFIER_FAILED, failure.reason
        except Exception:  # noqa: BLE001 - a classifier fault must never surface as a crash
            logger.exception("agent.shadow_classifier_failed trace_id=%s", context.trace_id)
            return None, CLASSIFIER_FAILED, "error"
        # Step 3: Decide with the numbers tuned for the model that scored, because a 0.8 from
        # one model does not mean a 0.8 from another. A model without its own set is untuned.
        thresholds = run_settings.classifier_thresholds.get(name) or self._thresholds
        # Step 4: A command the rule layer allowed makes the work an action whatever the
        # model scored; the model's scores still decide the subject and what is read.
        # The person's own words decide whether they named something new (chunk 403), never
        # the text with the backend's notes added.
        intent = decide(
            scores, thresholds, work_override="action" if request.command_tool else None,
            question=request.asked_text or request.text, subjects=subjects,
        )
        decision = self._decision(intent, scores, name, mode)
        return intent, INTENT, json.dumps(decision, sort_keys=True)

    def _decision(
        self, intent: IntentResult, scores: ClassifierScores, model_name: str, mode: str
    ) -> dict[str, Any]:
        """What the classifier would have decided, with the versions needed to judge it later.

        (lookup 0.82 on analytics) -> {"scope": "in_scope", "work": "lookup", "capabilities":
        ["analytics"], "focus": "standalone", "mode": "shadow", "scores": {...}, ...}
        """
        return {
            "mode": mode,
            "scope": intent.scope,
            "work": intent.work,
            "capabilities": sorted(intent.capabilities),
            "focus": intent.focus,
            # the rule that overruled the model's subject, so a trace explains a card (chunk 406)
            "focus_rule": intent.focus_rule,
            "needs_clarification": intent.needs_clarification,
            "is_unsupported_candidate": intent.is_unsupported_candidate,
            "classifier_model": model_name,
            "thresholds_version": intent.thresholds_version,
            "instructions_version": INSTRUCTIONS_VERSION,
            "scores": {
                "scope": dict(scores.scope), "work": dict(scores.work),
                "capabilities": dict(scores.capabilities), "focus": dict(scores.focus),
                "has_reference": scores.has_reference, "unsupported": scores.unsupported,
            },
        }
