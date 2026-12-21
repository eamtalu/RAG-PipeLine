"""What one run did, collected as it runs and finished into the record that is stored (step 14).

`RunTrace` is the mutable collector a run owns: every tool call as the executor ran it, every
guard verdict, every model call's usage. `finish` turns it into the frozen `TraceRecord`, and
that is the one redaction step before persistence: secrets replaced in the question, the answer,
the arguments and the results; a result capped; the arguments of a sensitive tool replaced by a
hash. Finishing twice gives an equal record, and redacting a finished record changes nothing.
"""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Mapping

from app.agent.contracts import AgentRequest, AgentResult, ExecutionContext, TraceRecord
from app.agent.profiles.version import code_version
from app.services.notifications.redact import redact_secrets, redact_value

RESULT_CAP = 2000
CAP_MARKER = "...[cut]"

#: What a tool's runner wants kept beside its call (the tables it read), set per call by the
#: executor and written by the runner; None outside a call, so a note is then dropped.
_call_notes: ContextVar[dict | None] = ContextVar("agent_call_notes", default=None)


@contextmanager
def collecting_call_notes() -> Iterator[dict]:
    """The notes one tool call leaves, collected while the block runs.

    with collecting_call_notes() as notes: ... note_call(tables=["advisories"]) ->
    notes == {"tables": ["advisories"]}
    """
    notes: dict = {}
    token = _call_notes.set(notes)
    try:
        yield notes
    finally:
        _call_notes.reset(token)


def note_call(**facts: Any) -> None:
    """Keep these facts beside the tool call now running; outside a call nothing is kept.

    note_call(tables=["advisories"], closed=[]) -> the call's trace entry gains them under "data"
    """
    notes = _call_notes.get()
    if notes is not None:
        notes.update(facts)


#: the token counts kept per call; `input_tokens` is the total and includes both cache counts
TOKEN_KEYS = ("input_tokens", "output_tokens", "cached_tokens", "cache_write_tokens")
#: where a provider reports a cache write per lifetime instead of as one number
_WRITES_BY_LIFETIME = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")


def cache_tokens_of(usage: Mapping[str, Any] | None) -> tuple[int, int]:
    """The input tokens a call read from the provider's prompt cache and wrote to it.

    >>> cache_tokens_of({"input_token_details": {"cache_read": 100, "cache_creation": 0}})
    (100, 0)
    >>> cache_tokens_of({"input_token_details": {"ephemeral_5m_input_tokens": 60,
    ...                                          "ephemeral_1h_input_tokens": 20}})
    (0, 80)
    >>> cache_tokens_of(None)
    (0, 0)
    """
    details = (usage or {}).get("input_token_details") or {}
    # one total when the provider gives it, else the per-lifetime counts: never both, because
    # a provider that reports both reports the same tokens twice
    written = int(details.get("cache_creation") or 0) or sum(
        int(details.get(key) or 0) for key in _WRITES_BY_LIFETIME
    )
    return int(details.get("cache_read") or 0), written


@dataclass
class RunTrace:
    """The collector for one run; the runtime, the executor and the pipeline write into it."""

    tool_calls: list[dict] = field(default_factory=list)
    guards: list[dict] = field(default_factory=list)
    model_calls_made: list[dict] = field(default_factory=list)  # one per call, by the guard
    #: a tool that proposes or makes a change was called in this run (chunk 398): a provider
    #: failure or a failed check after that must not run the tool loop a second time
    has_proposed_write: bool = False
    steps: list[dict] = field(default_factory=list)  # the model's own text between tool calls
    events: list[dict] = field(default_factory=list)  # loop rescue, retry: what the log file had
    finished_at: datetime | None = None  # fixed by the first finish, so a repeat is equal
    #: The collector's own start, so every call can say where in the run it happened (chunk 222).
    _clock_start: float = field(default_factory=time.monotonic, compare=False, repr=False)
    #: Told of every event as it is recorded ("tool", "model_call", "guard" with a small dict),
    #: for a channel that shows progress (step 6); never affects the record, never raises out.
    listener: Callable[[str, dict], None] | None = field(default=None, compare=False, repr=False)

    def _at_ms(self, lasted_ms: int = 0) -> int:
        """Milliseconds into the run at which something began, given how long it lasted.

        (recorded 500 ms in, lasted 120) -> 380 ; never negative
        """
        return max(0, int((time.monotonic() - self._clock_start) * 1000) - int(lasted_ms))

    def _emit(self, kind: str, data: dict) -> None:
        if self.listener is None:
            return
        try:
            self.listener(kind, data)
        except Exception:  # noqa: BLE001 - a progress listener must never break the run
            pass

    def record_tool(
        self,
        *,
        namespace: str,
        name: str,
        args: Mapping[str, Any],
        result: str,
        ms: int,
        ok: bool,
        sensitive_args: bool = False,
        notes: Mapping[str, Any] | None = None,
        is_write: bool = False,
    ) -> None:
        # A write tool that ran, whatever it returned, may have proposed or changed something;
        # the run is then never started again (see `has_proposed_write`).
        self.has_proposed_write = self.has_proposed_write or is_write
        self.tool_calls.append(
            {
                "namespace": namespace,
                "name": name,
                "args": dict(args),
                "result": result,
                "ms": int(ms),
                "ok": bool(ok),
                "sensitive_args": sensitive_args,
                "notes": dict(notes) if notes else None,
                "at_ms": self._at_ms(ms),
            }
        )
        self._emit("tool", {"namespace": namespace, "name": name, "ok": bool(ok)})

    def record_guard(
        self, *, name: str, stage: str, verdict: str, ms: int, detail: str | None = None
    ) -> None:
        self.guards.append(
            {"name": name, "stage": stage, "verdict": verdict, "detail": detail, "ms": int(ms)}
        )
        self._emit("guard", {"name": name, "stage": stage, "verdict": verdict})

    def record_step(self, text: str) -> None:
        """The model's own words before a tool call, in order, so its choice can be read later.

        ("I will list the releases first.") -> steps gains {"round": 1, "text": "I will ..."}
        """
        if text and text.strip():
            self.steps.append({"round": len(self.steps) + 1, "text": text.strip()})

    def record_event(self, kind: str, detail: str | None = None) -> None:
        """Something the loop did that is not a call: a rescued loop, a retry and its reason.

        ("retry", "ungrounded") -> events gains {"kind": "retry", "detail": "ungrounded"}
        """
        self.events.append({"kind": kind, "detail": detail, "at_ms": self._at_ms()})
        self._emit("event", {"kind": kind})

    def record_model_call(
        self,
        *,
        provider: str,
        model: str,
        ms: int,
        ok: bool,
        usage: Mapping[str, Any] | None,
        purpose: str | None = None,
    ) -> None:
        """One provider call as the guard ran it, with the tokens the provider reported.
        `purpose` says what the call was for when it is not the run's own task (chunk 373).

        (provider="ollama", model="ollama:x", ms=120, ok=True, usage={"input_tokens": 10,
        "output_tokens": 3, "input_token_details": {"cache_read": 4}}) -> one record
        """
        usage = usage or {}
        cache_read, cache_write = cache_tokens_of(usage)
        self.model_calls_made.append(
            {
                "round": len(self.model_calls_made) + 1,
                "provider": provider,
                "model": model,
                "ms": int(ms),
                "ok": bool(ok),
                "input_tokens": int(usage.get("input_tokens") or 0),
                "output_tokens": int(usage.get("output_tokens") or 0),
                "cached_tokens": cache_read,
                "cache_write_tokens": cache_write,
                "at_ms": self._at_ms(ms),
                **({"purpose": purpose} if purpose else {}),
            }
        )
        self._emit("model_call", {"provider": provider, "model": model, "ok": bool(ok)})

    @property
    def usage(self) -> dict[str, Any] | None:
        """The run's model usage summed, with one row per provider and model, or None.

        >>> RunTrace().usage is None
        True
        """
        if not self.model_calls_made:
            return None
        by_model: dict[tuple[str, str], dict[str, Any]] = {}
        for call in self.model_calls_made:
            row = by_model.setdefault(
                (call["provider"], call["model"]),
                {
                    "provider": call["provider"],
                    "model": call["model"],
                    "calls": 0,
                    "failed_calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cached_tokens": 0,
                    "cache_write_tokens": 0,
                    "latency_ms": 0,
                },
            )
            row["calls"] += 1
            row["failed_calls"] += 0 if call["ok"] else 1
            for key in TOKEN_KEYS:
                row[key] += call[key]
            row["latency_ms"] += call["ms"]
        rows = list(by_model.values())
        return {
            "model_calls": len(self.model_calls_made),
            "input_tokens": sum(r["input_tokens"] for r in rows),
            "output_tokens": sum(r["output_tokens"] for r in rows),
            "cached_tokens": sum(r["cached_tokens"] for r in rows),
            "cache_write_tokens": sum(r["cache_write_tokens"] for r in rows),
            "by_model": rows,
        }

    def calls_by_purpose(self, default: str) -> list[dict[str, Any]]:
        """The run's calls summed per provider, model and purpose; a call that names no
        purpose counts under the run's own (`default`).

        (2 calls on "ollama:x", 1 of them marked "ask.classify", default "ask.answer") ->
        two rows, one per purpose ; (no calls) -> []
        """
        rows: dict[tuple[str, str, str], dict[str, Any]] = {}
        for call in self.model_calls_made:
            purpose = call.get("purpose") or default
            row = rows.setdefault(
                (call["provider"], call["model"], purpose),
                {"provider": call["provider"], "model": call["model"], "purpose": purpose,
                 "calls": 0, "failed_calls": 0, "input_tokens": 0, "output_tokens": 0,
                 "cached_tokens": 0, "cache_write_tokens": 0},
            )
            row["calls"] += 1
            row["failed_calls"] += 0 if call["ok"] else 1
            for key in TOKEN_KEYS:
                row[key] += call[key]
        return list(rows.values())

    def finish(
        self,
        context: ExecutionContext,
        request: AgentRequest,
        result: AgentResult,
        *,
        finished_at: datetime | None = None,
    ) -> TraceRecord:
        """The stored record of this run: redacted and capped, from the context and the result.

        (context, request, result with 1 tool call) -> TraceRecord(status="ok", 1 tool call) ;
        called twice -> two equal records
        """
        # The run finishes once: the first call fixes the moment, so a second record is equal.
        self.finished_at = self.finished_at or finished_at or datetime.now(timezone.utc)
        return _record(
            context,
            request,
            status=result.status,
            stop_reason=result.stop_reason,
            declined=result.declined,
            model=result.model,
            profile_version=result.profile_version,
            code_version=result.code_version,
            iterations=result.iterations,
            retries=result.retries,
            answer=result.answer,
            withheld_figures=result.withheld_figures,
            guards=self.guards,
            tool_calls=self.tool_calls,
            usage=self.usage,
            error=None,
            finished_at=self.finished_at,
            model_calls=self.model_calls_made,
            steps=self.steps,
            events=self.events,
        )


def error_record(
    context: ExecutionContext,
    request: AgentRequest,
    error: BaseException,
    trace: RunTrace | None = None,
) -> TraceRecord:
    """The record of a run that raised before it could answer, with what it did until then.

    (context, request, RuntimeError("down")) -> TraceRecord(status="error",
    error="RuntimeError: down") ; with a trace -> its tool calls, verdicts and usage kept
    """
    trace = trace or RunTrace()
    return _record(
        context,
        request,
        status="error",
        stop_reason="error",
        declined=None,
        model=context.model.name,
        profile_version="",
        code_version=code_version(),
        iterations=len(trace.tool_calls),
        retries=0,
        answer="",
        withheld_figures=(),
        guards=trace.guards,
        tool_calls=trace.tool_calls,
        usage=trace.usage,
        error=f"{type(error).__name__}: {str(error)[:500]}",
        finished_at=None,
        model_calls=trace.model_calls_made,
        steps=trace.steps,
        events=trace.events,
    )


def _record(
    context: ExecutionContext,
    request: AgentRequest,
    *,
    status: str,
    stop_reason: str,
    declined: str | None,
    model: str,
    profile_version: str,
    code_version: str,
    iterations: int,
    retries: int,
    answer: str,
    withheld_figures: tuple[str, ...],
    guards: list[dict],
    tool_calls: list[dict],
    usage: dict[str, int] | None,
    error: str | None,
    finished_at: datetime | None,
    model_calls: list[dict] | None = None,
    steps: list[dict] | None = None,
    events: list[dict] | None = None,
) -> TraceRecord:
    # Step 1: Fix the end of the run now, so that the duration covers everything up to the
    # record and two records of one run differ only by the clock.
    finished = finished_at or datetime.now(timezone.utc)
    duration_ms = max(0, int((finished - context.started_at).total_seconds() * 1000))
    # Step 2: Redact and cap here and nowhere else, because this is the one path to the store
    # and a secret that reaches a row is a secret in every backup of it.
    return TraceRecord(
        trace_id=context.trace_id,
        request_id=context.request_id,
        tenant=context.tenant,
        principal_id=context.principal.object_id,
        principal_kind=context.principal.kind,
        profile=context.profile,
        profile_version=profile_version,
        code_version=code_version,
        model=model,
        conversation_id=context.conversation_id,
        conversation_type=context.conversation_type,
        status=status,
        stop_reason=stop_reason,
        declined=declined,
        started_at=context.started_at,
        finished_at=finished,
        duration_ms=duration_ms,
        iterations=iterations,
        retries=retries,
        question=redact_secrets(request.text) or "",
        answer=redact_secrets(answer) or "",
        guards=tuple(dict(g) for g in guards),
        tool_calls=tuple(_stored_call(c) for c in tool_calls),
        withheld_figures=tuple(withheld_figures),
        usage=dict(usage) if usage is not None else None,
        error=error,
        **_access_facts(request.access),
        trigger=request.trigger,
        model_calls=tuple(dict(c) for c in model_calls or ()),
        steps=tuple({"round": s["round"], "text": _capped(s["text"])} for s in steps or ()),
        events=tuple(dict(e) for e in events or ()),
    )


def _access_facts(access: Mapping[str, Any] | None) -> dict[str, Any]:
    """The role, the scope and the check of the run's moment, as the record's own fields.

    >>> _access_facts({"role": "supervisor", "all_sites": False, "site_ids": ["BRI"],
    ...                "categories": ["operations"], "capability": "ask", "outcome": "allowed"})
    ... # doctest: +NORMALIZE_WHITESPACE
    {'role_code': 'supervisor', 'scope': {'all_sites': False, 'site_ids': ['BRI'],
    'categories': ['operations']}, 'capability_code': 'ask', 'capability_outcome': 'allowed'}
    >>> _access_facts(None)["scope"] is None
    True
    """
    if not access:
        return {"role_code": None, "scope": None, "capability_code": None,
                "capability_outcome": None}
    scope = {"all_sites": bool(access.get("all_sites")),
             "site_ids": list(access.get("site_ids") or ()),
             "categories": list(access.get("categories") or ())}
    return {"role_code": access.get("role"), "scope": scope,
            "capability_code": access.get("capability"),
            "capability_outcome": access.get("outcome")}


def _capped(text: str) -> str:
    """A text as stored: secrets replaced, then cut at the cap with the marker.

    >>> _capped("short"), len(_capped("x" * 5000)) == RESULT_CAP + len(CAP_MARKER)
    ('short', True)
    """
    text = redact_secrets(text) or ""
    return text[:RESULT_CAP] + CAP_MARKER if len(text) > RESULT_CAP else text


def _result_rows(result: str) -> int | None:
    """How many rows a tool result carried: its longest top-level list, or None when not JSON.

    >>> _result_rows('{"rows": [1, 2, 3], "groups": [1]}'), _result_rows("not json")
    (3, None)
    >>> _result_rows('{"total": 4}')
    0
    """
    try:
        parsed = json.loads(result)
    except (TypeError, ValueError):
        return None
    if isinstance(parsed, list):
        return len(parsed)
    if not isinstance(parsed, dict):
        return None
    return max((len(v) for v in parsed.values() if isinstance(v, list)), default=0)


def _stored_call(call: Mapping[str, Any]) -> dict[str, Any]:
    """One tool call as stored: args hashed when sensitive, result redacted and capped.

    >>> _stored_call({"namespace": "t", "name": "spy", "args": {"q": 1}, "result": "r",
    ...               "ms": 2, "ok": True, "sensitive_args": False})["args"]
    {'q': 1}
    """
    if call["sensitive_args"]:
        raw = json.dumps(dict(call["args"]), sort_keys=True, default=str).encode()
        args: dict[str, Any] = {"sha256": hashlib.sha256(raw).hexdigest()}
    else:
        args = redact_value(dict(call["args"]))
    return {
        "namespace": call["namespace"],
        "name": call["name"],
        "args": args,
        "result": _capped(call["result"]),
        "ms": call["ms"],
        "ok": call["ok"],
        # the size before the cut, so "too much data" shows; the tables read, when the runner said
        "result_chars": len(call["result"] or ""),
        "result_rows": _result_rows(call["result"]),
        "data": call.get("notes"),
        "at_ms": call.get("at_ms"),
    }
