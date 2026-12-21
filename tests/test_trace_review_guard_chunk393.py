"""Chunk 393: the trace viewer refuses a live customer space unless the server says otherwise.

`scripts/trace_review.py` reads questions and answers. It is a tool for development and test
data. A run of a live space is refused by default, by list, show and findings alike, and a
trace id alone is not enough: the space the run belongs to is checked. A server that holds
copies for development says so in its own environment file; a customer's installation never
does. Looking into a real customer's question is a separate, authorized and audited look-up.
"""

import argparse
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.agent_trace import AgentTrace
from app.persistence.models.customer import Customer, LogSpaceEnvironment, LogSpaceKind
from app.services.agent_traces import guard
from app.settings import settings
from scripts import trace_review
from tests.test_agent_earlier_query_details_chunk261 import _trace

LIVE, TEST, SCRATCH = "test_c393_live", "test_c393_test", "test_c393_scratch"


def _space(kind="permanent", environment="live"):
    return SimpleNamespace(kind=SimpleNamespace(value=kind),
                           environment=SimpleNamespace(value=environment) if environment else None)


# ── the rule ────────────────────────────────────────────────────────────────


def test_a_live_space_is_refused_and_a_test_or_scratch_space_is_not():
    assert "live" in guard.space_refusal("acme", _space(), allows_live=False)
    assert guard.space_refusal("acme-test", _space(environment="test"), allows_live=False) is None
    assert guard.space_refusal("scratch", _space(kind="disposable", environment=None),
                               allows_live=False) is None


def test_a_server_that_declares_its_live_spaces_as_copies_may_read_them():
    assert guard.space_refusal("acme", _space(), allows_live=True) is None


def test_an_unknown_space_is_refused_whatever_the_server_says():
    assert "no customer space" in guard.space_refusal("nobody", None, allows_live=True)


def test_the_setting_is_off_by_default():
    from app.settings import Settings

    assert Settings.model_fields["agent_trace_review_live_spaces"].default is False


# ── the script ──────────────────────────────────────────────────────────────


@pytest.fixture
async def traces():
    """A live space, its test space and a scratch space, each with one run."""
    async def wipe():
        async with async_session() as db:
            for cc in (TEST, LIVE, SCRATCH):
                await db.execute(delete(AgentTrace).where(AgentTrace.customer_code == cc))
                await db.execute(delete(Customer).where(Customer.customer_code == cc))
            await db.commit()

    await wipe()
    ids = {}
    async with async_session() as db:
        db.add(Customer(customer_code=LIVE, display_name="Live Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.live))
        await db.flush()
        db.add(Customer(customer_code=TEST, display_name="Test Co", kind=LogSpaceKind.permanent,
                        environment=LogSpaceEnvironment.test, test_of=LIVE))
        db.add(Customer(customer_code=SCRATCH, name="scratch", timezone="Europe/London"))
        await db.flush()
        for cc in (LIVE, TEST, SCRATCH):
            trace = _trace(cc, f"req-{uuid.uuid4()}", [])
            trace.question = f"a private question of {cc}"
            db.add(trace)
            ids[cc] = trace.trace_id
        await db.commit()
    yield ids
    await wipe()


def _args(command: str, **fields) -> argparse.Namespace:
    base = dict(command=command, json=False, days=7.0, user=None, role=None, trigger=None,
                stop=None, tool=None, limited=False, limit=50)
    return argparse.Namespace(**{**base, **fields})


async def test_show_refuses_a_run_of_a_live_space_by_its_trace_id_alone(traces, capsys):
    assert await trace_review.run(_args("show", trace_id=traces[LIVE])) == 2
    printed = capsys.readouterr()
    assert "private question" not in printed.out + printed.err
    assert "live" in printed.err and "development and test" in printed.err


async def test_show_prints_a_run_of_a_test_space_and_of_a_scratch_space(traces, capsys):
    for cc in (TEST, SCRATCH):
        assert await trace_review.run(_args("show", trace_id=traces[cc])) == 0
        assert f"a private question of {cc}" in capsys.readouterr().out


async def test_list_and_findings_refuse_a_live_space(traces, capsys):
    for command in ("list", "findings"):
        assert await trace_review.run(_args(command, customer=LIVE)) == 2
        printed = capsys.readouterr()
        assert printed.out == "" and "live" in printed.err
    assert await trace_review.run(_args("list", customer=TEST)) == 0


async def test_a_development_server_that_says_so_may_read_its_copies(traces, capsys, monkeypatch):
    monkeypatch.setattr(settings, "agent_trace_review_live_spaces", True)
    assert await trace_review.run(_args("show", trace_id=traces[LIVE])) == 0
    assert "a private question of" in capsys.readouterr().out


async def test_an_unknown_trace_is_still_just_unknown(traces, capsys):
    assert await trace_review.run(_args("show", trace_id="no-such-trace")) == 1
