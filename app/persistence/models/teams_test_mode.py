"""Who is looking at test data, and at which company (step 90, eSmart Eye v2 Test mode).

One row per person of a live data space while they look at its linked test space; no row is live
data. The row stays until the person goes back to live (owner, 5 Dec 2026: "Test stays until Back
to Live"), across reloads and devices. Only an Admin can be here, and only for a company enabled
in the linked test space. Written by app/services/test_mode/commands.py; read by the consumer for
the person's questions and by the test pages sweep for the companies to build pages for.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from app.config.database import Base


class TeamsTestMode(Base):
    __tablename__ = "teams_test_modes"

    #: The live data space the person belongs to.
    customer_code: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), primary_key=True)
    user_object_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    #: The linked test space (`customers.test_of` = customer_code) and the company looked at.
    test_space: Mapped[str] = mapped_column(
        String(64), ForeignKey("customers.customer_code", ondelete="CASCADE"), nullable=False)
    company: Mapped[str] = mapped_column(String(16), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
