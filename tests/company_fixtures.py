"""For tests whose people read or change data through a scope (chunk 279): a data space is read
by nobody until it has one enabled company, so the fixture of such a test enables one."""
from datetime import datetime, timezone

from app.persistence.models.tenant_company import ENABLED, TenantCompany

#: A company number on purpose different from any real one.
COMPANY = "701"


def enabled_company(customer_code: str, company: str = COMPANY) -> TenantCompany:
    """The row that makes one company the enabled company of a test data space.

    It goes away with its customer row (ON DELETE CASCADE), so a test's own wipe removes it.
    """
    at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return TenantCompany(customer_code=customer_code, company=company, state=ENABLED,
                         first_seen_at=at, last_seen_at=at)
