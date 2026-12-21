"""Chunk 390: an answer that needs no model is still one request in the usage log.

"What can I ask you?", a report command such as /brief, an unknown command and the
site-mismatch reply are answered by a rule before any model runs. They never reached the
gateway, so they were never counted. Every request is counted once, whatever answered it.
"""

from app import teams_question_steps as steps
from app.agent.gateway import count_fixed_reply
from tests.agent_helpers import request_for
from tests.test_agent_usage_log_chunk372 import BrokenLog, RecordingLog
from tests.test_ask_history_follows_site_chunk319 import LIVE, spaces  # noqa: F401 - fixture
from tests.test_teams_clarification_button_path_chunk388 import _job

CC = "acme"


async def test_a_fixed_reply_is_one_usage_record_with_no_model_call():
    log = RecordingLog()
    request = request_for(CC, "what can I ask you?", site_id="BRI",
                          access={"role": "supervisor"})
    await count_fixed_reply(request, usage_log=log)
    (row,) = log.rows
    assert row["outcome"] == "fixed_reply" and row["request_id"] == request.request_id
    assert row["tenant"] == CC and row["user_id"] == "test-user"
    assert (row["role_code"], row["site_id"]) == ("supervisor", "BRI")
    assert row["model_calls"] == [] and row["input_tokens"] == 0 and row["cost_usd"] == 0.0
    assert "what can I ask" not in str(row)  # no text, as for every usage record


async def test_no_log_or_a_failing_log_never_costs_the_reply():
    await count_fixed_reply(request_for(CC, "q"), usage_log=None)
    await count_fixed_reply(request_for(CC, "q"), usage_log=BrokenLog())


async def test_what_can_i_ask_is_counted_in_teams(monkeypatch, spaces):  # noqa: F811
    log = RecordingLog()
    monkeypatch.setattr(steps, "USAGE_LOG", log)
    job = _job(question="What can I ask you about?")
    answer, trace_id = await steps.run_agent_traced(job, [])
    assert answer["model"] == "catalogue" and trace_id is None
    (row,) = log.rows
    assert row["outcome"] == "fixed_reply" and row["request_id"] == job.job_id
    assert row["tenant"] == LIVE and row["user_id"] == job.sender_object_id
    assert row["role_code"] == "supervisor" and row["site_id"] == "BRI"
    assert row["model_calls"] == []


async def test_an_unknown_command_is_counted_too(monkeypatch, spaces):  # noqa: F811
    log = RecordingLog()
    monkeypatch.setattr(steps, "USAGE_LOG", log)
    answer, _ = await steps.run_agent_traced(_job(question="/nonsense now"), [])
    assert "I do not know /nonsense" in answer["answer"]
    assert [row["outcome"] for row in log.rows] == ["fixed_reply"]
