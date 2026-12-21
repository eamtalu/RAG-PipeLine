"""Chunk 399: three separate checks stand between a model and a change.

Priya is a Supervisor at Brighton. She may ask about stock there; she may not create users
(`manage_users`). Three different checks keep it that way, each at its own place:

1. Tool visibility: a planned (routed) run leaves `propose_create_user` out of the model's tool
   list. Scope: planned runs only; with routing off every tool of the profile is shown.
2. Execution authorization: if a call to that tool reaches the backend anyway, the tool checks
   Priya's own record and refuses. It never relies on the tool having been hidden.
3. Approval or confirmation: for someone allowed to prepare it, the tool only draws a form and
   nothing changes; the change happens when the form is confirmed, and that command checks the
   permission again at that moment.
"""

import dataclasses
import json

from app.agent.contracts import ToolPlan
from app.agent.runtime.trace import RunTrace
from app.config.database import async_session
from app.services.access import admin_commands as access_commands
from app.services.access.people import users
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.agent_helpers import context_for, request_for, tool_registry
from tests.test_teams_actions_chunk178 import CC, NOW, _command, _customer  # noqa: F401

PRIYA, ADA = "u-sup", "u-adm"  # a Brighton Supervisor without manage_users, and an Admin


def _request(user: str, **fields):
    return dataclasses.replace(request_for(CC, "create a user for Dan"),
                               principal=dataclasses.replace(request_for(CC, "q").principal,
                                                             object_id=user), **fields)


# ── 1. tool visibility (planned runs only) ──────────────────────────────────


def test_a_planned_run_does_not_show_priya_the_create_user_tool():
    registry = tool_registry()
    planned = _request(PRIYA, tool_plan=ToolPlan(groups=frozenset({"actions"})),
                       allowed_permissions=frozenset({"ask"}))
    shown, withheld = registry.permitted(("actions",), planned)
    assert "propose_create_user" not in {spec.name for spec in shown}
    assert "propose_create_user" in withheld


def test_without_a_plan_the_tool_is_still_shown_so_visibility_is_not_the_boundary():
    shown, withheld = tool_registry().permitted(("actions",), _request(PRIYA))
    assert "propose_create_user" in {spec.name for spec in shown} and withheld == ()


# ── 2. execution authorization (every run) ──────────────────────────────────


async def _call(user: str, tool: str, args: dict) -> dict:
    """The tool as the model calls it, through the registry, in a run with no plan."""
    registry = tool_registry()
    request = _request(user)
    spec = next(s for ns in registry._namespaces.values() for s in ns.specs if s.name == tool)
    run = registry._executor(registry._namespaces[spec.namespace], spec,
                             context_for(CC), request, RunTrace())
    return json.loads(await run(tool, args))


async def test_a_call_that_reaches_the_backend_is_refused_by_the_tool_itself():
    out = await _call(PRIYA, "propose_create_user", {"display_name": "Dan Roberts"})
    assert out["problems"][0].startswith("you cannot do that: manage_users is not allowed")
    assert "block" not in out


# ── 3. approval or confirmation (where the change happens) ──────────────────


async def test_a_form_changes_nothing_and_the_confirmation_checks_the_permission_again():
    out = await _call(ADA, "propose_create_user", {"display_name": "Dan Roberts"})
    assert out["shown"] == "form" and out["block"]["form_id"] == "create_user"
    async with async_session() as db:
        assert await users.get_user(db, CC, "u-dan") is None  # drawing the form changed nothing
    payload = {"object_id": "u-dan", "display_name": "Dan Roberts", "role": "picker",
               "site_id": "BRI", "via": "ask"}
    mirror = InMemoryMirrorWriter()
    # the same confirmed form, sent as Priya: refused at the point of change
    try:
        await access_commands.run(_command(PRIYA, "access_set_user", payload, "Priya"),
                                  mirror=mirror, now=NOW)
        raised = None
    except access_commands.Refused as exc:
        raised = str(exc)
    assert raised and "manage_users is not allowed" in raised
    async with async_session() as db:
        assert await users.get_user(db, CC, "u-dan") is None
    # confirmed by Ada, who may: now, and only now, the user exists
    await access_commands.run(_command(ADA, "access_set_user", payload, "Ada"), mirror=mirror, now=NOW)
    async with async_session() as db:
        assert (await users.get_user(db, CC, "u-dan")).created_by == ADA
