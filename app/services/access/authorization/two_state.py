"""Chunk 277: retire "with approval" from the access matrix, once, with an audit line per change.

The owner removed the third state on 4 Dec 2026: only "Create & edit users" ever acted on it, and
everywhere else it already behaved as No. Every matrix cell and per-person override still holding
it becomes No. Used by the Alembic migration of the same chunk, which is why it takes a plain
synchronous connection (`AsyncConnection.run_sync` hands one over in tests).
"""

import uuid
from datetime import datetime

from sqlalchemy import Connection, insert, select, update

from app.persistence.models.access import (
    AccessRoleCapability,
    AuditEvent,
    TeamsUser,
    TeamsUserCapability,
)
from app.services.access.authorization.matrix import NO, WITH_APPROVAL

#: Stored on every audit line this move writes, so the Audit tab and a later query can find them.
REASON = "with_approval_removed"


def retire_with_approval(conn: Connection, now: datetime) -> dict:
    """Turn every "with approval" cell and override into No; how many of each were changed.

    (6 cells on tmp-live, no overrides) -> {"cells": 6, "overrides": 0} ; (run again) -> zeros
    """
    # Step 1: The matrix cells, each audited as an Admin's change would be, so the Audit tab
    # shows who changed what and why
    cells = conn.execute(select(
        AccessRoleCapability.customer_code, AccessRoleCapability.role_code,
        AccessRoleCapability.capability_code,
    ).where(AccessRoleCapability.state == WITH_APPROVAL)).all()
    for code, role, capability in cells:
        conn.execute(update(AccessRoleCapability).where(
            AccessRoleCapability.customer_code == code, AccessRoleCapability.role_code == role,
            AccessRoleCapability.capability_code == capability,
        ).values(state=NO, updated_by="system"))
        _audit(conn, now, code, "access.matrix_changed", capability, "role", role,
               f"System set {capability} for {role}: {WITH_APPROVAL} → {NO} (With approval was removed)")
    # Step 2: The per-person overrides, named by the person's object id like other person lines
    overrides = conn.execute(select(
        TeamsUserCapability.user_id, TeamsUserCapability.capability_code, TeamsUser.customer_code,
        TeamsUser.object_id, TeamsUser.email,
    ).join(TeamsUser, TeamsUser.id == TeamsUserCapability.user_id).where(
        TeamsUserCapability.state == WITH_APPROVAL)).all()
    for user_id, capability, code, object_id, email in overrides:
        conn.execute(update(TeamsUserCapability).where(
            TeamsUserCapability.user_id == user_id, TeamsUserCapability.capability_code == capability,
        ).values(state=NO))
        who = object_id or email or str(user_id)
        _audit(conn, now, code, "access.user_changed", capability, "user", who,
               f"System set {capability} for {who}: {WITH_APPROVAL} → {NO} (With approval was removed)")
    return {"cells": len(cells), "overrides": len(overrides)}


def _audit(conn: Connection, now: datetime, customer_code: str, action: str, capability: str,
           subject_kind: str, subject_id: str, text: str) -> None:
    """Append one system audit line for a change this move made.

    (tmp-live, matrix_changed, manage_users, role, supervisor, "System set …") -> one row
    """
    conn.execute(insert(AuditEvent).values(
        id=uuid.uuid4(), customer_code=customer_code, at=now, actor_object_id="system",
        actor_name="System", actor_kind="system", action=action, capability_code=capability,
        decision="allowed", subject_kind=subject_kind, subject_id=subject_id, text=text,
        detail={"before": WITH_APPROVAL, "after": NO, "reason": REASON},
    ))
