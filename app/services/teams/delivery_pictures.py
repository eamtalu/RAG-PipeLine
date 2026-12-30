"""Fetching the pictures of one delivery, for the finder of the Teams Deliveries page (chunk 429).

`delivery_pictures` {site_id, delivery, days}: reads the delivery's photo records, signs a
read-only link for each picture kept in a connected photo store (photo_store.py), reads it, and
writes it under the job in parts a row can hold (`delivery_picture`), then the list of what was
fetched (`delivery_pictures`), which the edge reads for the overlay. Whoever may see the site may
ask. It changes nothing in the data and keeps nothing: the rows expire within the hour. Refused on
test data and where no photo store is connected. Routed by app/services/teams/commands.py.
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime, timedelta, timezone
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from app.config.database import async_session
from app.persistence.repositories.customer_repository import get_customer_timezone
from app.services.teams import delivery_lookup, delivery_one, photo_store
from app.services.teams.command_outcome import CommandOutcome, Refused
from app.services.teams.contracts import QuestionJob
from app.services.teams.mirror import MirrorWriter, build_mirror_writer_from_settings, envelope
from app.services.teams.sites import company_reader

logger = logging.getLogger(__name__)

KINDS = ("delivery_pictures",)
LIST_ROW = "delivery_pictures"
PART_ROW = "delivery_picture"
#: More than any delivery of the sample had (45); the rest are counted, never fetched silently.
MAX_PICTURES = 60
#: A row holds 400 KB and base64 adds a third, so a part is this much of the picture.
PART_BYTES = 240_000
#: How many pictures are read at the same time, so one look-up is never a burst on the store.
AT_ONCE = 4
JPEG = b"\xff\xd8\xff"
NOT_CONNECTED = "it is not kept in a connected photo store"


async def _read_all(photos: list[dict], keys: dict[str, str], now: datetime,
                    read: Callable[[str], Awaitable[bytes]]) -> list[bytes | str]:
    """Each photo's picture, or the sentence that says why it could not be read, in the same order.

    (three photos, the second refused by the store) -> [bytes, "the photo store answered 404", bytes]
    """
    gate = asyncio.Semaphore(AT_ONCE)

    async def one(photo: dict) -> bytes | str:
        async with gate:
            try:
                data = await read(photo_store.signed_link(photo["link"], keys[photo_store.account_of(photo["link"])], now=now))
            except photo_store.PhotoStoreError as fault:
                return str(fault)
        return data if data[:3] == JPEG else "what the store sent is not a picture"

    return list(await asyncio.gather(*(one(photo) for photo in photos)))


async def run(job: QuestionJob, *, session_factory=None, mirror: MirrorWriter | None = None, now: datetime | None = None,
              read: Callable[[str], Awaitable[bytes]] | None = None, max_pictures: int = MAX_PICTURES,
              part_bytes: int = PART_BYTES) -> CommandOutcome:
    """Fetch the pictures of one delivery for the job's sender and write them under the job; the
    line the page shows.

    (supervisor of BRI: 35130, store connected) -> "3 pictures of delivery 35130 fetched", the rows
    JOB#<job>.<n>.<part>#PICTURE and JOB#<job>#PICTURES ; (no store connected, or their LON) -> Refused
    """
    command = job.command
    if command is None or command.kind not in KINDS:
        raise ValueError("the job carries no request for pictures")
    site_id, delivery, days = delivery_lookup.asked_of(command.payload)
    writer = mirror if mirror is not None else build_mirror_writer_from_settings()
    if writer is None:
        raise Refused("the pictures cannot be shown: the page store is not set up on this server")
    factory = session_factory or async_session
    now = now or datetime.now(timezone.utc)
    # Step 1: The photo records of the delivery, read with the same checks and the same scope as
    # the look-up, so pictures are never a way around the site or the company
    async with factory() as db:
        site = await delivery_lookup.site_for(db, job, site_id)
        tz = ZoneInfo(await get_customer_timezone(db, job.customer_code))
        local_now = now.astimezone(tz)
        async with company_reader(db, job.customer_code, site=site, session_factory=factory) as reader:
            facts, _ = await delivery_lookup.facts_of(reader, job.customer_code, site, delivery, local_now - timedelta(days=days))
    holding = delivery_one.sites_holding(facts)
    shown = holding[0] if holding else None
    photos = delivery_one.photos_of([f for f in facts if f["site_id"] == shown], shown, tz) if shown else []
    if not photos:
        raise Refused(f"no photo of delivery {delivery} in the past {days} days")
    # Step 2: Only pictures kept in a store this customer has connected can be read; without any
    # connected store there is nothing to do, and saying so beats an empty list
    keys = await photo_store.keys_for(job.customer_code, {photo_store.account_of(p["link"]) for p in photos},
                                      session_factory=factory)
    if not keys:
        raise Refused("the pictures cannot be fetched: the photo store is not connected for this customer")
    readable = [p for p in photos if photo_store.account_of(p["link"]) in keys]
    failed = [{"file": p["file"], "why": NOT_CONNECTED} for p in photos if p not in readable]
    wanted = readable[:max_pictures]
    results = await _read_all(wanted, keys, now, read or photo_store.read_picture)
    # Step 3: Write each picture in parts a row can hold, then the list, because the list is what
    # tells the page that every part before it is there
    pictures: list[dict] = []
    for photo, result in zip(wanted, results):
        if isinstance(result, str):
            failed.append({"file": photo["file"], "why": result})
            continue
        number = len(pictures)
        parts = [result[start:start + part_bytes] for start in range(0, len(result), part_bytes)]
        for part, chunk in enumerate(parts):
            await writer.put(envelope(PART_ROW, job.customer_code, job_id=f"{job.job_id}.{number}.{part}", as_of=local_now.isoformat(),
                                      now=now.timestamp(), payload={"file": photo["file"], "type": "image/jpeg", "parts": len(parts),
                                                                    "data": base64.b64encode(chunk).decode("ascii")}))
        pictures.append({"n": number, "file": photo["file"], "package": photo["package"], "at": photo["at"], "by": photo["by"],
                         "bytes": len(result), "parts": len(parts)})
    listed = {"as_of": local_now.isoformat(), "site_id": shown, "delivery": delivery, "days": days, "pictures": pictures,
              "failed": failed, "more": max(0, len(readable) - max_pictures)}
    await writer.put(envelope(LIST_ROW, job.customer_code, job_id=job.job_id, payload=listed, as_of=listed["as_of"],
                              now=now.timestamp()))
    logger.info("delivery_pictures.done customer=%s site=%s fetched=%s failed=%s bytes=%s", job.customer_code, shown,
                len(pictures), len(failed), sum(p["bytes"] for p in pictures))
    line = f"{len(pictures)} {'picture' if len(pictures) == 1 else 'pictures'} of delivery {delivery} fetched"
    return CommandOutcome(f"{line}, {len(failed)} could not be" if failed else line)
