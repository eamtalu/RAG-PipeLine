"""Which customer spaces the developer's trace viewer may read (chunk 393).

A trace holds a question and an answer. The viewer (`scripts/trace_review.py`) is a tool for
development and test data, so a run of a live space is refused by default. A server that holds
copies for development declares it in its own environment file
(`AGENT_TRACE_REVIEW_LIVE_SPACES=true`); a customer's installation never sets it. Looking into
a real customer's question is not what this tool is for: that is a separate, explicitly
authorized and audited look-up.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.repositories.customer_repository import CustomerRepository

LIVE = "live"
PERMANENT = "permanent"


def space_refusal(customer_code: str, customer: Any, *, allows_live: bool) -> str | None:
    """Why the viewer may not read this space's runs, or None when it may.

    (a permanent space marked live) -> "... is a live customer space ..." ;
    (its test space, or a disposable space) -> None ;
    (a live space on a server that declares its live spaces as development copies) -> None ;
    (no such space) -> "no customer space ..."
    """
    if customer is None:
        return f"no customer space is called {customer_code!r}"
    kind = getattr(customer.kind, "value", customer.kind)
    environment = getattr(customer.environment, "value", customer.environment)
    if kind == PERMANENT and environment == LIVE and not allows_live:
        return (
            f"{customer_code!r} is a live customer space. This viewer is for development and "
            "test data: it reads questions and answers. A server that holds development copies "
            "sets AGENT_TRACE_REVIEW_LIVE_SPACES=true in its own environment file; a customer's "
            "installation never does. Looking into a real customer's question needs a "
            "separate, explicitly authorized and audited look-up."
        )
    return None


async def refusal(db: AsyncSession, customer_code: str, *, allows_live: bool) -> str | None:
    """`space_refusal` for the space as it is stored now.

    ("acme-test") -> None ; ("acme", a live space, allows_live False) -> the refusal sentence
    """
    customer = await CustomerRepository(db).get_by_code(customer_code)
    return space_refusal(customer_code, customer, allows_live=allows_live)
