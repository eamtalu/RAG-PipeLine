"""Dry run: two check triggers in place of a legacy group, over the last days. Reads only; sends nothing.

    PYTHONPATH=. venv/bin/python scripts/preview_trigger_replacement.py tmp-live \
        --group StockController --channel stock-info --owner "Amin Talukder" --days 5

The replacement (owner, 6 Dec 2026): "Counts match the system · High only" and "No item is short again
and again · Medium or higher", Any day, all sites, Post to Teams on the channel, Notify me off. Prints
what they would post after the shared cap of five an hour, issue by issue against what the group did,
the busiest hour, the web app alerts per minute on each channel with the trigger cards added, and what
the owner still needs before the cutover. Plain SQL only, so it runs before the Phase 4 migrations.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import text

try:
    from app.services.triggers import preview
except ImportError:  # copied next to this script on a server that does not have the module yet
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import preview  # type: ignore[no-redef]

from app.config.database import async_session

APP_EVENT_TYPES = ("advisory", "advisory_cap", "advisory_summary", "schedule", "trigger", "trigger_cap",
                   "trigger_summary")


async def _rows(db, sql: str, **params) -> list:
    return list((await db.execute(text(sql), params)).all())


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("customer")
    parser.add_argument("--group", default="StockController")
    parser.add_argument("--channel", default="stock-info")
    parser.add_argument("--owner", default="Amin Talukder")
    parser.add_argument("--days", type=int, default=5)
    parser.add_argument("--until", help="end of the window, a UTC date (YYYY-MM-DD); default now. Whole days make "
                                        "two runs give the same counts")
    args = parser.parse_args()
    now = (datetime.fromisoformat(args.until).replace(tzinfo=timezone.utc) if args.until
           else datetime.now(timezone.utc))
    since = now - timedelta(days=args.days)
    async with async_session() as db:
        # Step 1: The group, its channels and what its ledger says it did with each issue
        (group,) = await _rows(db, "select id, topics, min_severity, max_per_hour, company, all_sites from "
                                   "notification_groups where customer_code = :c and name = :n",
                               c=args.customer, n=args.group)
        group_channels = [r[0] for r in await _rows(
            db, "select c.name from notification_group_channels gc join customer_notification_channels c "
                "on c.id = gc.channel_id where gc.group_id = :g order by 1", g=group.id)]
        # What reached the channel, not the ledger: a returning issue gets a second ledger line and uses
        # a cap slot, but its card has the same outbox key, so the channel saw each issue once
        delivered = {k.split(":", 1)[1] for (k,) in await _rows(
            db, "select distinct e.dedup_key from notification_events e join notification_deliveries d on "
                "d.event_id = e.id join customer_notification_channels c on c.id = d.channel_id where "
                "e.customer_code = :c and e.event_type = 'advisory' and c.name = :ch and e.created_at >= :s and e.created_at < :u",
            c=args.customer, ch=args.channel, s=since, u=now)}
        held = {str(a) for (a,) in await _rows(
            db, "select distinct advisory_id from advisory_announcements where group_id = :g and advisory_id "
                "is not null and at >= :s and at < :u and status = 'held'", g=group.id, s=since, u=now)}
        repeats = (await _rows(db, "select count(*) from (select advisory_id from advisory_announcements where "
                                   "group_id = :g and advisory_id is not null and at >= :s and at < :u group by 1 having "
                                   "count(*) > 1) t", g=group.id, s=since, u=now))[0][0]
        ledger = {a: "held" for a in held - delivered} | {a: "sent" for a in delivered}
        # the raw ledger, for the reconciliation: lines and distinct issues per status
        raw = {st: (n, d) for st, n, d in await _rows(
            db, "select status, count(*), count(distinct advisory_id) from advisory_announcements where group_id = :g "
                "and advisory_id is not null and at >= :s and at < :u group by 1", g=group.id, s=since, u=now)}
        tz = ZoneInfo((await _rows(db, "select timezone from customers where customer_code = :c",
                                   c=args.customer))[0][0] or "UTC")
        issues = [preview.Issue(str(i), k, sev, co, site, title, at, opened) for i, k, sev, co, site, title, at, opened
                  in await _rows(
            db, "select id, kind, severity, company, site_id, title, notified_at, opened_at from advisories where "
                "customer_code = :c and notified_at >= :s and notified_at < :u and kind in ('count_gap', 'chronic_short') "
                "order by notified_at", c=args.customer, s=since, u=now)]
        # Step 2: The two triggers, simulated with their shared cap
        specs = [preview.TriggerSpec("counts_match", "high", company=group.company),
                 preview.TriggerSpec("short_again", "medium", company=group.company)]
        # issues whose card reached the channel before the window: firing skips them as "already posted"
        earlier = {k.split(":", 1)[1] for (k,) in await _rows(
            db, "select distinct e.dedup_key from notification_events e join notification_deliveries d on "
                "d.event_id = e.id join customer_notification_channels c on c.id = d.channel_id where "
                "e.customer_code = :c and e.event_type = 'advisory' and c.name = :ch and e.created_at < :s",
            c=args.customer, ch=args.channel, s=since)}
        outcomes = preview.simulate(issues, specs, weekday_of=lambda i: i.notified_at.astimezone(tz).weekday(),
                                    already={i.id for i in issues} & earlier)
        diff = preview.compare(outcomes, ledger)
        # Step 3: Web app alerts per channel and minute, with the trigger cards added on the channel
        web = [(name, at) for name, at in await _rows(
            db, "select c.name, coalesce(d.delivered_at, e.created_at) from notification_deliveries d join "
                "notification_events e on e.id = d.event_id join customer_notification_channels c on c.id = "
                "d.channel_id where e.customer_code = :c and e.created_at >= :s and e.created_at < :u and e.event_type <> all(:app)",
            c=args.customer, s=since, u=now, app=list(APP_EVENT_TYPES))]
        enabled = [r[0] for r in await _rows(db, "select name from customer_notification_channels where "
                                                 "customer_code = :c and enabled order by 1", c=args.customer)]
        owner = await _rows(db, "select object_id, role_code, status, all_sites from teams_users where customer_code"
                                " = :c and display_name = :n", c=args.customer, n=args.owner)
        has_posters = bool(await _rows(db, "select 1 from information_schema.tables where table_name = "
                                           "'notification_channel_posters'"))
    cards = [o.issue.notified_at for o in outcomes if o.post == "sent"]

    # Step 4: The report
    print(f"DRY RUN, nothing sent, nothing written · {args.customer} · last {args.days} days · {now:%d %b %H:%M} UTC")
    print(f"\nStockController: topics {group.topics}, {group.min_severity} and up, cap {group.max_per_hour}/hour, "
          f"company {group.company}, all sites {group.all_sites}, channels {group_channels}")
    old = Counter(ledger.values())
    new = Counter(o.post for o in outcomes if o.post != "none")
    print(f"  group:    sent {old['sent']} cards that reached {args.channel}, held {old['held']} "
          f"({repeats} issues came back and were logged again; their second card was dropped as a duplicate)")
    print(f"  triggers: sent {new['sent']}, held {new['held']} (posting to {args.channel})")
    print(f"  busiest hour: group {_busiest(ledger, issues)} sent ; triggers {preview.max_sent_in_an_hour(outcomes)} "
          f"sent (cap {preview.CAP_PER_HOUR}, shared by both triggers)")
    for kind, label in (("count_gap", "Counts match the system"), ("chronic_short", "No item is short again")):
        by = Counter((o.issue.severity, o.post) for o in outcomes if o.issue.kind == kind)
        print(f"  {label}: " + ", ".join(f"{sev} {post} {n}" for (sev, post), n in sorted(by.items())))
    print("\nIssue by issue (only where old and new differ):")
    for key, label in (("now_sent", "now sent, group did not send"), ("now_held", "now held, group sent or skipped"),
                       ("no_longer", "group sent or held, triggers would not")):
        rows = diff.get(key, [])
        print(f"  {label}: {len(rows)}")
        for o in rows[:12]:
            print(f"    {o.issue.notified_at.astimezone(tz):%a %d %H:%M} {o.issue.kind} {o.issue.severity} "
                  f"{o.issue.site_id} · group {ledger.get(o.issue.id, 'none')} · triggers {o.post}")
        if len(rows) > 12:
            print(f"    ... {len(rows) - 12} more")
    print(f"  identical: {len(diff.get('same', []))} ; taken by neither: {len(diff.get('neither', []))}")
    print("  note: severity is today's; a group card about an issue that is Medium now was High when sent")
    _reconcile(issues, outcomes, ledger, raw, delivered, held)
    print("\nWeb app alerts (Error Alert, Notify team, rollups) per channel, with trigger cards added:")
    print(f"  enabled channels now: {enabled} (all keep web app alerts after the migration)")
    for name in sorted({n for n, _ in web}):
        stats = preview.busiest_minutes(web, cards if name == args.channel else [], channel=name)
        print(f"  {name}: {sum(1 for n, _ in web if n == name)} web alerts ; busiest minute web {stats['max_web']}, "
              f"trigger cards {stats['max_cards']}, both {stats['max_both']} of {preview.CHANNEL_PER_MINUTE} ; "
              f"minutes a web alert would wait: {stats['web_delayed_minutes']}")
    print(f"\nOwner {args.owner}: " + (f"role {owner[0][1]}, {owner[0][2]}, all sites {owner[0][3]}" if owner else "NOT FOUND"))
    print("  needed before cutover: the role's 'Post to Teams channels' on; on stock-info's posters; stock-info set "
          f"to company {group.company}, all sites" + ("" if has_posters else " (Phase 4 migration not applied yet)"))


def _reconcile(issues: list, outcomes: list, ledger: dict, raw: dict, delivered: set, held: set) -> None:
    """Every count tied back to its source: the ledger's lines, the cards delivered, and one cell per issue."""
    print("\nReconciliation")
    sent_lines, sent_issues = raw.get("sent", (0, 0))
    held_lines, held_issues = raw.get("held", (0, 0))
    print(f"  group ledger: {sent_lines} 'sent' lines for {sent_issues} issues, {held_lines} 'held' lines for {held_issues} issues")
    print(f"  cards that reached the channel: {len(delivered)} issues (one card each; a repeat's card is dropped by the outbox)")
    print(f"  'sent' issues with no card: {sent_issues - len(delivered & {a for a in ledger if ledger[a] == 'sent'} ) if sent_issues else 0} "
          f"(their card was sent before the window, so the repeat was dropped)")
    print(f"  held and later delivered in the window, counted as sent: {len(held & delivered)}")
    by_kind = Counter((i.kind, i.severity) for i in issues)
    print(f"  issues in the window: {len(issues)} = " + ", ".join(f"{k} {sev} {n}" for (k, sev), n in sorted(by_kind.items())))
    table = preview.crosstab(outcomes, ledger)
    print("                    triggers: sent   held  already   none   total")
    for g in preview.OUTCOME_ORDER:
        row = [table[(g, t)] for t in preview.TRIGGER_ORDER]
        print(f"    group {g:<5}            {row[0]:>6} {row[1]:>6} {row[2]:>8} {row[3]:>6} {sum(row):>7}")
    cols = [sum(table[(g, t)] for g in preview.OUTCOME_ORDER) for t in preview.TRIGGER_ORDER]
    print(f"    total                  {cols[0]:>6} {cols[1]:>6} {cols[2]:>8} {cols[3]:>6} {sum(cols):>7}")
    beyond = preview.outside(ledger, outcomes)
    print(f"  the group's issues outside this list (another kind or announced before the window): "
          f"sent {beyond.get('sent', 0)}, held {beyond.get('held', 0)}")
    assert sum(cols) == len(issues), "every issue is in exactly one cell"
    assert sum(table[("sent", t)] for t in preview.TRIGGER_ORDER) + beyond.get("sent", 0) == len(delivered)


def _busiest(ledger: dict[str, str], issues: list) -> int:
    at = {i.id: i.notified_at for i in issues}
    per_hour = Counter(at[a].replace(minute=0, second=0, microsecond=0) for a, s in ledger.items()
                       if s == "sent" and a in at)
    return max(per_hour.values(), default=0)


if __name__ == "__main__":
    asyncio.run(main())
