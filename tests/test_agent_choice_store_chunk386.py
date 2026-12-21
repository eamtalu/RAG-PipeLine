"""Chunk 386: the Postgres choice store - `agent_pending_choices`.

An open clarification card can be claimed exactly once, by the person it was shown to, in the
conversation and the view it was asked in, before it expires. Anything else finds nothing.
"""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select

from app.config.database import async_session
from app.persistence.models.agent_pending_choice import AgentPendingChoice
from app.persistence.models.customer import Customer
from app.services.agent_choices.store import PostgresChoiceStore
from app.services.logspace_cleanup import purge_logspace
from app.services.scoped_data import DataScope

CC = "choices386"
NOW = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
BRIGHTON = DataScope(CC, site_ids=("BRI", "LON"), selected_site="BRI", company="701")
DECISION = {"work": "lookup", "capabilities": ["analytics"], "command_tool": None}


def _row(choice_id: str = "c1", *, cc: str = CC, user: str = "user-1", minutes: int = 30) -> dict:
    return {"choice_id": choice_id, "tenant": cc, "conversation_id": "conv-1", "partition": "",
            "user_id": user, "site_id": "BRI", "question": "and yesterday?",
            "subject_ids": ["s1", "s2"], "decision": DECISION, "created_at": NOW,
            "expires_at": NOW + timedelta(minutes=minutes)}


async def _wipe(cc: str = CC):
    async with async_session() as db:
        await db.execute(delete(AgentPendingChoice).where(AgentPendingChoice.customer_code == cc))
        await db.commit()


async def _claim(store, choice_id="c1", subject_id="s1", **over):
    query = {"tenant": CC, "conversation_id": "conv-1", "user_id": "user-1", "site_id": "BRI",
             "data_scope": BRIGHTON, "now": NOW + timedelta(minutes=1), **over}
    return await store.claim(choice_id, subject_id, **query)


async def _opened() -> PostgresChoiceStore:
    await _wipe()
    store = PostgresChoiceStore(async_session)
    await store.open(_row(), data_scope=BRIGHTON)
    return store


async def test_a_card_is_claimed_once_and_gives_back_the_question_and_the_decision():
    store = await _opened()
    claimed = await _claim(store)
    assert claimed == {"question": "and yesterday?", "subject_id": "s1", "decision": DECISION}
    assert await _claim(store) is None  # a second press, or a second device, finds nothing
    await _wipe()


async def test_a_subject_that_was_not_on_the_card_cannot_be_claimed_and_leaves_the_card_open():
    store = await _opened()
    assert await _claim(store, subject_id="s9") is None
    assert await _claim(store, subject_id="s2") is not None
    await _wipe()


async def test_only_the_person_it_was_shown_to_in_the_same_conversation_may_claim_it():
    store = await _opened()
    assert await _claim(store, user_id="user-2") is None
    assert await _claim(store, conversation_id="conv-2") is None
    assert await _claim(store, tenant="another-tenant") is None
    assert await _claim(store) is not None
    await _wipe()


async def test_a_card_from_another_view_does_nothing():
    """The selected site, the company or the data space changed since the card was shown."""
    store = await _opened()
    london = DataScope(CC, site_ids=("BRI", "LON"), selected_site="LON", company="701")
    assert await _claim(store, site_id="LON", data_scope=london) is None
    other_company = DataScope(CC, site_ids=("BRI", "LON"), selected_site="BRI", company="702")
    assert await _claim(store, data_scope=other_company) is None
    test_space = DataScope(f"{CC}-test", site_ids=("BRI",), selected_site="BRI", company="701")
    assert await _claim(store, data_scope=test_space) is None
    closed = DataScope(CC, all_sites=True, closed_reason="no company is enabled")
    assert await _claim(store, data_scope=closed) is None and await _claim(store, data_scope=None) is None
    assert await _claim(store) is not None  # the right view still works: nothing above used it up
    await _wipe()


async def test_an_expired_card_does_nothing():
    store = await _opened()
    assert await _claim(store, now=NOW + timedelta(minutes=31)) is None
    await _wipe()


async def test_a_new_message_in_the_conversation_closes_the_card():
    store = await _opened()
    await store.close_open(tenant=CC, conversation_id="conv-1", partition="")
    assert await _claim(store) is None
    await _wipe()


async def test_a_card_opened_without_a_readable_scope_is_not_saved():
    await _wipe()
    store = PostgresChoiceStore(async_session)
    await store.open(_row(), data_scope=None)
    async with async_session() as db:
        assert (await db.execute(select(AgentPendingChoice.id).where(
            AgentPendingChoice.customer_code == CC))).all() == []


async def test_old_cards_are_purged_and_a_tenant_purge_deletes_them():
    await _wipe()
    store = PostgresChoiceStore(async_session)
    await store.open(_row("old", minutes=-60), data_scope=BRIGHTON)
    await store.open(_row("new"), data_scope=BRIGHTON)
    assert await store.purge_once(now=NOW) == 1 and await store.purge_once(now=NOW) == 0
    await _wipe()
    cc = "choicespurge386"
    async with async_session() as db:
        await db.execute(delete(AgentPendingChoice).where(AgentPendingChoice.customer_code == cc))
        await db.execute(delete(Customer).where(Customer.customer_code == cc))
        db.add(Customer(customer_code=cc, name="choice probe", timezone="Europe/London"))
        await db.commit()
    await store.open(_row(cc=cc), data_scope=DataScope(cc, site_ids=("BRI",), selected_site="BRI"))
    async with async_session() as db:
        assert await purge_logspace(db, cc)
        await db.commit()
        assert (await db.execute(select(AgentPendingChoice.id).where(
            AgentPendingChoice.customer_code == cc))).all() == []
