"""The company and warehouse a sign-in belongs to, as the WMS itself states them (chunk 281).

A sign-in (`CheckOperator`) carries no company and no warehouse in its request, but the WMS
answers a good sign-in with the person's `HostCompany` and `HostWarehouse`. That reply is the
tag: it is the WMS's own word, not a guess. A failed sign-in has no such reply and stays
without a place.

- `place_in_reply` is pure and is used by `derive_transactions` when it writes a call.
- `cross_check` compares a tagged sign-in with the same person's next call on the same handheld
  and takes the tag away where they disagree; the stitch worker runs it after each cycle.
- `backfill` tags the calls written before, from the reply text that was stored with them;
  `scripts/backfill_sign_in_places.py` runs it.
Both keep the facts of the calls they change in step, and neither moves `updated_at`, so no
notification rule looks at an old sign-in again. A sign-in is counted by the "logins" metric
(chunk 282), so `cross_check` also asks the analytics worker to fold the hours it changed again;
after a `backfill` the operator refolds the days with `scripts/refold_rollups_by_day.py`.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.analytics import pending_windows

#: The handheld's sign-in call.
SIGN_IN_METHOD = "CheckOperator"
#: `log_transactions.place_source` of a sign-in tagged from its own reply.
FROM_REPLY = "wms_reply"
#: ... and of one whose reply and next call disagree: left without a place, and flagged.
CONFLICT = "conflict"

_COMPANY = re.compile(r'"HostCompany"\s*:\s*"([^"]*)"')
_WAREHOUSE = re.compile(r'"HostWarehouse"\s*:\s*"([^"]*)"')


def place_in_reply(message: str | None) -> tuple[str, str] | None:
    """The (company, warehouse) a sign-in's reply names, or None when it does not name both.

    >>> place_in_reply('RESPONSE: {"WarehouseID":1,"HostWarehouse":"AAA","HostCompany":"701"}')
    ('701', 'AAA')
    >>> place_in_reply('RESPONSE: {"HostWarehouse":"AAA","HostCompany":""}') is None
    True
    >>> place_in_reply('RESPONSE: {"Message":"Invalid operator"}') is None
    True
    >>> place_in_reply(None) is None
    True
    """
    if not message:
        return None
    company, warehouse = _COMPANY.search(message), _WAREHOUSE.search(message)
    if company is None or warehouse is None:
        return None
    company_code, warehouse_code = company.group(1).strip(), warehouse.group(1).strip()
    if not company_code or not warehouse_code:
        return None
    return company_code, warehouse_code


#: How long after a sign-in its next call is looked for. Measured on live data: the handheld's
#: next call follows a good sign-in after 1.3 seconds at the median.
NEXT_CALL_WITHIN = timedelta(minutes=2)

#: A sign-in tagged from its reply whose next call names another place: the same person, the
#: same handheld, the first call that names a company within two minutes, and no other sign-in
#: on that handheld in between. Bounded on `started_at` so only the window's partitions are read.
_DISAGREEING = """
    l.customer_code = :cc AND l.method = :method AND l.place_source = :from_reply
    AND l.started_at >= :since AND l.started_at < :until
    AND EXISTS (
      SELECT 1 FROM LATERAL (
        SELECT t.company, t.warehouse FROM log_transactions t
         WHERE t.customer_code = l.customer_code AND t.user_name = l.user_name
           AND t.device_name = l.device_name AND t.method <> :method AND t.company IS NOT NULL
           AND t.started_at > l.started_at
           AND t.started_at <= l.started_at + :within
           AND NOT EXISTS (
             SELECT 1 FROM log_transactions x
              WHERE x.customer_code = l.customer_code AND x.device_name = l.device_name
                AND x.method = :method AND x.started_at > l.started_at
                AND x.started_at < t.started_at
                AND x.started_at <= l.started_at + :within)
         ORDER BY t.started_at LIMIT 1) n
       WHERE n.company <> l.company
          OR (n.warehouse IS NOT NULL AND n.warehouse <> l.warehouse))
"""

_FLAG = f"""
    WITH done AS (UPDATE log_transactions l
                     SET company = NULL, warehouse = NULL, place_source = :conflict
                   WHERE {_DISAGREEING} RETURNING 1)
    SELECT count(*) FROM done
"""

#: A good sign-in written before chunk 281, whose stored reply names both a company and a
#: warehouse. The stored reply is the first 500 characters; the WMS writes both near its start.
_COMPANY_SQL = "substring(l.response_summary from '\"HostCompany\"\\s*:\\s*\"([^\"]*)\"')"
_WAREHOUSE_SQL = "substring(l.response_summary from '\"HostWarehouse\"\\s*:\\s*\"([^\"]*)\"')"
_UNTAGGED = f"""
    l.customer_code = :cc AND l.method = :method AND l.status <> 'error'
    AND l.company IS NULL AND l.warehouse IS NULL AND l.place_source IS NULL
    AND l.started_at >= :since
    AND btrim(coalesce({_COMPANY_SQL}, '')) <> '' AND btrim(coalesce({_WAREHOUSE_SQL}, '')) <> ''
"""

_TAG = f"""
    WITH done AS (UPDATE log_transactions l
                     SET company = btrim({_COMPANY_SQL}), warehouse = btrim({_WAREHOUSE_SQL}),
                         place_source = :from_reply
                   WHERE {_UNTAGGED} RETURNING 1)
    SELECT count(*) FROM done
"""

_COUNT_UNTAGGED = f"SELECT count(*) FROM log_transactions l WHERE {_UNTAGGED}"

#: The facts of the sign-ins in a window take the place their call has now, so a fact never
#: says another company than its call.
_SYNC_FACTS = """
    UPDATE analytics_facts f SET company = l.company, warehouse = l.warehouse
      FROM log_transactions l
     WHERE l.customer_code = :cc AND l.method = :method AND l.started_at >= :since
       AND f.customer_code = l.customer_code AND f.source_transaction_id = l.id
       AND f.event_time >= :since
       AND (f.company IS DISTINCT FROM l.company OR f.warehouse IS DISTINCT FROM l.warehouse)
"""


async def cross_check(db: AsyncSession, customer_code: str, *, since: datetime,
                      until: datetime, should_request_refold: bool = True) -> int:
    """Take the tag away from each sign-in in the window whose next call names another place;
    how many were flagged. Does not commit.

    (reply 701/AAA, next call 701/AAA) -> 0 ; (reply 701/AAA, next call 702/AAA) -> 1, and that
    sign-in is left with no place and `place_source` "conflict"
    """
    params = {"cc": customer_code, "method": SIGN_IN_METHOD, "from_reply": FROM_REPLY,
              "conflict": CONFLICT, "within": NEXT_CALL_WITHIN, "since": since, "until": until}
    flagged = int(await db.scalar(text(_FLAG), params) or 0)
    if flagged:
        await db.execute(text(_SYNC_FACTS), {"cc": customer_code, "method": SIGN_IN_METHOD,
                                             "since": since})
        # The roll-ups of the "logins" metric still count the sign-in under the company it lost;
        # the diff sees no changed fact, so only a refold ticket makes the worker fold the window again
        # (the backfill script turns this off: over 60 days it would be one ticket per day, and
        # its operator refolds those days afterwards anyway)
        if should_request_refold:
            await pending_windows.publish(db, customer_code, lo=since, hi=until, refold=True)
    return flagged


async def backfill(db: AsyncSession, customer_code: str, *, since: datetime,
                   dry_run: bool = False) -> int:
    """Tag the good sign-ins written since `since` from their stored reply; how many. Does not
    commit, and a dry run only counts.

    (40 sign-ins whose reply names 701/AAA, 2 failed) -> 40 ; (run again) -> 0
    """
    params = {"cc": customer_code, "method": SIGN_IN_METHOD, "since": since}
    if dry_run:
        return int(await db.scalar(text(_COUNT_UNTAGGED), params) or 0)
    tagged = int(await db.scalar(text(_TAG), {**params, "from_reply": FROM_REPLY}) or 0)
    if tagged:
        await db.execute(text(_SYNC_FACTS), params)
    return tagged
