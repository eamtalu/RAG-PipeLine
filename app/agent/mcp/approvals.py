"""A proposed MCP write, bound to one person and one exact action, kept until it is decided.

An agent never writes: it proposes (`ProposedAction`), and the proposal is stored as a pending
`Approval` before any Approve card is sent (plan C5). The approval is bound to the tenant, the
server and its destination (address and account), the tool's pinned version and its approved
recovery policy, the exact arguments (all of these by one hash), the one person who may
approve, and an expiry. Its id comes from the proposing run, step and hash, so a resumed
workflow that proposes the same action again finds the same approval, never a second one.
The executor (`executor.py`) runs it at most once: it claims the approval atomically, and the
claim is the stored intent, with the idempotency key, written before the call.

Example: Review proposes "open a task: check H-07" for the weekly brief's reader Sam.
    stored pending, expires in 24 h  -> the card shows the task and its hash
    Sam presses Approve twice        -> the first press claims it and writes once; the second
                                        finds it claimed and writes nothing
    Alex presses Approve on Sam's card -> refused, the approval is bound to Sam
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Mapping, Protocol

#: decided by nobody yet
PENDING = "pending"
#: claimed by the executor: the intent is stored and the call is being made
CLAIMED = "claimed"
#: the destination confirmed the write
DONE = "done"
#: the destination answered that the write failed
FAILED = "failed"
#: the call may have reached the destination and no answer came; check by hand
UNKNOWN = "unknown"
#: refused before any call: access removed, the action or the tool changed, the server revoked
REFUSED = "refused"
#: nobody approved it in time
EXPIRED = "expired"
#: an approval that has ended: nothing will ever be sent for it again
ENDED = frozenset({DONE, FAILED, REFUSED, EXPIRED})

#: how long a proposal waits for its approver
DEFAULT_APPROVAL_TTL = timedelta(hours=24)


def payload_hash(tenant: str, server: str, destination: str, tool: str, tool_version: str,
                 recovery_policy: Mapping[str, Any], arguments: Mapping[str, Any],
                 scope_sites: tuple[str, ...] = ()) -> str:
    """The fingerprint of one exact action: any changed part gives another.

    >>> a = payload_hash("acme", "tasks", "d1", "create_task", "v1", "p", {"title": "H-07"})
    >>> a == payload_hash("acme", "tasks", "d1", "create_task", "v1", "p", {"title": "H-08"})
    False
    >>> a == payload_hash("acme", "tasks", "d2", "create_task", "v1", "p", {"title": "H-07"})
    False
    """
    text = json.dumps({"tenant": tenant, "server": server, "destination": destination,
                       "tool": tool, "tool_version": tool_version,
                       "recovery_policy": recovery_policy, "arguments": arguments,
                       "scope_sites": sorted(scope_sites)},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


def approval_id_of(tenant: str, proposed_by: str, step: str, payload: str) -> str:
    """The approval's id: the same run, step and action always give the same one.

    >>> approval_id_of("acme", "run-1", "review", "h") == approval_id_of("acme", "run-1",
    ...                                                                  "review", "h")
    True
    """
    return hashlib.sha256(f"{tenant}|{proposed_by}|{step}|{payload}".encode()).hexdigest()[:32]


def idempotency_key(tenant: str, approval_id: str, payload: str) -> str:
    """The key one approved write is sent with, the same on every retry of that write.

    >>> idempotency_key("acme", "ap-1", "abc") == idempotency_key("acme", "ap-1", "abc")
    True
    >>> len(idempotency_key("acme", "ap-1", "abc"))
    40
    """
    return hashlib.sha256(f"{tenant}|{approval_id}|{payload}".encode()).hexdigest()[:40]


@dataclass(frozen=True, slots=True)
class ProposedAction:
    """A write an agent asks a person to approve; it does nothing by itself."""

    tenant: str
    server: str
    #: the server's destination fingerprint when proposed (`ServerApproval.destination`)
    destination: str
    tool: str
    tool_version: str
    #: the pin's approved policy when proposed (`ServerApproval.recovery_policy`)
    recovery_policy: Mapping[str, Any] = field(hash=False)
    arguments: Mapping[str, Any] = field(hash=False)
    #: the one person who may approve it, by object id
    approver: str
    #: the run that proposed it, such as a request id or a workflow run id
    proposed_by: str
    #: one line for the card, such as "Open a task: check H-07"
    summary: str
    #: the workflow step that proposed it; "" for a person's own question
    step: str = ""
    #: the sites the proposing run was limited to, from its trusted scope; ("all",) for every
    #: site, () for none. Approval and recovery may never go beyond them.
    scope_sites: tuple[str, ...] = ()

    @property
    def payload_hash(self) -> str:
        return payload_hash(self.tenant, self.server, self.destination, self.tool,
                            self.tool_version, self.recovery_policy, self.arguments,
                            self.scope_sites)


@dataclass(frozen=True, slots=True)
class Approval:
    """A stored proposal and what became of it."""

    approval_id: str
    tenant: str
    server: str
    destination: str
    tool: str
    tool_version: str
    recovery_policy: Mapping[str, Any] = field(hash=False)
    arguments: Mapping[str, Any] = field(hash=False)
    payload_hash: str
    approver: str
    proposed_by: str
    step: str
    summary: str
    created_at: datetime
    expires_at: datetime
    status: str = PENDING
    #: set by the claim, before the call, and kept for every retry of this write
    idempotency_key: str | None = None
    #: the claim token of the process making the call
    claimed_by: str | None = None
    claimed_at: datetime | None = None
    #: what the destination answered, or the refusal's reason, as plain values
    outcome: Mapping[str, Any] | None = field(default=None, hash=False)
    finished_at: datetime | None = None
    #: the sites the proposing run was limited to ("all",) for every site
    scope_sites: tuple[str, ...] = ()
    #: when a reconcile sweep should look at an unknown write again; None = only a person can
    #: settle it, so the sweep never picks it up again
    next_check_at: datetime | None = None

    @classmethod
    def of(cls, action: ProposedAction, *, now: datetime,
           ttl: timedelta = DEFAULT_APPROVAL_TTL) -> Approval:
        """The pending approval of a proposal, expiring after the ttl, its id from the
        proposing run, step and action."""
        payload = action.payload_hash
        return cls(approval_id=approval_id_of(action.tenant, action.proposed_by, action.step,
                                              payload),
                   tenant=action.tenant, server=action.server, destination=action.destination,
                   tool=action.tool, tool_version=action.tool_version,
                   recovery_policy=dict(action.recovery_policy),
                   arguments=dict(action.arguments), scope_sites=tuple(action.scope_sites),
                   payload_hash=payload, approver=action.approver,
                   proposed_by=action.proposed_by, step=action.step, summary=action.summary,
                   created_at=now, expires_at=now + ttl)

    @property
    def is_intact(self) -> bool:
        """Whether the stored action still hashes to the hash it was approved under."""
        return self.payload_hash == payload_hash(
            self.tenant, self.server, self.destination, self.tool, self.tool_version,
            self.recovery_policy, self.arguments, self.scope_sites)


class ApprovalStore(Protocol):
    """Where approvals are kept; every change is one conditional update, never read-then-write."""

    async def create(self, approval: Approval) -> bool:
        """Store a new pending approval once. (ap-1) -> True ; ap-1 again -> False, unchanged"""

    async def get(self, tenant: str, approval_id: str) -> Approval | None:
        """The tenant's approval. ("acme", "ap-1") -> approval ; another tenant's id -> None"""

    async def try_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                        idempotency_key: str, now: datetime) -> bool:
        """Turn a pending, unexpired approval into a claimed one, once.

        (pending, first press) -> True and the intent is stored ; (second press) -> False ;
        (expired) -> False
        """

    async def try_reclaim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool:
        """Take over a write whose outcome is unclear, once: claimed by a process that stopped
        renewing before `stale_before`, or unknown with its next check due (or none set).

        (claimed at 06:00, stale_before 06:50) -> True, then False for a second process ;
        (claimed at 06:58) -> False ; (done) -> False
        """

    async def renew_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool:
        """Show this token still holds the unexpired claim, right before a call; False when it
        was taken over or expired, so a paused process never sends after another took the
        write, and nothing is sent past the approval's expiry."""

    async def finish(self, tenant: str, approval_id: str, *, claimed_by: str, status: str,
                     outcome: Mapping[str, Any], now: datetime,
                     next_check_at: datetime | None = None) -> bool:
        """Record how the claimed write ended, if this token still holds the claim."""

    async def refuse(self, tenant: str, approval_id: str, *, status: str,
                     outcome: Mapping[str, Any], now: datetime) -> bool:
        """End a pending approval without a call (refused or expired), once."""


class DueApprovals(Protocol):
    """The part of a store a reconcile sweep reads."""

    async def due(self, tenant: str, *, now: datetime, stale_before: datetime) -> list[str]:
        """One batch of the tenant's writes to settle now, the longest waiting first: claims
        older than the lease, and unknown writes whose next check is due. An unknown write
        only a person can settle has no next check, so it never fills the batch.

        ("acme", 07:00, 06:50) -> ["ap-3", "ap-9"] ; nothing due -> []
        """


class InMemoryApprovalStore:
    """`ApprovalStore` in a dict, for tests; each change is atomic because it never awaits."""

    def __init__(self) -> None:
        self._rows: dict[tuple[str, str], Approval] = {}

    async def create(self, approval: Approval) -> bool:
        key = (approval.tenant, approval.approval_id)
        if key in self._rows:
            return False
        self._rows[key] = approval
        return True

    async def get(self, tenant: str, approval_id: str) -> Approval | None:
        return self._rows.get((tenant, approval_id))

    async def try_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                        idempotency_key: str, now: datetime) -> bool:
        row = self._rows.get((tenant, approval_id))
        if row is None or row.status != PENDING or row.expires_at <= now:
            return False
        self._rows[(tenant, approval_id)] = replace(
            row, status=CLAIMED, claimed_by=claimed_by, claimed_at=now,
            idempotency_key=idempotency_key)
        return True

    async def try_reclaim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime, stale_before: datetime) -> bool:
        row = self._rows.get((tenant, approval_id))
        is_stale = (row is not None and row.status == CLAIMED and row.claimed_at is not None
                    and row.claimed_at < stale_before)
        is_due = (row is not None and row.status == UNKNOWN
                  and (row.next_check_at is None or row.next_check_at <= now))
        if row is None or not (is_stale or is_due):
            return False
        self._rows[(tenant, approval_id)] = replace(row, status=CLAIMED, claimed_by=claimed_by,
                                                    claimed_at=now)
        return True

    async def renew_claim(self, tenant: str, approval_id: str, *, claimed_by: str,
                          now: datetime) -> bool:
        row = self._rows.get((tenant, approval_id))
        if (row is None or row.status != CLAIMED or row.claimed_by != claimed_by
                or row.expires_at <= now):
            return False
        self._rows[(tenant, approval_id)] = replace(row, claimed_at=now)
        return True

    async def finish(self, tenant: str, approval_id: str, *, claimed_by: str, status: str,
                     outcome: Mapping[str, Any], now: datetime,
                     next_check_at: datetime | None = None) -> bool:
        row = self._rows.get((tenant, approval_id))
        if row is None or row.status != CLAIMED or row.claimed_by != claimed_by:
            return False
        self._rows[(tenant, approval_id)] = replace(row, status=status, outcome=dict(outcome),
                                                    finished_at=now, next_check_at=next_check_at)
        return True

    async def due(self, tenant: str, *, now: datetime, stale_before: datetime) -> list[str]:
        """The writes a sweep should settle now: stale claims, and unknown ones that are due."""
        rows = [r for (t, _), r in self._rows.items() if t == tenant and (
            (r.status == CLAIMED and r.claimed_at is not None and r.claimed_at < stale_before)
            or (r.status == UNKNOWN and r.next_check_at is not None and r.next_check_at <= now))]
        return [r.approval_id for r in sorted(rows, key=lambda r: r.next_check_at
                                              or r.claimed_at)]

    async def refuse(self, tenant: str, approval_id: str, *, status: str,
                     outcome: Mapping[str, Any], now: datetime) -> bool:
        row = self._rows.get((tenant, approval_id))
        if row is None or row.status != PENDING:
            return False
        self._rows[(tenant, approval_id)] = replace(row, status=status, outcome=dict(outcome),
                                                    finished_at=now)
        return True
