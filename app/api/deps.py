"""Shared FastAPI dependencies for the API layer.

Tenant identity is resolved here from the `X-Customer-Code` header and validated against the
customers registry (the day we add authentication, only these functions change — every endpoint,
query, the Stage 2 grouper, and the debugging agent keep working because they all receive the
customer through one of these dependencies).

Two levels:
- `get_current_customer`  — the code must be well-formed AND exist in the registry (active or not).
  Used by reads, regroup, delete, and the agent so a typo'd tenant gets a clear 404, never a silent
  cross/empty query.
- `get_active_customer`   — additionally requires the tenant to be ACTIVE. Used by ingest/scan, so a
  log can only be written into an existing, non-retired customer space.
"""

import re
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from functools import cache

from app.agent.capabilities.registry import ToolRegistry
from app.agent.gateway.shadow import ShadowClassifier
from app.agent.router.router import ModelRouter
from app.api.service_auth import require_admin_caller

from app.persistence.repositories.customer_repository import CustomerRepository, get_customer_repository
from app.config.database import async_session, get_session
from app.services import scoped_data
from app.services.agent_quotas.admission import PostgresAdmission, QuotaLimits
from app.services.agent_traces.store import PostgresTraceStore
from app.services.agent_usage.events import PostgresUsageLog
from app.services.agent_usage.store import PostgresUsageStore
from app.services.analytics_agent.namespaces import (actions_namespace, analytics_namespace, logs_namespace,
                                                     presentation_namespace)
from app.services.logspace_agent.namespaces import logspace_namespace
from app.services.mnp_log_ingestion.timefmt import set_display_timezone
from app.settings import settings


@cache
def tool_registry() -> ToolRegistry:
    """The API process's tool registry: every namespace, built once; profiles pick from it."""
    return ToolRegistry(
        [
            logs_namespace(),
            analytics_namespace(),
            logspace_namespace(),
            presentation_namespace(settings.analytics_agent_presentation),
            actions_namespace(settings.analytics_agent_presentation),
        ]
    )


@cache
def model_router() -> ModelRouter:
    """The API process's router: the providers' breakers and bulkheads, shared by every run."""
    return ModelRouter()


@cache
def shadow_classifier() -> ShadowClassifier:
    """The classifier that, in shadow mode, scores each question beside the answer and only
    records; it shares the process's router, so it sees the same provider health."""
    return ShadowClassifier(model_router())


@cache
def trace_store() -> PostgresTraceStore:
    """Where the gateway stores each run's redacted trace; one per process, own sessions."""
    return PostgresTraceStore(async_session)


@cache
def usage_store() -> PostgresUsageStore:
    """Where every run's model calls are summed per tenant and day (usage_daily)."""
    return PostgresUsageStore(async_session)


@cache
def usage_log() -> PostgresUsageLog:
    """Where every run leaves its usage record: who, what, outcome, cost; never any text."""
    return PostgresUsageLog(async_session)


@cache
def admission() -> PostgresAdmission:
    """The gateway's admission for this process: the shared counters, the settings' limits."""
    return PostgresAdmission(async_session, QuotaLimits.from_settings())

# customer codes are slugs: lowercase letters, digits, hyphen/underscore, 1–64 chars.
_CUSTOMER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def normalize_customer_code(value: str | None) -> str | None:
    """Normalize + format-validate a customer code. Returns the canonical slug, or None if malformed.
    Pure helper (no DB) reused by the API dependencies, the create-tenant endpoint, and the watcher."""
    code = (value or "").strip().lower()
    return code if _CUSTOMER_RE.match(code) else None


async def require_admin() -> None:
    """Guard for admin-only operations: the request's service token must be named an admin.

    (caller ops, in API_ADMIN_CALLERS) -> None ; (caller web) -> 403 ; see app/api/service_auth.py
    """
    require_admin_caller()


async def get_current_customer(
    x_customer_code: str = Header(..., alias="X-Customer-Code",
                                 description="Customer/tenant code the request operates on."),
    repo: CustomerRepository = Depends(get_customer_repository),
) -> str:
    """Resolve + validate the tenant for this request: well-formed AND registered.

    400 if malformed, 404 if the code isn't a registered customer. The header is required, so an
    omitted header gets a 422 from FastAPI — reads never fall back to a cross-tenant query.
    """
    code = normalize_customer_code(x_customer_code)
    if code is None:
        raise HTTPException(400, detail="Invalid X-Customer-Code (expected a slug like 'acme').")
    cust = await repo.get_by_code(code)
    if cust is None:
        raise HTTPException(404, detail=f"Unknown customer: {code!r}. Create its log space first "
                                        f"(POST /api/v1/customers).")
    # pin this request's display zone to the customer's timezone so every timestamp this request
    # serializes/renders comes back in that customer's local time.
    set_display_timezone(cust.timezone)
    return code


async def get_active_customer(
    x_customer_code: str = Header(..., alias="X-Customer-Code",
                                 description="Customer/tenant code to ingest into (must be active)."),
    repo: CustomerRepository = Depends(get_customer_repository),
) -> str:
    """Like get_current_customer but also requires the tenant to be ACTIVE — used for ingestion."""
    code = normalize_customer_code(x_customer_code)
    if code is None:
        raise HTTPException(400, detail="Invalid X-Customer-Code (expected a slug like 'acme').")
    cust = await repo.get_by_code(code)
    if cust is None or not cust.active:
        raise HTTPException(404, detail=f"Unknown or inactive customer: {code!r}. Create/activate its "
                                        f"log space first (POST /api/v1/customers).")
    set_display_timezone(cust.timezone)
    return code


#: What a company number or a site id may look like in a header: the characters the WMS uses.
_CHOICE_VALUE = re.compile(r"^[A-Za-z0-9_.-]{1,16}$")


@dataclass(frozen=True, slots=True)
class DataChoice:
    """The company and the site the web app's user chose for this request; None is "not chosen"."""

    company: str | None = None
    site_id: str | None = None


def _chosen(value: str | None, header: str) -> str | None:
    """One header value as a choice: trimmed, None when blank, 400 when it cannot be a value.

    >>> _chosen(" 702 ", "X-Data-Company"), _chosen("  ", "X-Data-Company")
    ('702', None)
    """
    text = (value or "").strip() if isinstance(value, str) else ""
    if not text:
        return None
    if not _CHOICE_VALUE.match(text):
        raise HTTPException(400, detail=f"Invalid {header}.")
    return text


def get_data_choice(
    x_data_company: str | None = Header(
        default=None, alias="X-Data-Company",
        description="The company the user chose; omit for the data space's one enabled company."),
    x_data_site: str | None = Header(
        default=None, alias="X-Data-Site",
        description="The site the user chose; omit for every site."),
) -> DataChoice:
    """The choice the web app sends with a request (chunk 368): a company and a site.

    ("702", "BBB") -> DataChoice("702", "BBB") ; (None, None) or blanks -> DataChoice()
    The server does not trust it to widen anything: `space_scope` reads nothing for a company
    that is not enabled or a site the data space does not have.
    """
    return DataChoice(company=_chosen(x_data_company, "X-Data-Company"),
                      site_id=_chosen(x_data_site, "X-Data-Site"))


def made_choice(choice: object) -> DataChoice:
    """The choice a route was handed, or "nothing chosen" when it was called outside a request.

    >>> made_choice(DataChoice("702")), made_choice(None)
    (DataChoice(company='702', site_id=None), DataChoice(company=None, site_id=None))

    A route function called directly, by a test or by another route, gets the `Depends`
    marker in place of the value; that caller chose nothing.
    """
    return choice if isinstance(choice, DataChoice) else DataChoice()


async def get_company_session(customer: str = Depends(get_current_customer),
                              db: AsyncSession = Depends(get_session),
                              choice: DataChoice = Depends(get_data_choice)):
    """The request's session, limited to one company of the data space the request names and,
    when the user chose one, to one site, for a route that returns operational figures
    (chunks 291, 368). The web app has no sign-in, so the limit is what the request asks for,
    cut down to what the data space allows, never a person's sites.

    (space with 701 enabled) -> the session, reading 701's rows only ; (space with no company
    recorded) -> the session as it is ; (companies recorded, none enabled) -> reading no row ;
    (701 and 702 enabled, the user chose 702 and site BBB) -> 702's rows at BBB
    """
    # Step 1: A test may stand a route up without a database; there is nothing to limit then
    if db is None:
        yield db
        return
    # Step 2: Limit the request's own session in place, so the route needs no second connection
    # and every select it runs afterwards carries the company, whichever service builds it
    choice = made_choice(choice)
    scope = await scoped_data.space_scope(db, customer, company=choice.company,
                                          site_id=choice.site_id)
    yield db if scope is None else scoped_data.limit_session(db, scope)
