"""The people of a customer in the eSmart Eye Teams app, from the server (stage D, step 7).

    PYTHONPATH=. venv/bin/python scripts/teams_users.py list tmp-live
    PYTHONPATH=. venv/bin/python scripts/teams_users.py set tmp-live <object id> "Amin Talukder" \\
        --role admin --all-sites --email amin@example.com
    PYTHONPATH=. venv/bin/python scripts/teams_users.py set tmp-live <object id> "Jo Bloggs" \\
        --role supervisor --sites BRI,BIC
    PYTHONPATH=. venv/bin/python scripts/teams_users.py invite tmp-live it.admin@cust.com "IT Admin" \\
        --role admin --all-sites
    PYTHONPATH=. venv/bin/python scripts/teams_users.py welcome tmp-live it.admin@cust.com
    PYTHONPATH=. venv/bin/python scripts/teams_users.py invite-text tmp-live it.admin@cust.com
    PYTHONPATH=. venv/bin/python scripts/teams_users.py deactivate tmp-live <object id>
    PYTHONPATH=. venv/bin/python scripts/teams_users.py matrix tmp-live

`set` creates the user when new and changes them otherwise; it is how the first Admin of a
customer is made at initialisation. Every change is audited as the superadmin and the customer's
access rows are mirrored to the edge at once. The object id is the person's Entra object id, as
the edge logs it (`tab.intake ... sender=`).

`invite` (step 43) needs no object id: the person is pending until their first sign-in to the app
claims the invite. The email must be in the customer's domains, set on its tenant binding
(`PUT /api/v1/teams/bindings/<tenant>` with `email_domains`); invites expire after
TEAMS_INVITE_DAYS (7).

Since chunk 268 nobody installs eSmart Eye for anyone: people add it from an install link. `invite`
prints the invite message with the link (TEAMS_CATALOG_APP_ID must be set) for the developer to
email, and records it as sent; `invite-text` prints it again for anyone. A new active user (`set`)
and a restored one get the welcome bell if they have the app; the script waits up to two minutes
for it (`--no-wait` skips that, `--no-welcome` sends none). `welcome` sends a refused one again.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config.database import async_session, engine  # noqa: E402
from app.services import access  # noqa: E402
from app.services.teams.mirror import build_mirror_writer_from_settings  # noqa: E402
from app.settings import settings  # noqa: E402


async def list_users(customer_code: str) -> None:
    async with async_session() as db:
        rows = await access.list_users(db, customer_code)
        if not rows:
            print(f"no users for {customer_code}")
        for user in rows:
            record = await access.record_for_user(db, user)
            sites = "all sites" if user.all_sites else ", ".join(record.site_ids) or "no sites"
            who = user.object_id or f"(invited {user.email})"
            print(f"{who}  {user.display_name!r}  {user.role_code}  {user.status}  {sites}")


#: How long the script waits for the consumer to hand a welcome to the edge and hear back.
WELCOME_WAIT_SECONDS = 120


async def set_user(customer_code: str, object_id: str, name: str, *, role: str, email: str | None,
                   all_sites: bool, sites: list[str] | None, actor: str,
                   send_welcome: bool = True) -> object:
    change = access.UserChange(display_name=name, email=email, role_code=role, all_sites=all_sites,
                              site_ids=tuple(sites) if sites is not None else None, status="active")
    async with async_session() as db:
        try:
            if await access.get_user(db, customer_code, object_id) is None:
                user = await access.create_user(db, customer_code, object_id, change=change,
                                               actor=access.Actor.system(actor),
                                               send_welcome=send_welcome)
                verb = "created"
            else:
                user = await access.update_user(db, customer_code, object_id, change=change,
                                               actor=access.Actor.system(actor),
                                               send_welcome=send_welcome)
                verb = "updated"
            await db.commit()
        except ValueError as exc:
            raise SystemExit(f"refused: {exc}")
        await _mirror(db, customer_code)
    print(f"{verb} {object_id} as {role} for {customer_code}")
    return user


async def invite(customer_code: str, email: str, name: str, *, role: str, all_sites: bool,
                 sites: list[str] | None, actor: str) -> object:
    change = access.UserChange(display_name=name, role_code=role, all_sites=all_sites,
                              site_ids=tuple(sites) if sites is not None else None)
    async with async_session() as db:
        try:
            user = await access.invite_user(db, customer_code, email, change=change,
                                           actor=access.Actor.system(actor))
            await db.commit()
        except ValueError as exc:
            raise SystemExit(f"refused: {exc}")
        await _mirror(db, customer_code)
    print(f"invited {user.email} as {role} for {customer_code}; pending until their first sign-in")
    return user


async def resend_welcome(customer_code: str, person: str, *, actor: str) -> object:
    """Send one person's refused or failed welcome again, found by object id or email."""
    async with async_session() as db:
        user = (await access.get_user_by_email(db, customer_code, person) if "@" in person
                else await access.get_user(db, customer_code, person))
        if user is None:
            raise SystemExit(f"refused: no user {person!r} for {customer_code}")
        try:
            await access.resend_welcome(db, user, actor=access.Actor.system(actor),
                                 now=datetime.now(timezone.utc))
            await db.commit()
        except ValueError as exc:
            raise SystemExit(f"refused: {exc}")
        await _mirror(db, customer_code)
    print(f"welcome queued again for {user.display_name}")
    return user


async def invite_text(customer_code: str, person: str, *, actor: str) -> None:
    """Print one person's invite message with the install link, and record it as sent."""
    if not settings.teams_catalog_app_id:
        raise SystemExit("TEAMS_CATALOG_APP_ID is not set: the org catalogue's App ID of the Teams "
                         "app (Teams admin centre > Manage apps > the app > App ID)")
    async with async_session() as db:
        user = (await access.get_user_by_email(db, customer_code, person) if "@" in person
                else await access.get_user(db, customer_code, person))
        if user is None or not user.email:
            raise SystemExit(f"refused: no user with an email for {person!r} in {customer_code}")
        try:
            link = await access.install_link_for(db, customer_code, user.email,
                                                 app_id=settings.teams_catalog_app_id)
        except ValueError as exc:
            raise SystemExit(f"refused: {exc}")
        await access.record_install_link_sent(db, user, actor=access.Actor.system(actor),
                                              now=datetime.now(timezone.utc))
        await db.commit()
        await _mirror(db, customer_code)
    print(f"send this to {user.display_name} <{user.email}>:\n\n{access.invite_text(link)}\n")


async def wait_for_welcome(customer_code: str, user_id) -> None:
    """Print what became of a person's newest welcome once the consumer has delivered it."""
    deadline = time.monotonic() + WELCOME_WAIT_SECONDS
    print("waiting for the welcome bell (the consumer delivers within a minute) ...")
    while True:
        async with async_session() as db:
            shown = (await access.latest_welcomes(db, customer_code)).get(user_id)
        if shown is None:
            print("no welcome was queued")
            return
        if shown["status"] != "queued" or shown.get("reason"):
            break
        if time.monotonic() > deadline:
            print("still queued after two minutes: is fastapirag-teams-consumer running?")
            return
        await asyncio.sleep(3)
    if shown["status"] == "sent":
        print(f"bell accepted by Microsoft at {shown['at']}; the edge log says whether the app was added")
    elif shown["status"] == "queued":
        print(f"not yet: {shown['reason']} (tried again on the next pass)")
    else:
        print(f"bell {shown['status']}: {shown['reason']}")


async def deactivate(customer_code: str, object_id: str, *, actor: str) -> None:
    async with async_session() as db:
        try:
            await access.update_user(db, customer_code, object_id,
                                    change=access.UserChange(status="deactivated"),
                                    actor=access.Actor.system(actor))
            await db.commit()
        except ValueError as exc:
            raise SystemExit(f"refused: {exc}")
        await _mirror(db, customer_code)
    print(f"deactivated {object_id} for {customer_code}")


async def show_matrix(customer_code: str) -> None:
    async with async_session() as db:
        payload = await access.roles_payload(db, customer_code)
        await db.commit()
    roles = [r["code"] for r in payload["roles"]]
    print("capability".ljust(18) + "".join(r.ljust(14) for r in roles))
    for cap in payload["capabilities"]:
        cells = payload["matrix"][cap["code"]]
        print(cap["code"].ljust(18) + "".join(cells[r].ljust(14) for r in roles))


async def _mirror(db, customer_code: str) -> None:
    """Mirror the customer's access rows now; a failure is a line, never a crash, because the row
    is already saved and the consumer's sweep mirrors it within a minute anyway."""
    mirror = build_mirror_writer_from_settings()
    if mirror is None:
        print("(no mirror table configured; the consumer's sweep writes the edge rows)")
        return
    try:
        written = await access.mirror_customer(db, mirror, customer_code)
        await db.commit()
    except Exception as exc:  # noqa: BLE001 - the shell may lack the service's AWS credentials
        print(f"saved; not mirrored from this shell ({type(exc).__name__}: {str(exc)[:120]}). "
              "The consumer's sweep mirrors it within a minute.")
        return
    print(f"mirrored {written} access row(s) to the edge")


def _welcome_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--no-welcome", action="store_true", help="no welcome bell")
    p.add_argument("--no-wait", action="store_true", help="do not wait for the welcome's delivery")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("list", help="the customer's users")
    p.add_argument("customer_code")
    p = sub.add_parser("set", help="create or change one user")
    p.add_argument("customer_code")
    p.add_argument("object_id")
    p.add_argument("name")
    p.add_argument("--role", required=True)
    p.add_argument("--email")
    p.add_argument("--all-sites", action="store_true")
    p.add_argument("--sites", help="comma-separated site ids, e.g. BRI,BIC")
    p.add_argument("--actor", default="superadmin")
    _welcome_flags(p)
    p = sub.add_parser("invite", help="invite one person by email and print their install link")
    p.add_argument("customer_code")
    p.add_argument("email")
    p.add_argument("name")
    p.add_argument("--role", required=True)
    p.add_argument("--all-sites", action="store_true")
    p.add_argument("--sites", help="comma-separated site ids, e.g. BRI,BIC")
    p.add_argument("--actor", default="superadmin")
    p = sub.add_parser("welcome", help="send a refused or failed welcome bell again")
    p.add_argument("customer_code")
    p.add_argument("person", help="object id, or email for a pending invite")
    p.add_argument("--actor", default="superadmin")
    p.add_argument("--no-wait", action="store_true", help="do not wait for the delivery")
    p = sub.add_parser("invite-text", help="print a person's invite message with the install link")
    p.add_argument("customer_code")
    p.add_argument("person", help="object id, or email")
    p.add_argument("--actor", default="superadmin")
    p = sub.add_parser("deactivate", help="switch one user off")
    p.add_argument("customer_code")
    p.add_argument("object_id")
    p.add_argument("--actor", default="superadmin")
    p = sub.add_parser("matrix", help="the customer's matrix")
    p.add_argument("customer_code")
    args = parser.parse_args()

    async def run() -> None:
        try:
            if args.command == "list":
                await list_users(args.customer_code)
            elif args.command == "set":
                sites = [s.strip() for s in args.sites.split(",") if s.strip()] if args.sites else None
                user = await set_user(args.customer_code, args.object_id, args.name, role=args.role,
                                      email=args.email, all_sites=args.all_sites, sites=sites,
                                      actor=args.actor, send_welcome=not args.no_welcome)
                if not (args.no_welcome or args.no_wait):
                    await wait_for_welcome(args.customer_code, user.id)
            elif args.command == "invite":
                sites = [s.strip() for s in args.sites.split(",") if s.strip()] if args.sites else None
                await invite(args.customer_code, args.email, args.name, role=args.role,
                             all_sites=args.all_sites, sites=sites, actor=args.actor)
                await invite_text(args.customer_code, args.email, actor=args.actor)
            elif args.command == "welcome":
                user = await resend_welcome(args.customer_code, args.person, actor=args.actor)
                if not args.no_wait:
                    await wait_for_welcome(args.customer_code, user.id)
            elif args.command == "invite-text":
                await invite_text(args.customer_code, args.person, actor=args.actor)
            elif args.command == "deactivate":
                await deactivate(args.customer_code, args.object_id, actor=args.actor)
            elif args.command == "matrix":
                await show_matrix(args.customer_code)
        finally:
            await engine.dispose()

    asyncio.run(run())


if __name__ == "__main__":
    main()
