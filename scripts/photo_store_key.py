"""Connect a customer's photo store: seal the storage account's key for that customer.

    PYTHONPATH=. venv/bin/python scripts/photo_store_key.py <customer_code> <account> < key
    PYTHONPATH=. venv/bin/python scripts/photo_store_key.py <customer_code> <account> --forget

The key is read from standard input and never taken as an argument, so it reaches neither the
shell's history nor the list of running programs, and nothing of it is printed. It is stored
sealed in `tenant_secrets` (app/services/teams/photo_store.py); from then on the delivery finder
can fetch that customer's pictures. `--forget` removes it again. Safe to repeat.
"""

from __future__ import annotations

import asyncio
import sys

from sqlalchemy import select

from app.config.database import async_session
from app.persistence.models.customer import Customer
from app.services.secrets import secret_store
from app.services.teams import photo_store

USAGE = "usage: photo_store_key.py <customer_code> <account> [--forget]   (the key comes on standard input)"


async def run(customer_code: str, account: str, *, is_forgetting: bool, key: str) -> int:
    """Store or remove the key; 0 when done, 1 with one line of why when not.

    ("acme", "store", key on stdin) -> 0 "connected" ; (an unknown customer) -> 1 ; (--forget) -> 0 "forgotten"
    """
    async with async_session() as db:
        if await db.scalar(select(Customer.customer_code).where(Customer.customer_code == customer_code)) is None:
            print(f"no customer {customer_code!r} here; nothing stored")
            return 1
        if is_forgetting:
            removed = await secret_store.delete_for_owner(db, customer_code=customer_code, owner=photo_store._owner(account))
            await db.commit()
            print(f"{customer_code}: the key of account {account} is forgotten" if removed else f"{customer_code}: no key was stored")
            return 0
        try:
            await photo_store.set_key(db, customer_code, account, key)
        except ValueError as fault:
            print(f"{fault}; nothing stored")
            return 1
        await db.commit()
    print(f"{customer_code}: the photo store of account {account} is connected")
    return 0


def main(argv: list[str]) -> int:
    names = [arg for arg in argv if not arg.startswith("--")]
    if len(names) != 2 or any(arg != "--forget" for arg in argv if arg.startswith("--")):
        print(USAGE)
        return 2
    is_forgetting = "--forget" in argv
    return asyncio.run(run(names[0], names[1], is_forgetting=is_forgetting, key="" if is_forgetting else sys.stdin.read()))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
