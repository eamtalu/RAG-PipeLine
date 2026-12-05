"""One WMS company a data space's rows carry, and what an Admin decided about it (chunk 278).

The rows of a data space (`customers.customer_code`) carry a company number from the WMS. Each
company seen is recorded here by itself as "not configured"; an Admin of the data space, or of the
live space a test space is linked to, enables, disables and names it. Later stages limit every
read to one enabled company; this table alone changes nobody's reads.
Used by app/services/access/tenancy/companies.py.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base

#: What an Admin decided: nothing yet, readable, or switched off.
STATES = ("not_configured", "enabled", "disabled")
NOT_CONFIGURED, ENABLED, DISABLED = STATES


class TenantCompany(Base):
    __tablename__ = "tenant_companies"

    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), primary_key=True)
    #: The company number on the rows, exactly as the WMS sends it ("915").
    company: Mapped[str] = mapped_column(String(16), primary_key=True)
    #: The Admin's name for it ("Training"); none until someone gives one.
    name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default=NOT_CONFIGURED,
                                       server_default=NOT_CONFIGURED)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Who last enabled, disabled or named it, and when; none while only discovery has touched it.
    reviewed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: step 90: when someone last chose this company of a test space, for "Last used"; None otherwise.
    last_tested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
