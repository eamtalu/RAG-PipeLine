"""What the web app's user may choose to look at inside a data space: a company and a site.

The standalone web app has no sign-in, so it cannot ask "which sites may this person see". It
asks what the data space has, shows that as two choices, and sends the choice back with every
request (`X-Data-Company`, `X-Data-Site`; read by `app/api/deps.py::get_data_choice`).
"""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_customer
from app.config.database import get_session
from app.persistence.models.tenant_company import ENABLED, TenantCompany
from app.persistence.repositories.site_repository import SiteRepository

router = APIRouter(prefix="/logs", tags=["data scope"])


@router.get("/data-scope/options")
async def read_options(customer: str = Depends(get_current_customer),
                       db: AsyncSession = Depends(get_session)) -> dict:
    """The companies and sites of this data space a web user may choose between.

    (701 and 702 enabled, sites BRI and LON) -> {"companies": [701, 702], "sites": [BRI, LON],
    "needs_company": True} ; (one enabled company) -> needs_company False: nothing to choose.
    Both lists are small and bounded by configuration: a data space has a handful of each.
    """
    companies = (await db.execute(
        select(TenantCompany.company, TenantCompany.name)
        .where(TenantCompany.customer_code == customer, TenantCompany.state == ENABLED)
        .order_by(TenantCompany.company))).all()
    sites = await SiteRepository(db).list_active(customer)
    return {
        "companies": [{"company": company, "name": name} for company, name in companies],
        "sites": [{"site_id": site.site_id, "name": site.name} for site in sites],
        # with exactly one enabled company the server reads it without being told
        "needs_company": len(companies) > 1,
    }
