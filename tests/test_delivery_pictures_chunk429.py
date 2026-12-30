"""Chunk 429: the pictures of one delivery, read from the store the WMS kept them in.

The WMS answers each photo with its address in a cloud file share. With the storage account's key,
kept sealed for the customer, the backend signs a read-only link for one file that lasts minutes,
reads the picture and writes it under the job in parts a row can hold, then the list of what it
fetched. Without a key the command is refused and a look-up says pictures cannot be fetched.
"""
import base64
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete

from app.config.database import async_session
from app.persistence.models.access import AuditEvent
from app.persistence.models.analytics_fact import AnalyticsFact
from app.persistence.models.customer import Customer
from app.persistence.models.tenant_secret import TenantSecret
from app.persistence.models.tenant_site import TenantSite
from app.services.access.people import users
from app.services.teams import commands, delivery_lookup, delivery_pictures, photo_store
from app.services.teams.command_outcome import Refused
from app.services.teams.contracts import Command, QuestionJob
from app.services.teams.mirror import InMemoryMirrorWriter
from tests.company_fixtures import COMPANY, enabled_company

CC = "test_c429"
NOW = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
SUPER = users.Actor.system("superadmin")
STORE = "https://store.file.core.windows.net/share/Packing Photos/"
KEY = base64.b64encode(b"not a real key, only one for a test").decode()
JPEG = bytes([0xFF, 0xD8, 0xFF]) + b"picture"


def test_a_link_is_signed_for_one_file_read_only_and_for_minutes():
    link = photo_store.signed_link(STORE + "35130_1-2.jpg", KEY, now=NOW, minutes=10)
    assert link == ("https://store.file.core.windows.net/share/Packing%20Photos/35130_1-2.jpg"
                    "?sv=2020-02-10&sr=f&sp=r&se=2026-12-30T12%3A10%3A00Z&spr=https&rsct=image%2Fjpeg"
                    "&sig=tDJivgBt8I6LSsvBGy2MsTUxfnJrpjxkN63k%2BIRNg%2FA%3D")
    # another file, another signature: a link opens the one file it was made for
    assert photo_store.signed_link(STORE + "35130_1-3.jpg", KEY, now=NOW).split("sig=")[1] != link.split("sig=")[1]


def test_only_a_file_share_address_names_an_account():
    assert photo_store.account_of(STORE + "a.jpg") == "store"
    assert photo_store.account_of("https://example.org/a.jpg") is None
    assert photo_store.account_of(r"C:\PackingPhotos\a.jpg") is None and photo_store.account_of(None) is None


def _fact(method, *, delivery="35130", hours_ago, warehouse="BRI", item=None, quantity=None, **attributes):
    when = NOW - timedelta(hours=hours_ago)
    return AnalyticsFact(
        id=uuid.uuid4(), customer_code=CC, source_transaction_id=uuid.uuid4(), source_started_at=when,
        source_version_hash=uuid.uuid4().hex[:8], revision=1, event_time=when, business_date=when.date(),
        method=method, status="success", company=COMPANY, warehouse=warehouse, item_number=item,
        delivery_number=delivery, quantity=quantity, user_name="PK1", created_at=when,
        quantity_classification="pick" if method == "ConfirmPickLine" else None, attributes=attributes)


async def _wipe() -> None:
    async with async_session() as db:
        for model in (AnalyticsFact, AuditEvent, TenantSecret):
            await db.execute(delete(model).where(model.customer_code == CC))
        await db.execute(delete(Customer).where(Customer.customer_code == CC))
        await db.commit()


@pytest.fixture(autouse=True)
async def people():
    await _wipe()
    async with async_session() as db:
        db.add(Customer(customer_code=CC, display_name="C429", timezone="Europe/London"))
        await db.flush()
        db.add(enabled_company(CC))
        db.add_all([TenantSite(customer_code=CC, site_id="BRI", name="Brighton", sort_order=1),
                    TenantSite(customer_code=CC, site_id="LON", name="London", sort_order=2)])
        db.add_all([
            _fact("ConfirmPickLine", hours_ago=30, item="102660", quantity="3", OrderNumber="900", OrderLine="10",
                  PackageNumber="35130/1-1"),
            *[_fact("RecordPackingPhoto", hours_ago=29 - n, PackageNumber=f"35130/1-{n + 1}", EmployeeName="Pat Picker",
                    Filename=f"35130_1-{n + 1}.jpg", **{"resp.value": f"{STORE}35130_1-{n + 1}.jpg"}) for n in range(3)],
            # a photo the WMS kept in a folder of its own cannot be read from the file share
            _fact("RecordPackingPhoto", hours_ago=20, PackageNumber="35130/1-9", Filename="35130_1-9.jpg",
                  **{"resp.value": r"C:\PackingPhotos\35130_1-9.jpg"}),
        ])
        await db.commit()
        await users.create_user(db, CC, "u-sup", actor=SUPER, now=NOW, send_welcome=False, change=users.UserChange(
            display_name="Sam", role_code="supervisor", site_ids=("BRI",), all_sites=False))
        await db.commit()
    yield
    await _wipe()


async def _connect() -> None:
    async with async_session() as db:
        await photo_store.set_key(db, CC, "store", KEY)
        await db.commit()


def _job(kind: str, payload: dict) -> QuestionJob:
    return QuestionJob(job_id=f"j-{uuid.uuid4()}", tenant_id="t", customer_code=CC, conversation_id="c",
                       sender_object_id="u-sup", sender_name="u-sup", question=kind, source="tab", site_id="BRI",
                       command=Command(kind=kind, by="u-sup", payload=payload))


def _rows(mirror: InMemoryMirrorWriter, job: QuestionJob, ending: str) -> dict[str, dict]:
    return {sk: json.loads(env.payload_json) for (_pk, sk), env in mirror.items.items()
            if sk.startswith(f"JOB#{job.job_id}") and sk.endswith(ending)}


async def test_the_key_is_kept_sealed_for_its_customer_and_account():
    assert await photo_store.key_for(CC, "store") is None
    await _connect()
    assert await photo_store.key_for(CC, "store") == KEY
    assert await photo_store.key_for(CC, "another") is None and await photo_store.key_for("other_customer", "store") is None
    async with async_session() as db:
        stored = (await db.execute(TenantSecret.__table__.select().where(TenantSecret.customer_code == CC))).all()
    assert len(stored) == 1 and KEY.encode() not in stored[0].ciphertext


async def test_the_pictures_are_read_with_signed_links_and_written_under_the_job():
    await _connect()
    asked: list[str] = []

    async def read(link: str) -> bytes:
        asked.append(link)
        return JPEG + link.split("?")[0][-9:].encode()

    mirror, job = InMemoryMirrorWriter(), _job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"})
    out = await delivery_pictures.run(job, mirror=mirror, now=NOW, read=read)
    assert out.text == "3 pictures of delivery 35130 fetched, 1 could not be"
    # every read used a link signed for that one file, and no key or link is written anywhere
    assert sorted(a.split("?")[0][-13:] for a in asked) == ["35130_1-1.jpg", "35130_1-2.jpg", "35130_1-3.jpg"]
    assert all("sig=" in a and "sp=r" in a for a in asked)
    assert not any("sig=" in env.payload_json or KEY in env.payload_json for env in mirror.items.values())
    (listed,) = _rows(mirror, job, "#PICTURES").values()
    assert [(p["n"], p["file"], p["package"], p["by"], p["parts"], p["bytes"]) for p in listed["pictures"]] == [
        (0, "35130_1-1.jpg", "35130/1-1", "Pat Picker", 1, 19), (1, "35130_1-2.jpg", "35130/1-2", "Pat Picker", 1, 19),
        (2, "35130_1-3.jpg", "35130/1-3", "Pat Picker", 1, 19)]
    assert (listed["site_id"], listed["delivery"], listed["more"]) == ("BRI", "35130", 0)
    assert listed["failed"] == [{"file": "35130_1-9.jpg", "why": "it is not kept in a connected photo store"}]
    first = _rows(mirror, job, "#PICTURE")[f"JOB#{job.job_id}.0.0#PICTURE"]
    assert (first["file"], first["type"], first["parts"]) == ("35130_1-1.jpg", "image/jpeg", 1)
    assert base64.b64decode(first["data"]) == JPEG + b"0_1-1.jpg"


async def test_a_large_picture_is_cut_into_parts_a_row_can_hold():
    await _connect()
    big = JPEG + bytes(1000)

    async def read(link: str) -> bytes:
        return big

    mirror, job = InMemoryMirrorWriter(), _job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"})
    await delivery_pictures.run(job, mirror=mirror, now=NOW, read=read, part_bytes=400)
    (listed,) = _rows(mirror, job, "#PICTURES").values()
    assert listed["pictures"][0]["parts"] == 3
    parts = [_rows(mirror, job, "#PICTURE")[f"JOB#{job.job_id}.0.{part}#PICTURE"] for part in range(3)]
    assert b"".join(base64.b64decode(part["data"]) for part in parts) == big


async def test_a_picture_that_cannot_be_read_is_named_and_the_others_still_arrive():
    await _connect()

    async def read(link: str) -> bytes:
        if "35130_1-2" in link:
            raise photo_store.PhotoStoreError("the photo store answered 404")
        if "35130_1-3" in link:
            return b"<html>not a picture</html>"
        return JPEG

    mirror, job = InMemoryMirrorWriter(), _job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"})
    out = await delivery_pictures.run(job, mirror=mirror, now=NOW, read=read)
    assert out.text == "1 picture of delivery 35130 fetched, 3 could not be"
    (listed,) = _rows(mirror, job, "#PICTURES").values()
    assert [p["file"] for p in listed["pictures"]] == ["35130_1-1.jpg"]
    assert {f["file"]: f["why"] for f in listed["failed"]} == {
        "35130_1-2.jpg": "the photo store answered 404", "35130_1-3.jpg": "what the store sent is not a picture",
        "35130_1-9.jpg": "it is not kept in a connected photo store"}


async def test_only_so_many_pictures_are_fetched_and_the_rest_are_counted():
    await _connect()

    async def read(link: str) -> bytes:
        return JPEG

    mirror, job = InMemoryMirrorWriter(), _job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"})
    await delivery_pictures.run(job, mirror=mirror, now=NOW, read=read, max_pictures=2)
    (listed,) = _rows(mirror, job, "#PICTURES").values()
    assert (len(listed["pictures"]), listed["more"]) == (2, 1)


async def test_without_a_connected_store_or_outside_the_persons_sites_nothing_is_fetched():
    async def read(link: str) -> bytes:
        raise AssertionError("nothing may be read")

    mirror = InMemoryMirrorWriter()
    with pytest.raises(Refused, match="photo store is not connected"):
        await delivery_pictures.run(_job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"}), mirror=mirror, now=NOW, read=read)
    await _connect()
    with pytest.raises(Refused, match="not one of your sites"):
        await delivery_pictures.run(_job("delivery_pictures", {"site_id": "LON", "delivery": "35130"}), mirror=mirror, now=NOW, read=read)
    with pytest.raises(Refused, match="digits"):
        await delivery_pictures.run(_job("delivery_pictures", {"site_id": "BRI", "delivery": "35130; x"}), mirror=mirror, now=NOW, read=read)
    with pytest.raises(Refused, match="no photo"):
        await delivery_pictures.run(_job("delivery_pictures", {"site_id": "BRI", "delivery": "99999"}), mirror=mirror, now=NOW, read=read)
    assert mirror.items == {}


async def test_a_look_up_says_whether_the_pictures_can_be_fetched():
    async def found() -> dict:
        mirror = InMemoryMirrorWriter()
        await delivery_lookup.run(_job("delivery_find", {"site_id": "BRI", "delivery": "35130"}), mirror=mirror, now=NOW)
        (envelope,) = mirror.items.values()
        return json.loads(envelope.payload_json)

    assert (await found())["capabilities"]["pictures"] is False
    await _connect()
    assert (await found())["capabilities"]["pictures"] is True


async def test_it_is_routed_by_the_command_runner_and_refused_on_test_data(monkeypatch):
    assert commands.is_data_action("delivery_pictures")
    seen = []

    async def fake(job):
        seen.append(job.command.kind)
        return "fetched"

    async def live(job):
        return None

    monkeypatch.setattr(delivery_pictures, "run", fake)
    monkeypatch.setattr(commands, "refuse_in_test", live)
    assert await commands.run_command(_job("delivery_pictures", {"site_id": "BRI", "delivery": "35130"})) == "fetched"
    assert seen == ["delivery_pictures"]
