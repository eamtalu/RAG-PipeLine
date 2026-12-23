"""What the host answers for the MCP code: who may read or approve now, and a server's token.

Each is a plain async callable built over a session factory, so the agent package receives it
without importing the database. They read fresh at every call: a person who lost access since
a card was sent is refused at the press (plan test 11), and a read is checked at the call.

The site a call is about comes only from the argument the person who pinned the tool named
(`site_argument`), never guessed from argument names. A tool pinned without one is not about
one site, so only a person who sees every site may use it. The site must also be inside the
run's own scope (`run_scope`): a Brighton-only workflow of a person who also sees London never
reaches London. A run limited to one company may use only a tool that names its company in a
declared argument, and only for that company.

Example: Sam is a supervisor of Brighton with run_actions.
    a task tool pinned with site_argument "site_id", a task for BRI -> allowed
    the same tool, a task for LON                                   -> refused
    a tool pinned with no site argument                              -> refused: Sam does not
                                                                         see every site
"""

from __future__ import annotations

import uuid
from typing import Any, Awaitable, Callable, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.tenant_secret import TenantSecret
from app.services import access, scoped_data
from app.services.secrets import envelope

#: the capability a person needs to approve a write to an outside system
APPROVE_WRITE_CAPABILITY = "run_actions"
#: the capability a person needs to read through an outside system's tool
READ_CAPABILITY = "ask"
#: the kind of tenant secret that holds an MCP server's token; its owner is mcp_server:<name>
MCP_TOKEN_KIND = "mcp_token"


def token_owner(server: str) -> str:
    """The tenant secret owner of a server's token.

    >>> token_owner("tasks")
    'mcp_server:tasks'
    """
    return f"mcp_server:{server}"


def _site(pin: Any, arguments: Mapping[str, Any]) -> str:
    """The site a call is about: the pin's declared argument, or every site when none.

    (pin with site_argument "site_id", {"site_id": "BRI"}) -> "BRI" ; (no site argument) -> "all"
    """
    if pin.site_argument and arguments.get(pin.site_argument):
        return str(arguments[pin.site_argument])
    return access.ALL_SITES


def run_scope(data_scope: Any) -> dict[str, Any]:
    """What a run is limited to, from its trusted data scope, as plain values.

    (scope of every site) -> {"sites": ["all"], "company": None} ; (scope cut to Brighton,
    company 701) -> {"sites": ["BRI"], "company": "701"} ; (no scope, or a closed one) ->
    {"sites": [], ...}, so nothing is reached
    """
    if data_scope is None or getattr(data_scope, "closed_reason", ""):
        return {"sites": [], "company": None}
    if data_scope.all_sites and not data_scope.selected_site:
        sites = [access.ALL_SITES]
    elif data_scope.selected_site:
        sites = [data_scope.selected_site]
    else:
        sites = list(data_scope.site_ids)
    return {"sites": sites, "company": data_scope.company}


def _is_within(scope: Mapping[str, Any], pin: Any, arguments: Mapping[str, Any]) -> bool:
    """Whether a call stays inside one scope: its site and its company.

    (run limited to BRI, a task for BRI) -> True ; (the same task, run limited to LON) ->
    False ; (a tool with no site argument, run limited to BRI) -> False, it would reach every
    site ; (scope of company 701, a tool for company 702 or with no company argument) -> False ;
    (a tool pinned as handling no company's data) -> the company is not asked
    """
    sites = list(scope.get("sites") or ())
    site = _site(pin, arguments)
    if sites != [access.ALL_SITES] and (site == access.ALL_SITES or site not in sites):
        return False
    company = scope.get("company")
    if company is None or pin.is_company_neutral:
        return True
    return bool(pin.company_argument) and str(arguments.get(pin.company_argument)) == str(
        company)


async def _is_allowed(db: AsyncSession, tenant: str, object_id: str, capability: str,
                      pin: Any, arguments: Mapping[str, Any],
                      saved_scope: Mapping[str, Any]) -> bool:
    """Whether the person may use the capability for this call now: inside the scope the run
    was limited to, inside the tenant's current policy (the run's company still enabled, or
    the space's own company today), and allowed by their record at the call's site today.

    (Sam, a task for 701 at BRI, run of 701, 701 still enabled) -> True ; (701 disabled by an
    admin since the proposal) -> False ; (a space with 701 and 702 enabled, run of 701) -> True
    """
    record = await access.access_record_for(db, tenant, object_id)
    if record is None or not _is_within(saved_scope, pin, arguments):
        return False
    # Step 1: Read the company policy fresh: a company the run selected must still be
    # enabled; a run with no company follows the space's own scope today, so a company
    # disabled since the proposal blocks every later read, approval and recovery.
    company = saved_scope.get("company")
    if company is not None:
        enabled, _recorded = await access.company_census(db, tenant)
        if company not in enabled:
            return False
    else:
        current = run_scope(await scoped_data.scope_for(db, record, customer_code=tenant))
        if not current["sites"] or not _is_within(
                {"sites": [access.ALL_SITES], "company": current["company"]}, pin, arguments):
            return False
    # Step 2: The person's record decides at the call's site today, so a site removed since
    # the run started is refused too.
    return access.decide(record, capability, _site(pin, arguments)).is_allowed


def approver_access(session_factory: Callable[[], AsyncSession]
                    ) -> Callable[[Any, Any, Any], Awaitable[bool]]:
    """The executor's check that the bound approver may have this exact action carried out
    now: run_actions at the action's declared site, from their current access record.

    (a supervisor of Brighton with run_actions, a task for BRI) -> True ; (a task for LON, a
    tool with no site argument, deactivated, no user row, or no run_actions) -> False
    """

    async def may_approve(approval: Any, _server: Any, pin: Any) -> bool:
        async with session_factory() as db:
            return await _is_allowed(db, approval.tenant, approval.approver,
                                     APPROVE_WRITE_CAPABILITY, pin, approval.arguments,
                                     approval.run_scope)

    return may_approve


def reader_access(session_factory: Callable[[], AsyncSession]
                  ) -> Callable[[str, str, Any, Mapping[str, Any], Mapping[str, Any]],
                                Awaitable[bool]]:
    """The check before a read through an MCP tool: ask at the call's declared site.

    (Sam, list tasks for BRI) -> True ; (Sam, a tool with no site argument) -> False
    """

    async def may_read(tenant: str, object_id: str, pin: Any, arguments: Mapping[str, Any],
                       scope: Mapping[str, Any]) -> bool:
        async with session_factory() as db:
            return await _is_allowed(db, tenant, object_id, READ_CAPABILITY, pin, arguments,
                                     scope)

    return may_read


def server_token(session_factory: Callable[[], AsyncSession]
                 ) -> Callable[[str, str, str], Awaitable[str | None]]:
    """The connector's lookup of a server's token: only the tenant's MCP token of exactly
    that server is revealed, never another integration's secret chosen by mistake.

    (tenant, "tasks", the id of its mcp_token for tasks) -> the token ; (a webhook URL's id,
    another server's token, another tenant's id, or no such id) -> None
    """

    async def token_for(tenant: str, server: str, secret_ref: str) -> str | None:
        try:
            secret_id = uuid.UUID(secret_ref)
        except ValueError:
            return None
        # one read with every condition, so a token rotated in between is simply not found
        async with session_factory() as db:
            row = (await db.execute(select(TenantSecret).where(
                TenantSecret.id == secret_id, TenantSecret.customer_code == tenant,
                TenantSecret.kind == MCP_TOKEN_KIND,
                TenantSecret.owner == token_owner(server)))).scalar_one_or_none()
        if row is None:
            return None
        sealed = envelope.Sealed(row.key_id, row.wrapped_key, row.ciphertext)
        return envelope.open_sealed(sealed, envelope.MasterKeys.from_settings()).decode("utf-8")

    return token_for
