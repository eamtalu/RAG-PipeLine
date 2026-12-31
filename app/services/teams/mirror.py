"""Writing mirror rows to the edge's DynamoDB table (stage D, step 4).

One writer for every row type the Teams app reads, in the style of `access/tenancy/binding_mirror.py`: a protocol,
the DynamoDB implementation, an in-memory twin for tests, and a builder from settings. The envelope
and the key layout come from `mirror_rows.py`, the file shared with the edge.

A computed row (the Home snapshot) is rewritten on a timer. `ChangeTracker` skips the write when the
payload has not changed, but never for longer than a fraction of the row's TTL, so an unchanged
row is refreshed before DynamoDB drops it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from typing import Protocol

from app.services.teams.mirror_rows import KEY_LAYOUT, MirrorEnvelope

logger = logging.getLogger(__name__)


class MirrorWriter(Protocol):
    async def put(self, envelope: MirrorEnvelope) -> bool | None:
        """Write the row; False when a versioned row (source_version > 0) was refused because the
        stored one is newer (chunk 336e), anything else when it was written."""
        ...
    async def remove(self, pk: str, sk: str) -> None: ...


def envelope(row_type: str, customer_code: str, *, payload: dict, as_of: str, now: float,
             site_id: str | None = None, user_id: str | None = None, job_id: str | None = None,
             source_version: int = 0, company_id: str | None = None, night_id: str | None = None) -> MirrorEnvelope:
    """One row ready to write, keyed and timed from the shared layout. A company goes into the
    key of a row that holds company figures (chunk 288) and is ignored by every other row; a night
    goes into the key of a row of one night of the Floor (chunk 430).

    ("site_home", "acme", site_id="BRI", payload={...}, as_of="...", now=1000) -> MirrorEnvelope(
    pk="EYE#acme", sk="SITE#BRI#HOME", ttl=4600, ...) ; ("sites", ...) -> ttl None ;
    ("site_home", "acme", site_id="BRI", company_id="701", ...) -> sk="CO#701#SITE#BRI#HOME" ;
    ("site_floor_night", "acme", site_id="BRI", night_id="2026-12-28", ...) -> sk="SITE#BRI#FLOORNIGHT#2026-12-28"
    """
    spec = KEY_LAYOUT[row_type]
    pk, sk = spec.key(customer_code, site_id=site_id, user_id=user_id, job_id=job_id, company_id=company_id,
                      night_id=night_id)
    stamp = int(now)
    return MirrorEnvelope(pk=pk, sk=sk, row_type=row_type, as_of=as_of, written_at=stamp,
                          source_version=source_version,
                          ttl=stamp + spec.ttl_seconds if spec.ttl_seconds else None,
                          payload_json=json.dumps(payload, default=str))


def payload_digest(payload: dict) -> str:
    """A hash of the payload without its own timestamp, so "the same figures a minute later" is a no-op.

    >>> payload_digest({"a": 1, "as_of": "10:00"}) == payload_digest({"as_of": "10:01", "a": 1})
    True
    >>> payload_digest({"a": 1}) == payload_digest({"a": 2})
    False
    """
    body = {k: v for k, v in payload.items() if k != "as_of"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


class ChangeTracker:
    """Remembers what was last written per key, so an unchanged row is skipped until it is old,
    and for a versioned row which version has had its say, so an older one cannot follow it."""

    def __init__(self, *, max_age_seconds: float):
        self._max_age = max_age_seconds
        self._last: dict[tuple[str, str], tuple[str, float]] = {}
        self._settled: dict[tuple[str, str], int] = {}
        #: The writes of a row that are under way, and the rows where two of them met
        self._under_way: dict[tuple[str, str], int] = {}
        self._met: set[tuple[str, str]] = set()

    @property
    def max_age_seconds(self) -> float:
        return self._max_age

    def should_write(self, key: tuple[str, str], digest: str, *, now: float) -> bool:
        """Whether this payload must go out: new, changed, or written too long ago.

        (never written) -> True ; (same digest 50 s ago, max age 100) -> False ; (same, 100 s) -> True
        """
        last = self._last.get(key)
        if last is None:
            return True
        last_digest, written_at = last
        return last_digest != digest or now - written_at >= self._max_age

    def is_too_soon(self, key: tuple[str, str], *, now: float, gap: float) -> bool:
        """Whether a row that may be written only every `gap` seconds was written less than that ago
        (chunk 427). A row never written, or one with no gap, is never too soon.

        >>> t = ChangeTracker(max_age_seconds=600); k = ("p", "s")
        >>> t.is_too_soon(k, now=0, gap=60)
        False
        >>> t.wrote(k, "a", now=100); t.is_too_soon(k, now=130, gap=60), t.is_too_soon(k, now=160, gap=60)
        (True, False)
        >>> t.is_too_soon(k, now=130, gap=0)
        False
        """
        last = self._last.get(key)
        return gap > 0 and last is not None and now - last[1] < gap

    def wrote(self, key: tuple[str, str], digest: str, *, now: float) -> None:
        self._last[key] = (digest, now)

    def forget(self, key: tuple[str, str]) -> None:
        """Stop trusting what is remembered for a row, so its next payload is written whatever it is."""
        self._last.pop(key, None)

    def begin(self, key: tuple[str, str]) -> None:
        """Note that a write of this row starts, and stop trusting what is remembered for it: from
        here the store may hold the new payload whether or not an answer ever comes back."""
        if self._under_way.get(key, 0) > 0:
            self._met.add(key)
        self._under_way[key] = self._under_way.get(key, 0) + 1
        self.forget(key)

    def end(self, key: tuple[str, str], digest: str | None, *, now: float) -> None:
        """Note that a write of this row is over; `digest` is what the store confirmed, None when
        it confirmed nothing. The digest is remembered only when no other write of the row was
        under way at any time in between: two writes can be answered in the other order than the
        store saved them, so after they met, nothing is known and the next payload is written.

        >>> t = ChangeTracker(max_age_seconds=60); k = ("p", "s")
        >>> t.begin(k); t.end(k, "a", now=0); t.should_write(k, "a", now=1)
        False
        >>> t.begin(k); t.begin(k); t.end(k, "b", now=2); t.end(k, "a", now=3); t.should_write(k, "a", now=4)
        True
        """
        self._under_way[key] = max(self._under_way.get(key, 0) - 1, 0)
        if self._under_way[key] > 0:
            return
        del self._under_way[key]
        was_alone = key not in self._met
        self._met.discard(key)
        if was_alone and digest is not None:
            self._last[key] = (digest, now)

    def is_overtaken(self, key: tuple[str, str], version: int) -> bool:
        """Whether a newer version of this row has already had its say, written or left as it was.

        >>> t = ChangeTracker(max_age_seconds=60); t.settle(("p", "s"), 7)
        >>> t.is_overtaken(("p", "s"), 6), t.is_overtaken(("p", "s"), 7), t.is_overtaken(("p", "s"), 0)
        (True, False, False)
        """
        return 0 < version < self._settled.get(key, 0)

    def settle(self, key: tuple[str, str], version: int) -> None:
        """Note that this version of the row is what the store should hold, written or unchanged."""
        if version > self._settled.get(key, 0):
            self._settled[key] = version


class DynamoMirrorWriter:
    """Same table and credentials as the binding mirror and the snapshot writer."""

    def __init__(self, table_name: str, *, region_name: str, endpoint_url: str | None = None):
        import boto3  # local import: boto3 is only needed when the Teams integration is configured
        self._table = boto3.resource("dynamodb", region_name=region_name, endpoint_url=endpoint_url).Table(table_name)

    async def put(self, envelope: MirrorEnvelope) -> bool:
        item = envelope.model_dump(exclude_none=True)
        # Step 1: A versioned row (chunk 336e) is written only over an older or equal one, checked by
        # DynamoDB itself, so a snapshot read before a save can never put the old numbers back
        condition = {}
        if envelope.source_version > 0:
            condition = {"ConditionExpression": "attribute_not_exists(source_version) OR source_version <= :v",
                         "ExpressionAttributeValues": {":v": envelope.source_version}}
        try:
            await asyncio.to_thread(lambda: self._table.put_item(Item=item, **condition))
        except Exception as exc:  # noqa: BLE001 - only the refused condition is expected here
            if getattr(exc, "response", {}).get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return False
            raise
        return True

    async def remove(self, pk: str, sk: str) -> None:
        await asyncio.to_thread(lambda: self._table.delete_item(Key={"pk": pk, "sk": sk}))


class InMemoryMirrorWriter:
    def __init__(self, *, fail: bool = False):
        self.items: dict[tuple[str, str], MirrorEnvelope] = {}
        self.put_count = 0
        self.fail = fail

    async def put(self, envelope: MirrorEnvelope) -> bool:
        if self.fail:
            raise RuntimeError("mirror down")
        # the same rule DynamoDB applies to a versioned row (chunk 336e)
        held = self.items.get((envelope.pk, envelope.sk))
        if envelope.source_version > 0 and held is not None and held.source_version > envelope.source_version:
            return False
        self.items[(envelope.pk, envelope.sk)] = envelope
        self.put_count += 1
        return True

    async def remove(self, pk: str, sk: str) -> None:
        self.items.pop((pk, sk), None)


async def write_if_changed(writer: MirrorWriter, tracker: ChangeTracker | None, env: MirrorEnvelope, *,
                           now: float, min_gap_seconds: float = 0.0) -> bool:
    """Write the row unless the tracker says it is unchanged and fresh. Returns whether it was written.

    (no tracker) -> always True ; (tracker, same payload, young) -> False ;
    (min_gap_seconds=60, written 30 s ago, changed) -> False, and a later pass writes what it holds by then
    """
    key = (env.pk, env.sk)
    # Chunk 427: a large row that changes often waits its turn. The edge keeps the one it has, and
    # nothing is lost, because a later pass builds the row again and writes that
    if tracker is not None and tracker.is_too_soon(key, now=now, gap=min_gap_seconds):
        return False
    digest = payload_digest(json.loads(env.payload_json))
    # Step 1: A versioned row that a newer version has already settled is dropped. The store's own
    # check cannot do this alone: the newer version may have found the row unchanged and written
    # nothing, so the store still holds an older stamp and would take this one (chunk 353, tenth review)
    if tracker is not None and tracker.is_overtaken(key, env.source_version):
        return False
    if tracker is not None and not tracker.should_write(key, digest, now=now):
        tracker.settle(key, env.source_version)
        return False
    if tracker is None:
        return await writer.put(env) is not False
    # Step 2: The request gets a life of its own. The store's write runs in a thread, so a caller
    # that is stopped or times out does not stop it (eighth review): the request is counted as under
    # way until the store itself has finished with it, not until its caller has (twelfth review),
    # because only then is it known that it can no longer change what the store holds
    tracker.begin(key)
    request = asyncio.ensure_future(_put_and_note(writer, tracker, env, key, digest, now))
    try:
        return await asyncio.shield(request)
    except asyncio.CancelledError:
        # nobody waits for the answer any more: take its error, if it has one, so it is not lost loudly
        request.add_done_callback(lambda done: done.cancelled() or done.exception())
        raise


async def _put_and_note(writer: MirrorWriter, tracker: ChangeTracker, env: MirrorEnvelope, key: tuple[str, str],
                        digest: str, now: float) -> bool:
    """Send one row to the store and tell the tracker how it ended; whether it was written. The
    row was forgotten as the write began (`begin`), and is remembered again only when the store
    has answered and no other write of the row was under way meanwhile, because two writes can be
    answered in the other order than they were saved (eleventh review).

    (the store takes it) -> True, remembered ; (refused as older, or the store fails) -> not remembered
    """
    confirmed = None
    try:
        # a versioned row refused as older is not written, so it must not be remembered
        if await writer.put(env) is False:
            return False
        confirmed = digest
        tracker.settle(key, env.source_version)
        return True
    finally:
        tracker.end(key, confirmed, now=now)


def build_mirror_writer_from_settings() -> MirrorWriter | None:
    from app.settings import settings
    if not settings.teams_edge_dynamodb_table:
        return None
    return DynamoMirrorWriter(settings.teams_edge_dynamodb_table, region_name=settings.teams_aws_region,
                              endpoint_url=settings.teams_aws_endpoint_url or None)


async def write_company_row(writer: MirrorWriter, tracker: ChangeTracker | None, row_type: str, customer_code: str,
                            *, company: str | None, payload: dict, as_of: str, now: float,
                            site_id: str | None = None, with_plain: bool = True, source_version: int = 0,
                            min_gap_seconds: float = 0.0, night_id: str | None = None) -> bool:
    """Write a row that holds one company's figures: under the company's key, which the edge
    reads, and under the key without a company, which stays as the way back until the edge has
    switched. With no company (no enabled company in the data space) only the old key is
    written. Whether the old key's row was written.

    ("site_home", "acme", company="701", site_id="BRI") -> CO#701#SITE#BRI#HOME and SITE#BRI#HOME ;
    (company=None) -> SITE#BRI#HOME only ; (with_plain=False, a test space's) -> CO#701#... only ;
    ("site_floor_night", night_id="2026-12-28", with_plain=False) -> CO#701#SITE#BRI#FLOORNIGHT#2026-12-28
    """
    if company:
        keyed = envelope(row_type, customer_code, site_id=site_id, company_id=company, payload=payload,
                         as_of=as_of, now=now, source_version=source_version, night_id=night_id)
        changed = await write_if_changed(writer, tracker, keyed, now=now, min_gap_seconds=min_gap_seconds)
        # a test space can have several companies: one key without a company would hold whichever
        # company was written last, so its rows are written under the company's key only (step 90)
        if not with_plain:
            return changed
    plain = envelope(row_type, customer_code, site_id=site_id, payload=payload, as_of=as_of, now=now,
                     source_version=source_version, night_id=night_id)
    return await write_if_changed(writer, tracker, plain, now=now, min_gap_seconds=min_gap_seconds)
