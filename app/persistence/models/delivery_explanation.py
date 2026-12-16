"""Why a delivery that did not match is explained (chunk 358), for the Teams Deliveries page.

One row per delivery of a site of a company: the reason a person chose and who chose it. A
delivery number is a site's own, and a site's deliveries are a company's own, so the three name the
delivery together. App state read with the application's own user, not in the scoped reader's
registry. Written by app/services/teams/delivery_explanations.py.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, ForeignKey, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class DeliveryExplanation(Base):
    """The reason one delivery's mismatch is explained; removing the row takes it back."""

    __tablename__ = "delivery_explanations"
    __table_args__ = (
        UniqueConstraint("customer_code", "company", "site_id", "delivery_number",
                         name="uq_delivery_explanations_delivery", postgresql_nulls_not_distinct=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    #: The WMS company the delivery belongs to; NULL in a data space with no company.
    company: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: The site (warehouse) the delivery left from.
    site_id: Mapped[str] = mapped_column(String(16), nullable=False)
    delivery_number: Mapped[str] = mapped_column(String(64), nullable=False)
    #: damaged_in_transit, picked_short, customer_refused, driver_error or other.
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str | None] = mapped_column(String(300), nullable=True)
    explained_by: Mapped[str] = mapped_column(String(128), nullable=False)
    explained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, nullable=False)
