"""What the host answers for the MCP executor: who may approve a write now, and a server token.

Both are plain async callables built over a session factory, so the agent package receives them
without importing the database. They read fresh at every call: an approver who lost access
since the card was sent is refused at the press (plan test 11).
"""

from __future__ import annotations

import uuid
from typing import Any, Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import access
from app.services.secrets.secret_store import reveal

#: the capability a person needs to approve a write to an outside system
APPROVE_WRITE_CAPABILITY = "run_actions"


#: the arguments that name the site an action is for, when it is for one
SITE_ARGUMENTS = ("site_id", "site")


def approver_access(session_factory: Callable[[], AsyncSession]
                    ) -> Callable[[Any, Any, Any], Awaitable[bool]]:
    """The executor's check that the bound approver may have this exact action carried out
    now, from their current access record and the action's own site, if it names one.

    (an active supervisor allowed run_actions at Brighton, a task for site BRI) -> True ;
    (the same task for LON, or deactivated, or no user row, or no run_actions) -> False
    """

    async def may_approve(approval: Any, _server: Any, _pin: Any) -> bool:
        site = next((str(approval.arguments[name]) for name in SITE_ARGUMENTS
                     if approval.arguments.get(name)), None)
        async with session_factory() as db:
            record = await access.access_record_for(db, approval.tenant, approval.approver)
        return access.decide(record, APPROVE_WRITE_CAPABILITY, site).is_allowed

    return may_approve


def server_token(session_factory: Callable[[], AsyncSession]
                 ) -> Callable[[str, str], Awaitable[str | None]]:
    """The connector's lookup of a server's token by its secret id, for that tenant only.

    (tenant, the id of its own secret) -> the token ; (another tenant's id, or no such id) -> None
    """

    async def token_for(tenant: str, secret_ref: str) -> str | None:
        try:
            secret_id = uuid.UUID(secret_ref)
        except ValueError:
            return None
        async with session_factory() as db:
            try:
                return await reveal(db, secret_id, customer_code=tenant)
            except LookupError:
                return None

    return token_for
