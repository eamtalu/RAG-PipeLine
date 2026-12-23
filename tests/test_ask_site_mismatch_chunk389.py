"""Chunk 389: a question that names another site than the selected one.

The site is always the one selected in the context bar; it is never taken from the wording.
With routing on, a question that names a different site the person holds gets a fixed reply
that says which site is selected and how to switch. No model is called and no figure is shown.
With routing off nothing changes.
"""

import pytest

from app import teams_question_steps as steps
from app.services.ask.site_mismatch import mismatch_reply, other_site_named
from app.settings import settings
from tests.test_ask_history_follows_site_chunk319 import LIVE, spaces  # noqa: F401 - fixture
from tests.test_teams_clarification_button_path_chunk388 import _job

SITES = (("BRI", "Brighton"), ("LON", "London"), ("LEE", "Leeds North"))


def _named(question: str, selected: str = "BRI"):
    return other_site_named(question, selected=selected, sites=SITES)


# ── recognising the other site ──────────────────────────────────────────────


def test_a_site_named_by_its_name_or_its_code_is_recognised():
    assert _named("how many shorts in London today?") == ("LON", "London")
    assert _named("shorts at LON yesterday") == ("LON", "London")
    assert _named("what about leeds north?") == ("LEE", "Leeds North")


def test_the_selected_site_and_a_question_naming_no_site_are_not_a_mismatch():
    assert _named("how many shorts in Brighton today?") is None
    assert _named("how many shorts today?") is None
    assert _named("compare this week with last week") is None


def test_a_site_name_inside_another_word_is_not_a_site():
    assert _named("who is the londoner on shift?") is None
    assert _named("check the balloon stock") is None  # holds the letters l-o-n
    assert _named("is it on?", selected="LON") is None


def test_a_question_that_names_both_sites_is_still_a_mismatch_for_the_other_one():
    assert _named("compare Brighton and London") == ("LON", "London")


def test_the_reply_names_both_sites_and_how_to_switch():
    reply = mismatch_reply(("BRI", "Brighton"), ("LON", "London"))
    assert reply == ("You have Brighton selected. Switch to London or All sites in the site "
                     "picker to ask about London.")


# ── in the Teams rule ladder ────────────────────────────────────────────────


@pytest.fixture
def routing_on(monkeypatch):
    monkeypatch.setattr(settings, "agent_classifier_mode", "on")


async def test_with_routing_on_a_question_about_another_held_site_gets_the_fixed_reply(
        spaces, routing_on):  # noqa: F811
    job = _job(site_id="BRI", question="how many releases were short at LON today?")
    text, direct = await steps.before_the_model(job)
    assert direct is not None and direct["tool_calls"] == [] and direct["blocks"] == []
    assert direct["answer"] == ("You have BRI selected. Switch to LON or All sites in the site "
                                "picker to ask about LON.")


async def test_all_sites_selected_or_the_same_site_named_goes_on_to_the_model(spaces, routing_on):  # noqa: F811
    for site_id, question in (("all", "how many short at LON today?"),
                              ("BRI", "how many short at BRI today?"),
                              ("BRI", "how many short today?")):
        _, direct = await steps.before_the_model(_job(site_id=site_id, question=question))
        assert direct is None, (site_id, question)


async def test_a_site_the_person_does_not_hold_gets_a_fixed_refusal_before_any_read(spaces, routing_on):  # noqa: F811
    # u-sup holds Brighton only: naming London is not "switch to London", they cannot; the
    # question must not run in Brighton's scope, where Brighton's figures could pass for London's
    # (Codex's review of Gate 2 step M; plan C4: another site named gets a fixed reply, no figures)
    job = _job(site_id="BRI", sender="u-sup", question="how many short at LON today?")
    _, direct = await steps.before_the_model(job)
    assert direct is not None and direct["tool_calls"] == [] and direct["blocks"] == []
    assert direct["answer"] == "LON is not one of your sites, so I can't answer about it here."


async def test_with_routing_off_the_question_goes_to_the_model_as_today(spaces):  # noqa: F811
    job = _job(site_id="BRI", question="how many releases were short at LON today?")
    _, direct = await steps.before_the_model(job)
    assert direct is None


async def test_a_slash_command_is_never_a_site_mismatch(spaces, routing_on):  # noqa: F811
    job = _job(site_id="BRI", question="/graph shorts at LON this week")
    text, direct = await steps.before_the_model(job)
    assert direct is None and text.startswith("Show ")
