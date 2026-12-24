"""The business dictionary from the server: publisher grants and the life of a metric definition.

    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py grant <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py revoke <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py seed --as <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py list
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py approve fill_rate 1 --as <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py publish fill_rate 1 --as <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py block fill_rate 1 "why" \\
        --as <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py map fill_rate 2 <space>... \\
        --as <object id>
    PYTHONPATH=. venv/bin/python scripts/business_dictionary.py list --customer <space>

`grant` gives a person the Data Publisher role for shared definitions ("*"); during the pilot only
the owner holds it (owner, 22 Dec 2026). Server access is the trust root for grants, as it is for
`teams_users.py set`. The object id is the person's Entra object id. `seed` writes the code's
proposed definitions (app/services/business_dictionary/seed.py) as drafts: a new key gets v1, a
changed draft is updated, and a changed approved or published version gets a new draft beside it;
nothing is served until it is approved and published. `map` (chunk 425) serves a definition
version from the one builder that computes it in each data space named, for every site, with
precedence 1, and does nothing where that mapping is already published; `list --customer` also
shows that space's published mappings.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone

from app.services.business_dictionary import mappings
from app.services.business_dictionary import metrics as dictionary
from app.services.business_dictionary.seed import SEED


async def seed(by: str) -> list[str]:
    """Bring each proposed definition into the dictionary as a draft: a new key gets v1, a draft
    that differs from the code's proposal is updated, and an approved, published or blocked
    version that differs gets a new draft version beside it (review of chunk 419), so a changed
    formula always waits for a Data Publisher and the version served never changes meaning.

    (empty dictionary) -> ["fill_rate v1", ...] ; (run again) -> [] ; (fill_rate v1 published
    with the earlier formula) -> ["fill_rate v2"] ; (fill_rate v1 still a draft) ->
    ["fill_rate v1 updated"]
    """
    written = []
    for draft in SEED:
        latest = await dictionary.latest(draft.key)
        if latest is not None and dictionary.matches(latest, draft):
            continue
        if latest is not None and latest.status == dictionary.DRAFT:
            await dictionary.update_draft(draft.key, latest.version, draft, by=by)
            written.append(f"{draft.key} v{latest.version} updated")
            continue
        number = await dictionary.create_draft(draft, by=by, now=datetime.now(timezone.utc))
        written.append(f"{draft.key} v{number}")
    return written


async def main(args: argparse.Namespace) -> None:
    """Run one command and print what it did."""
    now = datetime.now(timezone.utc)
    if args.command == "grant":
        await dictionary.grant_publisher(args.principal, scope=dictionary.SHARED,
                                         granted_by="server operator", now=now)
        print(f"Data Publisher (shared) granted to {args.principal}")
    elif args.command == "revoke":
        await dictionary.revoke_publisher(args.principal, scope=dictionary.SHARED, now=now)
        print(f"Data Publisher (shared) revoked for {args.principal}")
    elif args.command == "seed":
        print("drafts written:", ", ".join(await seed(args.as_)) or "none")
    elif args.command == "list":
        for metric in await dictionary.published_metrics():
            print(f"{metric.key} v{metric.version} published by {metric.published_by}")
            if args.customer:
                # only the mappings bound to this version cover it (Codex P14)
                for view in await mappings.published_views(args.customer, metric.key):
                    if view.metric_version != metric.version:
                        continue
                    print(f"  {args.customer}: from {view.source_key} ({view.adapter}), "
                          f"mapping v{view.version}, precedence {view.precedence}")
    elif args.command in ("approve", "publish"):
        step = dictionary.approve if args.command == "approve" else dictionary.publish
        await step(args.key, args.version, by=args.as_, now=now)
        print(f"{args.key} v{args.version} {args.command}d")
    elif args.command == "map":
        for line in await mappings.map_to_builder(args.key, args.version, args.spaces,
                                                  by=args.as_, now=now):
            print(line)
    elif args.command == "block":
        await dictionary.block(args.key, args.version, reason=args.reason, by=args.as_, now=now)
        print(f"{args.key} v{args.version} blocked")


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("grant", "revoke"):
        commands.add_parser(name).add_argument("principal")
    commands.add_parser("seed").add_argument("--as", dest="as_", required=True)
    commands.add_parser("list").add_argument("--customer")
    for name in ("approve", "publish"):
        step = commands.add_parser(name)
        step.add_argument("key")
        step.add_argument("version", type=int)
        step.add_argument("--as", dest="as_", required=True)
    blocking = commands.add_parser("block")
    blocking.add_argument("key")
    blocking.add_argument("version", type=int)
    blocking.add_argument("reason")
    blocking.add_argument("--as", dest="as_", required=True)
    mapping = commands.add_parser("map")
    mapping.add_argument("key")
    mapping.add_argument("version", type=int)
    mapping.add_argument("spaces", nargs="+")
    mapping.add_argument("--as", dest="as_", required=True)
    return parser.parse_args(argv)


if __name__ == "__main__":
    asyncio.run(main(parse()))
