"""The store the WMS keeps its photos in, read with a key that never leaves this process (chunk 429).

The WMS answers each photo with its address in a cloud file share. The storage account's key is
kept sealed per customer in `tenant_secrets`. From it this module signs a read-only link for ONE
file that lasts minutes, and reads the picture over https. A signed link is used once and is never
logged or stored, which is why the read goes through the standard library and not through a
client that logs the addresses it asks for. No SSH is involved.
Used by delivery_pictures.py, and by delivery_lookup.py to say whether pictures can be fetched.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.database import async_session
from app.persistence.models.tenant_secret import TenantSecret
from app.services.secrets import secret_store

KIND = "photo_store_key"
HOST_SUFFIX = ".file.core.windows.net"
#: The storage service version the links are signed for.
LINK_VERSION = "2020-02-10"
#: How long a link opens its file: enough for one read, too short to be worth keeping.
LINK_MINUTES = 10
READ_SECONDS = 20
#: A handheld photo is a few hundred KB; anything far beyond that is not one.
MAX_PICTURE_BYTES = 2_000_000


class PhotoStoreError(RuntimeError):
    """A picture could not be read; the sentence is what the page shows, and names no address."""


def account_of(link: str | None) -> str | None:
    """The storage account a photo's address belongs to, or None when it is not in a file share.

    >>> account_of("https://store.file.core.windows.net/share/a.jpg"), account_of("https://example.org/a.jpg")
    ('store', None)
    """
    host = urllib.parse.urlsplit((link or "").strip()).hostname or ""
    return host[: -len(HOST_SUFFIX)] or None if host.endswith(HOST_SUFFIX) else None


def signed_link(link: str, key: str, *, now: datetime, minutes: int = LINK_MINUTES) -> str:
    """A link that opens exactly this one file, for reading only, over https, for a few minutes.

    ("https://store.file.core.windows.net/share/a.jpg", key, 12:00) -> the same address with
    "?sv=...&sr=f&sp=r&se=...12:10...&spr=https&rsct=image/jpeg&sig=..." ; another file -> another sig
    """
    parts = urllib.parse.urlsplit(link.strip())
    path = urllib.parse.unquote(parts.path)
    expiry = (now.astimezone(timezone.utc) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # Step 1: The text the storage service signs for a file: read only, no start, the expiry, the
    # file itself, no stored policy, any address, https only, the version, and the type to answer with
    to_sign = "\n".join(["r", "", expiry, f"/file/{account_of(link)}{path}", "", "", "https", LINK_VERSION,
                         "", "", "", "", "image/jpeg"])
    signature = base64.b64encode(hmac.new(base64.b64decode(key), to_sign.encode("utf-8"), hashlib.sha256).digest())
    # Step 2: The same fields as the query, so the service can check them against the signature
    query = urllib.parse.urlencode({"sv": LINK_VERSION, "sr": "f", "sp": "r", "se": expiry, "spr": "https",
                                    "rsct": "image/jpeg", "sig": signature.decode()})
    return f"https://{parts.hostname}{urllib.parse.quote(path)}?{query}"


def _owner(account: str) -> str:
    return f"photo_store:{account.lower()}"


async def set_key(db: AsyncSession, customer_code: str, account: str, key: str) -> None:
    """Seal the storage account's key for one customer, replacing an earlier one; the caller commits.

    ("acme", "store", a base64 key) -> stored sealed ; (text that is no key) -> ValueError, nothing stored
    """
    try:
        if len(base64.b64decode(key.strip(), validate=True)) < 16:
            raise ValueError
    except (binascii.Error, ValueError):
        raise ValueError("that is not a storage account key") from None
    await secret_store.put(db, customer_code=customer_code, kind=KIND, owner=_owner(account), plaintext=key.strip())


async def keys_for(customer_code: str, accounts: set[str], *, session_factory=None) -> dict[str, str]:
    """The keys this customer holds for the accounts named, by account. Read through a short open
    session, because the table is app state and not on the data registry's list.

    ("acme", {"store", "other"}) -> {"store": "..."} when only "store" is connected ; (none) -> {}
    """
    owners = {_owner(account): account for account in accounts if account}
    if not owners:
        return {}
    async with (session_factory or async_session)() as db:
        rows = (await db.execute(select(TenantSecret.id, TenantSecret.owner).where(
            TenantSecret.customer_code == customer_code, TenantSecret.kind == KIND,
            TenantSecret.owner.in_(owners)))).all()
        return {owners[owner]: await secret_store.reveal(db, secret_id, customer_code=customer_code)
                for secret_id, owner in rows}


async def key_for(customer_code: str, account: str, *, session_factory=None) -> str | None:
    """The key this customer holds for one account, or None.

    ("acme", "store") -> "..." ; ("acme", "another") -> None ; ("other customer", "store") -> None
    """
    return (await keys_for(customer_code, {account}, session_factory=session_factory)).get(account)


def _get(link: str) -> bytes:
    """Read one signed link, bounded in time and size; a failure says what happened, never where."""
    try:
        with urllib.request.urlopen(urllib.request.Request(link, method="GET"), timeout=READ_SECONDS) as reply:
            data = reply.read(MAX_PICTURE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise PhotoStoreError(f"the photo store answered {error.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise PhotoStoreError("the photo store could not be reached") from None
    if len(data) > MAX_PICTURE_BYTES:
        raise PhotoStoreError("the picture is too large to show")
    return data


async def read_picture(link: str) -> bytes:
    """The bytes behind one signed link, read off the event loop so a slow store holds nobody up.

    (a link the store accepts) -> the picture ; (refused, unreachable or too large) -> PhotoStoreError
    """
    return await asyncio.to_thread(_get, link)
