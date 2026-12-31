# The rows the backend mirrors into the edge's DynamoDB table (key layout and envelope).
# Copied from the Teams edge repo (app/core/mirror_rows_dto.py) by scripts/sync_contract.sh;
# edit it there, run scripts/contract_schema.py --write, then sync. Both repos test the snapshot.
"""The rows the backend mirrors into the edge's DynamoDB table for the eSmart Eye Teams app.

Shared with the backend (`app/services/teams/mirror_rows.py` there); this copy is canonical and
the backend's is copied from it, so keep it dependency-free apart from pydantic. Every row shares one
envelope and lives under one key prefix, `EYE#<customer_code>`, so the consumer's IAM policy names
one prefix and the key layout is a table in code rather than a convention in prose.

Row types so far:
- site_home (step 4): the Home snapshot for one site, or for the whole customer under "all".
- sites (step 4): the customer's site list for the switcher.
- user_history (step 6): one person's questions of the last 30 days, newest first, as summaries
  (question, answer preview, kinds, times, data age); rebuilt from Postgres after every answer.
- history_turn (step 6): one answered question in full (the AnswerPayload as posted), so the
  history can reopen it without a backend call; expires with the retention.
- job_progress (step 6): the steps of a run in progress, rewritten as the agent works; read by
  the poll while the job is pending, expires within the hour.
- user_access (step 7): one person's access record (role, sites, each capability's effective
  state, status); every /api/v2 route checks it. Removed when the person is deactivated.
- roles (step 7): the customer's role matrix and the role and capability names, for the Admin
  tab and the role chip.
- users (step 7): the customer's users as the Admin tab lists them (no secrets).
- approvals (step 7): the pending and recent approvals, for the queue and the badge.
- audit (step 7): the latest audit events, for the Admin tab's list.
- access_request (chunk 265): one person's newest access request and its state (pending,
  approved, declined, withdrawn, expired, ended), keyed by their object id, for the person to read
  before they have a record; never the email.
- invite_access (step 43): one pending invite, keyed by the hash of the invited email (never the
  email itself), so the edge can tell a first sign-in that it has been invited. Removed when the
  invite is claimed, withdrawn or expires.
- advisories (step 9): the open, acknowledged and snoozed advisories with the agent roster and
  the counts, rewritten after every agent run and every action.
- exec_home (step 7d): the executive Home of screen 02: the week's figures per site and for the
  whole customer, four periods, the 30-day fill-rate series, the decisions waiting; rewritten
  every few minutes.
- user_prefs (program step 2): one person's preferences: every area resolved for them (built-in
  default, then their customer's, their role's, then their own, narrowed by their access), what
  they set themselves, each page's default (their role's where it has one), the limits the
  screen needs (`limits`) and, for people who may manage users, the roles with a page default of
  their own (`role_defaults`, 3.29); rewritten after every preference command.
- site_admin (program step 4): every site with its name, whether it is active and the WMS
  company and warehouse pairs it stands for, plus the pairs seen in the last 30 days of data
  with the site each belongs to; rewritten after every site command and by the sweep.
- companies (chunk 278, 3.42): the data space {code, name, environment}; its `companies`, each
  {company, name, state: not_configured|enabled|disabled, warehouses, calls, first_seen_at,
  last_seen_at}; `live_company` and `proposed_live`; `test_spaces`, each {code, name, companies};
  and `not_assigned` {calls, by_method, days}, the calls of the last 30 days that name no company.
  Rewritten after every company command and by the sweep. Nobody's reads depend on it yet.
- site_checks (step 89, 3.45): the Health check page's checks for one site or for "all",
  {site_id, scope, as_of, counts: {failing, watch, passing, no_data, not_set_up, judged, total},
  checks: [{id, area, name, what, status, result, reason?, last_checked, runs, issue_count,
  snoozed_count, issues: [{id, title, severity, status}], snoozed: [...]}]}. A check that is not
  set up or has no data is not counted in `judged`, which the pass rate is taken over.
- site_levels (chunk 336, 3.48): one site's stock level settings, {site_id, as_of, defaults, site, items:
  [{item, name, unit, count?, noise?, release?}], not_raised: {total, rows: [{kind, item, location, reason,
  figures, judged_at}]}}; count is {unit: {high, medium}} for the site and {high, medium} for an item,
  noise shares are in percent. Rewritten on every advisories tick and after every stock level command.
- site_stock (step 159, 3.49, backend chunk 344): the Stock page for one site or "all", {as_of, cutoff,
  units_note, late_load_hours, incomplete, windows: {today, week: {start, tiles}}, queue_totals, queue:
  {shortages, overages, recording_errors, posted, waste, late}, locations, locations_total,
  investigate: {tie_out: {pairs, ties, with_receipt, open, rows}, not_counted: {total,
  counted_locations, rows}}}. Quantities
  are strings in the item's own unit; the row never holds a money figure or a sample figure.
  3.50 (step 160, backend chunk 346) adds: zone on every exception, pair and waste row (its location's
  stock zone, or null), level_totals: {shortages, overages, posted: {high, medium, low}} counted before
  any cut, every late package in queue.late (not the newest 100), and capabilities: {stock_cost,
  wms_ledger}, both false until a feed is connected.
  3.51 (step 161, backend chunk 347) adds site_id to every row of locations and of
  investigate.not_counted, because two warehouses use the same location codes and the "all" row
  holds both; a location is identified by site_id and location together.
- site_stock_extra (step 162, 3.52, backend chunk 349): the Stock page's two drill-downs for one site or
  "all", beside site_stock because that row is near the store's size limit. {as_of, site_id, repeat_days,
  repeat_counts, receipt_days, incomplete, repeat_short: {total, rows: [{key, item, name, unit, site_id,
  times_short, times_counted, places, last_short_at, latest_gap, picked: {releases, units_short} or
  null}]}, receipts: {total, receipts_total, refused_total, no_order, rows: [{key, order, site_id,
  supplier, lines, receipts, refused, units, first_at, last_at, rows: [{line, item, name, quantity, uom,
  lot, expiry, location, at, who}]}]}}. Units only; a receipt is in its purchase unit.
  3.53 (backend chunk 350): a receipt row carries is_refused and refusal (what the WMS said); an order
  whose receipts were all refused is listed with receipts 0, and a refused quantity is in no total.
  3.54 (backend chunk 351): site_stock carries extra_state, "written" or "failed": whether the pass
  that wrote the page row also produced this row. The edge shows this row unless the page says
  "failed"; it never compares the two rows' times, because an unchanged row is not rewritten for up
  to 30 minutes. This row carries trimmed when its lists were cut to fit, and "ReceiptPO (refused)"
  in incomplete when the refused read was cut.
  3.55 (backend chunk 352): extra_state is no longer written. The page row goes out first, and a pass
  that cannot build this row (a failed or stalled read, a refused write) replaces it with
  {available: false, as_of, site_id, note}. The edge shows this row only when available is true.
  3.56 (backend chunk 353): the row is written by a loop of its own, apart from the Stock page's, and
  every row, the marker too, carries fresh_for_seconds (2700): for how long after written_at it may
  be trusted. It is the 30 minutes an unchanged row is left alone plus three passes of 5 minutes, so
  a healthy row is never past it; a row that could not be replaced, not even by the marker, runs
  out. The edge shows the row only inside that time and hides a row that does not carry it.
  The envelope's source_version is a stamp taken when the row's build starts: the clock in epoch
  microseconds, and always larger than the stamp of every build before it, so two builds are told
  apart even in the same instant. The store keeps the row with the larger stamp, so a write that
  lands late, from a build stopped while it was on its way, is refused; and the backend drops a row
  once a later build has settled, even one that found the row unchanged and wrote nothing. The edge
  does not read it.
- site_deliveries (step 168, 3.57, backend chunk 357): the Deliveries page (picked versus delivered)
  for one site or "all", the last 7 days by departure day. {as_of, cutoff, site_id, scope, timezone,
  today, yesterday, window_days, late_load_hours, capabilities: {epod, epod_notes, epod_photos,
  credit_notes}, incomplete, windows: {today, yesterday, week: {deliveries, mismatched, waiting,
  lines_picked, lines_loaded, lines_missing, customers_affected, top_customer: {name, times} or
  null}}, deliveries_total, deliveries: [{key, site_id, delivery, customer, route, postcode, day,
  last_pick_at, state (mismatch, waiting, matched), first_drop ("load" or null), is_never_loaded,
  lines, lines_loaded, lines_missing, lines_waiting, lines_delivered (null), lines_accepted (null),
  missing_words, lost: [{line, order, item, name, unit, picked, loaded}], matched_lines}], trimmed}.
  Only Picked and Loaded have a source: every capability is false and the row holds no door figure
  and no money figure; the page draws its own marked examples for those. Counts are order lines;
  quantities are strings in the item's own unit.
  3.58 (backend chunk 358): a delivery a person marked as explained has state "explained" and
  explained: {reason, reason_text, note, by, at}; it is not in mismatched, and each window's totals
  carry explained. Every delivery that is not a short row carries packing_photos, the number of
  packing photos the warehouse took (the pictures are not kept).
  3.62 (backend chunk 422, edge step 179): performance: {today, yesterday, week: {fine, held,
  missed, unknown, judged, on_time_rate, went_rate, worst_route: {route, warehouse, held, missed}
  or null}} from the delivery performance builder with the site's held allowance: on time = fine of
  the judged (fine, held, missed), went = fine and held of them, unknown beside both and in
  neither; a rate is null when nothing was judged. Absent from an older backend: no band.
- site_delivery_customers (step 168, 3.57): 30 days per customer for the one-customer page.
  {as_of, site_id, scope, days, capabilities, incomplete, fresh_for_seconds, customers_total,
  customers: [{customer, routes, postcode, deliveries, mismatched, lines_picked, lines_missing,
  days: [{day, deliveries, lines_missing}], repeats: [{item, name, times, how}], mismatches: [a
  delivery as in site_deliveries]}], trimmed}. Written after every page row; the edge shows it only
  within fresh_for_seconds of written_at, as it does site_stock_extra.
- delivery_found (step 186, 3.65, backend chunk 428): one delivery looked up by its number, under
  the job that asked. {as_of, site_id, delivery, days, found, other_sites: [site_id], incomplete,
  timezone, capabilities, customer, route, day, state, is_never_loaded, missing_words,
  last_pick_at, counts: {lines, lines_loaded, lines_missing, lines_waiting, packages, photos},
  orders, steps: {picked: {first, last, lines, pickers, attempts}, packed: {first, last, packages},
  loaded: {first, last, packages, of}}, lines: [{order, line, item, name, unit, picked, loaded,
  state, places, pickers, first_pick_at, last_pick_at, packages}], lines_more, packages: [{package,
  packaging, made_at, made_by, lines, last_pick_at, loaded_at, loaded_by, dock, photos, state}],
  packages_more, photos: [{file, package, at, by, link, store}], photos_more}. A number nobody
  picked in the period is {found: false} with the same head. Expires within the hour.
  Since 3.66 capabilities also says pictures: whether the pictures of this delivery can be fetched.
- delivery_pictures (step 187, 3.66, backend chunk 429): the pictures of one delivery that a
  look-up fetched, as a list under the job that asked. {as_of, site_id, delivery, days, pictures:
  [{n, file, package, at, by, bytes, parts}], failed: [{file, why}], more}. Expires within the hour.
- delivery_picture (step 187, 3.66): one part of one picture of that list. Its job id is
  "<job id>.<n>.<part>", so the parts of a picture are read one after the other. {file, type,
  parts, data (base64)}. A picture is cut into parts because a row holds 400 KB at most.
- site_floor (step 181, 3.64, backend chunk 426): the Floor page, what was known before each night.
  {as_of, site_id, scope, timezone, capabilities: {placeMaxQty, palletContents, expectedDeliveries,
  putAwayRules}, nights: {tonight, last: {start, places: [[code, picks, last pick, last count,
  [waste times], [[item, picks]]]]}}, items: {number: name}, earlier: [{start, picks: [per ten
  minutes], empties: [code], backs: {"HA": times}}], incomplete}. A night runs noon to noon at the site; every
  time is in seconds from its start, so a time before it is negative.
- site_floor_tonight, site_floor_last_night (step 181): one night's scans. {as_of, data_as_of, start,
  fields, shared, words, events, people: {full: short}, deliveries: {no: {route, customer, expected,
  departure, risk: [[at, tier, usual ready at]]}}, incomplete}. An event is a row of `fields` with
  its empty end cut off; a field in `shared` holds an index into `words`.
- site_floor_orders, site_floor_last_orders (step 181): one night's stock and orders. {as_of, start,
  stock: [[place, item, [at, quantity, ...]]], lines: [[delivery, item, place, [at, wanted, ...],
  unit, at, [at, picked, ...]]], lists: [[delivery, number, at, [place, item, ...]]], incomplete}.
  Stock is calculated: the last balance the WMS showed, then every scan after it.
- site_floor_night (step 190, 3.67, backend chunk 430): the scans of one night before last night,
  keyed by the day the night starts on ("2026-12-28"). The fields of site_floor_last_night, and
  with them what the facts row holds for the two newest nights: known: {places, earlier,
  incomplete} and items: {number: name}, so the row stands on its own. Built once the night is
  over, written when it changes and once a day; it lives two days.
- site_floor_night_orders (step 190, 3.67): that night's stock and orders, the fields of
  site_floor_last_orders with items: {number: name}.
- site_floor_deliveries (step 190, 3.67): which nights the Floor keeps and which deliveries each
  holds, for the night list and the search. {as_of, nights: [{id, start, has_scans}] newest
  first, deliveries: [[number, customer, index into nights]] oldest night first, incomplete}. A
  night's id is "tonight", "last" or the day it starts on. A delivery is listed when the page
  lists it at the end of that night: a pick, a try or a load in it, or late.
- site_floor_pulse (step 197, 3.68, backend chunk 431): whether the Floor is being kept up to
  date, so the page can tell a quiet floor from a feed that has stopped. {as_of, built_at,
  log_sources, log_read_at, log_read_every}. built_at is when the backend last worked this
  site's floor out. log_read_at is the moment since which every source of the warehouse log
  that is switched on has answered; null while one of them never has, or none is switched on.
  log_read_every is the longest wait, in seconds, between two readings of such a source, and
  log_sources how many there are. Written with every pass of the Floor, at most twice a minute.
- site_scanners (step 173, 3.59, backend chunk 371): the Scanners page (handheld health) for one site
  or "all", the last 72 hours of the handheld telemetry. {available, as_of, site_id, scope, timezone,
  company_note, has_data, last_activity_at, incomplete, window: {start, end, hours}, summary:
  {scanners_on, people_signed_in, nobody_signed_in, scanners_cut_off, most_cut_off_at_once,
  is_site_wide_outage}, scanners: [{device, users, site, on: [{from, to}], signed_in: [{user, from,
  to}], signed_in_minutes, calls, failed, cuts: [{from, to, failed, is_recovered}], last_at}],
  trimmed}. A cut is a run of calls the WMS never answered; three or more scanners cut at once is
  site-wide. The telemetry carries no company, so the row is every company at the site (said in
  company_note), still written under the company's key. has_data false: the data space has no
  telemetry at all, so the page says "nothing collected" rather than "nothing used".
  3.62 (backend chunk 423): each cut also names its warehouse (where the scanner was when it lost
  the WMS, or null), and a cut ends where the person signs out, signs in or changes, so the time
  between two people's work is never one gap.
- routine_templates (step 85, 3.43): one company's live templates, {company, as_of, templates:
  [{id, title, kind, query_text, note, show_as, when, when_text, company, site_ids (null = every
  site), scope_label, published_by_name, published_at}]}. Rewritten after every template command
  and by the sweep. A template is not a routine: nothing in the row runs.
  3.63 (backend chunk 424): reviews: [{period: day | week, title, sections, has_weekday}], the
  published reviews a person schedules with review_create; empty with no company in use.
- user_triggers (Phase 4, 3.47): one person's check triggers and what they may choose, {as_of,
  can_post, checks: [{id, name, area}], channels: [{id, name, scope_label}] (only the channels the
  person may post to now), triggers: [{id, check_id, check_name, min_severity, days, all_sites,
  site_ids, scope_label, notify_me, channel: {id, name, scope_label} | null, enabled, fired_today,
  last_fired_at}]}. Rewritten after every trigger command and by the sweep.
- user_test_mode (step 90, 3.46): whether one person is looking at test data, {space, company,
  name, label, since} while they are and {} when they are on live data. Only the backend writes it,
  after a test_mode_set or test_mode_clear command; the edge reads the test space's rows for that
  person while it is set. It stays until the person goes back to live (owner, 5 Dec 2026).
- user_inbox (chunk 273, 3.39): one person's in-app bell, {items: [{id, kind, title, line, at,
  opens}]}, newest first, at most 20: requests waiting for someone who may create users, and the
  outcome of the person's own requests for 14 days. Empty items for a person with nothing there.
Later steps add their rows here, and the edge's `KEY_LAYOUT` test keeps the Terraform prefix list
in step with this table.

Step 81: a row that holds one company's figures (`is_company_keyed`) has a second key with the
company in front of its sort key, `CO#<company>#SITE#<site>#HOME`. The backend writes that key
for the data space's enabled company and the edge reads it for the live company, so two
companies of one data space that use the same warehouse code never share a row. The key without
a company stays written until the edge has switched, as the way back.
"""

import hashlib

from pydantic import BaseModel, Field

MIRROR_SCHEMA_VERSION = 1
KEY_PREFIX = "EYE"
#: History rows outlive the 30-day retention by a day, so the purge in Postgres always runs first.
HISTORY_TTL = 31 * 24 * 3600


class KeySpec(BaseModel):
    """How one row type is keyed and how long it lives; the patterns take customer_code and, per
    row type, a site_id, a user_id (the Entra object id), a job_id or a night_id (step 190: the
    day a night of the Floor starts on)."""

    pk: str
    sk: str
    #: None means the row never expires: the mirror removes it when it is gone.
    ttl_seconds: int | None = None
    #: Step 81: the row holds one company's figures, so it also has a key with the company.
    is_company_keyed: bool = False

    def key(
        self,
        customer_code: str,
        *,
        site_id: str | None = None,
        user_id: str | None = None,
        job_id: str | None = None,
        company_id: str | None = None,
        night_id: str | None = None,
    ) -> tuple[str, str]:
        """The concrete pk and sk for one customer and the ids the row type needs. A company is
        put in front of the sort key of a company-keyed row, and ignored by every other row.

        (site_home, "acme", site_id="BRI") -> ("EYE#acme", "SITE#BRI#HOME") ;
        (site_home, "acme", site_id="BRI", company_id="701") -> ("EYE#acme", "CO#701#SITE#BRI#HOME") ;
        (history_turn, "acme", user_id="u-7", job_id="j1") -> ("EYE#acme", "USER#u-7#TURN#j1") ;
        (site_floor_night, "acme", site_id="BRI", night_id="2026-12-28") ->
        ("EYE#acme", "SITE#BRI#FLOORNIGHT#2026-12-28")
        """
        values = {
            "customer_code": customer_code,
            "site_id": site_id or "",
            "user_id": user_id or "",
            "job_id": job_id or "",
            "night_id": night_id or "",
        }
        sk = self.sk.format(**values)
        if self.is_company_keyed and company_id:
            sk = f"CO#{company_id}#{sk}"
        return self.pk.format(**values), sk


KEY_LAYOUT: dict[str, KeySpec] = {
    "site_home": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#HOME",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "sites": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="SITES", ttl_seconds=None),
    "user_history": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#HISTORY", ttl_seconds=HISTORY_TTL
    ),
    "history_turn": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="USER#{user_id}#TURN#{job_id}",
        ttl_seconds=HISTORY_TTL,
    ),
    "job_progress": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="JOB#{job_id}#PROGRESS", ttl_seconds=3600
    ),
    #: step 186 (backend chunk 428): one delivery looked up by number, kept under the job that asked
    "delivery_found": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="JOB#{job_id}#DELIVERY", ttl_seconds=3600
    ),
    #: step 187 (backend chunk 429): the pictures a look-up fetched, their list and each part
    "delivery_pictures": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="JOB#{job_id}#PICTURES", ttl_seconds=3600
    ),
    "delivery_picture": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="JOB#{job_id}#PICTURE", ttl_seconds=3600
    ),
    "user_access": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#ACCESS", ttl_seconds=None
    ),
    "roles": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="ROLES", ttl_seconds=None),
    "users": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USERS", ttl_seconds=None),
    "approvals": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="APPROVALS", ttl_seconds=None),
    "audit": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="AUDIT", ttl_seconds=None),
    #: step 43: a pending invite; user_id carries invite_key(email), not an object id
    "invite_access": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="INVITE#{user_id}", ttl_seconds=None
    ),
    #: chunk 265: one person's newest access request, keyed by their object id (they have no
    #: record yet); gone 14 days after it last changed
    "access_request": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="REQUEST#{user_id}", ttl_seconds=14 * 86400
    ),
    "exec_home": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="EXEC#HOME",
        ttl_seconds=7200,
        is_company_keyed=True,
    ),
    "advisories": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="ADVISORIES",
        ttl_seconds=None,
        is_company_keyed=True,
    ),
    #: step 18: the Ask catalogue (topics, starters, actions, slash commands), unfiltered; the edge
    #: filters it per record. Written with the access rows.
    "ask_catalogue": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="ASK_CATALOGUE", ttl_seconds=None
    ),
    #: v2 phase 3 (step 89): the checks of the Health check page, per site and for "all": each
    #: check's status, its words, its open and its snoozed issues; rewritten every five minutes
    "site_checks": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#CHECKS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: chunk 336: one site's stock level settings (defaults, the site's own, its items' own) and the
    #: gaps the rules did not raise; rewritten on every advisories tick and after every change
    "site_levels": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#LEVELS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 85: the templates an Admin published for one company, every site's and each site's own;
    #: the edge shows a person the ones about a site they have
    "routine_templates": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="ROUTINE_TEMPLATES",
        ttl_seconds=None,
        is_company_keyed=True,
    ),
    #: step 10: one row per person with their reminders, schedules, what is coming up and the suggestions
    "user_tasks": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#TASKS", ttl_seconds=None
    ),
    #: step 15: one row per person with the runs of their routines in the last 30 days, newest first
    "user_task_runs": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#TASK_RUNS", ttl_seconds=None
    ),
    #: step 12: the customer's notification groups and channels, and one row per person with their groups
    "groups": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="GROUPS", ttl_seconds=None),
    "user_groups": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#GROUPS", ttl_seconds=None
    ),
    #: step 14: one row per person with their watches, today's changes and the unseen count; and the
    #: customer's watchable things (open deliveries, routes, sites, zones, locations, items)
    "user_watches": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#WATCHES", ttl_seconds=None
    ),
    #: program step 2: one row per person with their preferences, resolved and their own
    "user_prefs": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#PREFS", ttl_seconds=None
    ),
    #: Phase 4: one row per person with their check triggers and the channels they may choose
    "user_triggers": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#TRIGGERS", ttl_seconds=None
    ),
    #: step 90: whether one person is looking at test data, and which company; until they go back
    "user_test_mode": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#TESTMODE", ttl_seconds=None
    ),
    #: chunk 273: one row per person with their in-app bell: what needs them or concerns them,
    #: newest first, at most 20; rewritten by the access sweep
    "user_inbox": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}", sk="USER#{user_id}#INBOX", ttl_seconds=None
    ),
    #: program step 4: what the Admin tab's Sites section draws
    "site_admin": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="SITES#ADMIN", ttl_seconds=None),
    #: chunk 278: what the Admin tab's Companies section draws
    "companies": KeySpec(pk=f"{KEY_PREFIX}#{{customer_code}}", sk="COMPANIES", ttl_seconds=None),
    "watchables": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="WATCHABLES",
        ttl_seconds=600,
        is_company_keyed=True,
    ),
    #: step 30: the Forecast page opened from Overview, per site and for "all", rewritten every five minutes
    "site_forecast": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FORECAST",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 31: the Pick releases page opened from Overview, per site and for "all", three fixed
    #: windows, rewritten every five minutes
    "site_releases": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#RELEASES",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 159: the Stock page, per site and for "all": counts, picks, loads, waste and receipts in
    #: units, the exception groups and where stock was last seen, rewritten every five minutes
    "site_stock": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#STOCK",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 162: the Stock page's drill-downs (items short again and again, receipts by purchase
    #: order), per site and for "all", written with site_stock every five minutes
    "site_stock_extra": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#STOCKEXTRA",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 168: the Deliveries page (picked versus delivered), per site and for "all", the last 7
    #: days by departure day, rewritten every five minutes
    "site_deliveries": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#DELIVERIES",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 168: the one-customer page's 30 days per customer, written after the page rows
    "site_delivery_customers": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#DELIVERYCUSTOMERS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 181 (backend chunk 426): the Floor page, five rows because its parts change at
    #: different speeds and one row would pass the size limit
    "site_floor": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOOR",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "site_floor_tonight": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORTONIGHT",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "site_floor_last_night": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORLASTNIGHT",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "site_floor_orders": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORORDERS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "site_floor_last_orders": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORLASTORDERS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 190 (backend chunk 430): the nights before last night, two rows each, and the list of
    #: every kept night with its deliveries. A night that is over does not change, so its rows are
    #: written once a day and live two
    "site_floor_night": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORNIGHT#{night_id}",
        ttl_seconds=2 * 86400,
        is_company_keyed=True,
    ),
    "site_floor_night_orders": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORORDERS#{night_id}",
        ttl_seconds=2 * 86400,
        is_company_keyed=True,
    ),
    "site_floor_deliveries": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORDELIVERIES",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 197 (backend chunk 431): when the Floor was last worked out and the warehouse log
    #: last read. A row that is no longer written is gone within the hour, and the page then
    #: says nothing about it, as with a backend before this chunk
    "site_floor_pulse": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#FLOORPULSE",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 173 (backend chunk 371): the Scanners page, handheld health of the last 72 hours
    "site_scanners": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#SCANNERS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    #: step 34: Overview's all-sites view (every site side by side, fill rate by site by day, the last
    #: 8 weeks against the target, what changed since last week), rewritten every five minutes
    #: step 38: the routine library's reports per site and for "all" (what happened, why, what to do),
    #: rewritten every five minutes
    "site_reports": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#{site_id}#REPORTS",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
    "all_sites": KeySpec(
        pk=f"{KEY_PREFIX}#{{customer_code}}",
        sk="SITE#all#SITES",
        ttl_seconds=3600,
        is_company_keyed=True,
    ),
}


class MirrorEnvelope(BaseModel):
    """One DynamoDB item: the key, what it is, when it is from, and the payload as one JSON string
    (so DynamoDB's no-floats rule never bites and the edge decodes one attribute)."""

    pk: str
    sk: str
    row_type: str
    schema_version: int = MIRROR_SCHEMA_VERSION
    #: When the payload's figures are from (ISO 8601); the edge shows it and judges staleness by it.
    as_of: str
    #: Epoch seconds of the write.
    written_at: int
    #: A version of the source row where there is one (updated_at as epoch), else 0.
    source_version: int = 0
    #: Epoch seconds when DynamoDB may drop the row; absent for rows that never expire.
    ttl: int | None = None
    payload_json: str = Field(..., max_length=390_000)


def normalize_email(email: str | None) -> str:
    """The form an email is stored and compared in: trimmed and lower case, "" for none.

    >>> normalize_email("  Jo.Bloggs@Cust.COM ")
    'jo.bloggs@cust.com'
    >>> normalize_email(None)
    ''
    """
    return (email or "").strip().lower()


def invite_key(email: str) -> str:
    """The key part of an invite row: a hash of the normalised email, so the row names nobody.

    >>> invite_key("Jo@Cust.com") == invite_key(" jo@cust.com")
    True
    >>> len(invite_key("jo@cust.com"))
    64
    """
    return hashlib.sha256(normalize_email(email).encode("utf-8")).hexdigest()


def email_domain(email: str | None) -> str:
    """The domain of an email in normalised form, "" when there is none.

    >>> email_domain("Jo@Cust.COM"), email_domain("no-at-sign")
    ('cust.com', '')
    """
    _, at, domain = normalize_email(email).rpartition("@")
    return domain if at else ""
