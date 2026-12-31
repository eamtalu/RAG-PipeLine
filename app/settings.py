from pathlib import Path
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict


# https://docs.pydantic.dev/latest/concepts/pydantic_settings/
class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # --- App ---
    app_name: str = "RAG Backend"
    debug: bool = False

    # --- Logging ---
    # The app logs to stdout/stderr by default. Set log_file to ALSO write to a rotating file (useful
    # when the process is started bare, e.g. `uvicorn main:app`, where stdout isn't captured durably).
    # Empty => no file handler. Rotation keeps log_file_max_bytes per file, log_file_backup_count files.
    log_level: str = "INFO"
    # "json": one JSON object per line with ts, level, logger, msg, request_id, tenant (and exc),
    # for journald and jq; "text": the same fields in a plain line, for a terminal.
    log_output: Literal["json", "text"] = "json"
    log_file: str = ""                       # e.g. "/var/log/rag-backend.log" or "~/rag-backend.log"
    log_file_max_bytes: int = 10 * 1024 * 1024   # 10 MB per file before rotating
    log_file_backup_count: int = 5               # keep this many rotated files

    # --- Display timezone ---
    # Log timestamps are stored as UTC instants (timestamptz). They are CONVERTED to this zone for
    # human display only (API isoformat output, the §6 text view, agent answers, notification bodies)
    # — storage/grouping/comparisons stay in UTC. Use an IANA name so DST is automatic (Europe/London
    # → BST in summer, GMT in winter), never a fixed offset. See timefmt.py.
    display_timezone: str = "Europe/London"

    # --- Multi-tenant (per-customer log segregation) ---
    # Tenant of pre-existing rows at migration time (logs ingested before customer_code existed), and
    # the fallback code for document-pipeline jobs (which have no tenant concept). Valid tenants are
    # now governed by the `customers` registry table, not a static list.
    default_customer_code: str = "legacy"

    # --- Postgres --- user/pass and database name all as "rag"
    database_url: str = "postgresql+asyncpg://rag:rag@localhost:5432/rag"

    # --- Object storage ---
    upload_dir: Path = Path("./uploads")

    # --- Embedding ---
    embedding_model: str = "text-embedding-3-small"
    embedding_dimensions: int = 1536
    embedding_batch_size: int = 32
    openai_api_key: str = ""

    # --- Chunking ---
    chunk_size: int = 512
    chunk_overlap: int = 64

    # --- Vector store: "pgvector" | "qdrant" | "pinecone" ---
    vector_store_backend: str = "pgvector"

    # --- Qdrant (optional) ---
    qdrant_url: str = "http://localhost:6333"
    qdrant_collection: str = "documents"

    # --- Pinecone (optional) ---
    pinecone_api_key: str = ""
    pinecone_index: str = "documents"

    # --- Worker ---
    worker_poll_seconds: float = 2.0

    # --- Transaction log ingestion ---
    log_format: str = "m3_dotnet"
    log_incoming_dir: Path = Path("./logs/incoming")
    log_processed_dir: Path = Path("./logs/processed")
    log_failed_dir: Path = Path("./logs/failed")
    # Read-only source dir for /logs/scan (e.g. live rotating logs). Files here are NEVER moved.
    log_source_dir: Path = Path("./logs/source")
    log_watcher_poll_seconds: float = 5.0
    # Background incremental-regroup worker: polls log_entries and regroups the live tail after each
    # new file. Set False to stop AUTOMATIC regrouping only — manual POST /logs/regroup (full or
    # incremental) and the range-reingest endpoint still work.
    # Stage 2 incremental grouping: a TERMINAL transaction (has a RESPONSE / hard error) whose end is
    # older than this (relative to the newest log timestamp) is SEALED — never recomputed, so its id
    # is permanent and each cycle only reprocesses the recent "live tail". Must be >> the longest real
    # transaction (measured over 151,757 live rows on 2026-08-25: avg 1.7 s, p99 28.1 s, max 363.7 s;
    # re-measured 2026-08-27 over 7 days: max 354.5 s), to be safe against a late-arriving RESPONSE.
    # 15 min default.
    log_seal_window_seconds: int = 900
    # An INCOMPLETE transaction (REQUEST seen, no RESPONSE yet) is kept unsealed far longer, so a
    # slow/late response can still join it; only after this long "abandon" window is it sealed as
    # permanently incomplete. Keeps the unsealed pool tiny without ever splitting a slow request.
    log_abandon_window_seconds: int = 3600
    # S1's sealer refuses to touch a transaction whose `ended_at` is older than this. It is a BOUND on
    # the sealer, not a seal window: without it the sealer would seal a 59-day-old row, bump
    # `updated_at`, and — because the notification cursor now reads that column — alert on a
    # transaction whose entries retention drops the next day, leaving a detail view with no entries.
    #
    # Measured on the DATABASE clock, deliberately unlike the seal/abandon cutoffs, which use the
    # tenant's newest entry. What this guards against is retention, and retention uses `db_today`; a
    # tenant whose logs are 90 days stale would otherwise get a horizon 150 days back and the sealer
    # would reach into partitions that are already gone.
    #
    # Kept EQUAL to log_partition_retention_days by decision (2026-08-23). That leaves one day of
    # residual risk at the boundary, which is accepted and recorded in section 18e; a value comfortably
    # inside retention (45) removes it at the cost of never sealing the oldest rows. It is a setting so
    # that changing the trade-off is configuration, not a code change.
    log_seal_horizon_days: int = 60
    # S3's rollback switch. False restores the exact pre-S3 behaviour: every rebuilt transaction is
    # treated as changed, so every row and every assignment is rewritten as before.
    #
    # A flag rather than a revert because S3 is the first stage whose failure mode is a row that
    # SHOULD have been rewritten and was not - which is invisible until somebody questions a number.
    # Turning this off is the fastest way to rule S3 out while looking at something else.
    stage2_fingerprint_skip: bool = True
    # S4's mode, and it is a THREE-valued switch rather than a boolean on purpose.
    #
    #   "off"     the state tables are not written or read at all. Pre-S4 behaviour.
    #   "shadow"  state is written and read, the seeded grouping is COMPARED against the re-derive,
    #             divergence is logged - and the RE-DERIVE stays authoritative.
    #   "on"      the seeded grouping is used, with the re-derive kept as the fallback.
    #
    # It ships as "shadow" because S3 made the six known miss modes PERMANENT: nothing revisits a row
    # whose fingerprint matched, so a split that should have merged never heals. Before S3 it healed on
    # the next of 22 rebuilds, which is why none has ever been observed. Promoting without measuring
    # divergence on real traffic would make a silent split unrecoverable.
    stage2_stream_lookup: str = "shadow"
    # TTL for the S4 state tables. Required rather than optional (section 18d): `evict_stale` closes a
    # stream when an ENTRY ARRIVES, so a tenant that stops ingesting leaves its streams open forever
    # and the rows leak. Derived state cannot leak; persisted state can.
    stage2_stream_ttl_seconds: int = 86400
    # Cross-pad window extension (section 18q), three-valued like the lookup and for the same reason.
    #
    #   "off"     today's behaviour: a conversation ending just before a window's padded floor cannot
    #             receive a late entry, which fragments - permanently, because of S3.
    #   "shadow"  the detector runs and the stats report what WOULD have been extended; nothing moves.
    #   "on"      a joinable boundary conversation moves the window floor back (bounded at pad + gap)
    #             so the ordinary cold rebuild sees it whole; a joinable candidate beyond that bound
    #             RAISES and the ticket dead-letters loudly rather than splitting it silently.
    #
    # Ships as "shadow" so the (structurally rare) population is measured on real traffic before the
    # first floor ever moves.
    stage2_cross_pad: str = "shadow"
    # How long a RUNNING kind='full' regroup run keeps pausing its tenant's workers (chunk 69).
    # Past this age the flag is treated as stale - a crashed subprocess or a service restart mid-
    # rebuild - and the tenant resumes, LOUDLY: a rebuild that needs re-running beats a silent
    # permanent freeze of the tenant's pipelines. The 2026-08-27 rebuild of 3.2M entries took ~65
    # minutes; six hours is generous headroom.
    log_regroup_full_run_ttl_seconds: int = 21600
    # P4 (chunk 72): the head lane - process only NEW lines against parked state, three-valued like
    # every risky switch here.
    #   "off"     the rebuild lane alone, exactly as before.
    #   "shadow"  the head lane PLANS every eligible window and is compared against the rebuild
    #             (which stays the authority); divergences log at WARNING. No head-lane writes.
    #   "on"      eligible windows are applied by the head lane; everything surprising still falls
    #             back to the rebuild lane. Flip only after the shadow has earned trust.
    stage2_head_lane: str = "shadow"
    # The database lock for the agent's data reads (step 1b). With `agent_row_rules` on, the
    # data tools read through `agent_database_url`: a database user that can only select, only
    # the registry's tables, and only the rows of the customer its transaction names. Off is
    # the application's own user, as before. The connection line holds a password, so it is
    # set in the server's environment file and never in the repository.
    agent_row_rules: str = "off"
    agent_database_url: str | None = None
    # How many days back a log line search looks when the question gives no time range. Without
    # a range the search sorted every kept day of the customer and ran into the 30 s statement
    # timeout. The answer names the range it used, so a person can ask for a wider one; raise
    # this (env LOG_SEARCH_DEFAULT_DAYS) if most questions need more than a week.
    # A customer's Admin can set its own value (1 to 14 days) from the Ask page; this is what
    # applies until they do (app/services/preferences, area `ask`).
    log_search_default_days: int = 7
    # The analytics fold's own statement timeout, in ms. The web tier's 30 s guard is wrong for a
    # background worker - Stage 1's bulk insert relaxes it for the same reason. 120 s is comfortable
    # headroom over ONE ticket span (measured: 23.7 s of reads on a 10,400-transaction day) and stays
    # finite, so a genuine runaway still aborts instead of holding a transaction open across nine
    # tables. Raise it only if a legitimate single-day fold is timing out; if a MULTI-day run is, the
    # bug is the coalescing, not this number.
    analytics_fold_statement_timeout_ms: int = 120_000
    # The widest span one analytics fold may cover, in seconds. Coalescing merges overlapping tickets
    # for CORRECTNESS - a transaction whose rebuild moved its `started_at` across a boundary must be
    # reversed and re-inserted inside one diff - but because tickets are padded (invariant 2) that merge
    # can turn eight bounded daily tickets into one eight-day run. This splits the merged range back
    # into bounded jobs, which is exactly what Stage 2 does with `log_regroup_max_window_seconds`.
    #
    # 21600 (6h) matches Stage 2 deliberately: the two walk the same ranges, so a shared figure means one
    # number to reason about rather than two that can drift. Measured 23.7 s of reads for a full DAY, so
    # a six-hour slice is comfortably inside the 120 s fold timeout.
    analytics_max_window_seconds: int = 21600
    # How far back `_cutoffs` probes for the newest entry before giving up and scanning unbounded.
    # Once log_entries is partitioned by UTC day, an unbounded max(timestamp) opens all 60 partitions
    # on every regroup cycle; this bound prunes it to the last few days. It must comfortably exceed
    # log_abandon_window_seconds, or a merely quiet tenant would take the slow fallback every cycle.
    # A tenant whose newest log is genuinely older than this still seals correctly — the probe misses
    # and the full scan runs — so this trades a rare slow path for a fast common one.
    log_cutoff_lookback_days: int = 7
    # --- daily partitioning (docs/plan/2026-08-05_20-32_daily-partitioning.md) ---
    # How many whole days of log data to keep. Retention is a DROP of the day's partition — a file
    # unlink, no row scan and nothing left to vacuum — so this can be enforced cheaply and often.
    # Must exceed the abandon window, or a day could be dropped while Stage 2 is still stitching it.
    log_partition_retention_days: int = 60
    # How many days AHEAD of today partitions are provisioned. Ingestion into a day with no partition
    # fails outright ("no partition of relation found for row"), so this is the safety margin against
    # the management worker being down; it must comfortably exceed the worker's own cadence.
    log_partition_precreate_days: int = 14
    # The partition management worker: extends the runway and drops expired days. Both halves are
    # idempotent, so an hourly cadence and the occasional missed tick are harmless.
    log_partition_worker_enabled: bool = True
    log_partition_worker_interval_seconds: int = 3600
    # Runway below which the worker alarms CRITICAL. Ingestion does not fail until it hits zero, so
    # this is the margin in which someone can still notice and fix creation before Stage 1 stops.
    log_partition_min_runway_days: int = 3
    # Handheld telemetry (chunks 361-365): a second kind of log, with its own tables.
    # The ONE switch for the handheld telemetry kind. Off by default. With it off no SSH source
    # can be created with the kind, and a source that already has it is not fetched (skipped,
    # not failed). Ranges already queued are still parsed, because their checkpoints have moved
    # past those bytes, and what is stored stays. Turning it off is how telemetry is paused.
    handheld_telemetry_sources_enabled: bool = False
    # How long a handheld event is kept, counted from when WE stored it. Not from the time in
    # the line: that is the handheld's own clock, which is known to be wrong by minutes and can
    # be wrong by years. Kept equal to the log tables' retention unless decided otherwise.
    handheld_events_retention_days: int = 60
    # Rows per DELETE and DELETEs per hourly pass, so retention never holds a long lock or
    # writes one huge transaction: 20 x 5000 rows an hour is far above what handhelds produce.
    handheld_retention_batch_rows: int = 5000
    handheld_retention_max_batches: int = 20
    # Stage 2 grouping staleness guard: an open transaction idle longer than this is ABANDONED
    # (flushed as incomplete) so a far-later RESPONSE — especially a user-less one matched by FIFO —
    # can't bind across a huge time gap and create a bloated multi-day transaction. This is a
    # CONSECUTIVE-entry bound, not a span bound: the longest measured whole transaction is 363.7 s,
    # but its entries chain well inside 300 s of each other, and the 7-day live measurement on
    # 2026-08-27 found ZERO orphan responses attributable to this gap (4 stray responses total, none
    # preceded by an incomplete transaction of the same user). Watch that orphan-response count in
    # the health sweep before ever changing this; raising it changes grouping behaviour and requires
    # a _DERIVE_VERSION bump.
    log_open_gap_seconds: int = 300
    # Scoped (windowed) regroup PAD: a regroup of time range [lo, hi] actually rebuilds
    # [lo - pad, hi + pad] so a transaction straddling the range boundary is never split. Must be
    # >= log_seal_window_seconds (the max a transaction can span); the code enforces that floor, so
    # this only ever widens the window. Same 15-min default as the seal window.
    log_regroup_pad_seconds: int = 900
    # finalize_pending caps how much wall-clock time a SINGLE regroup_window processes in one
    # transaction. A large backlog (e.g. a first backfill of weeks of continuously-logging data)
    # coalesces into one huge span; without a cap the whole span is deleted + rebuilt with every
    # entry loaded into ONE session, so the identity map grows unbounded. Splitting the span into
    # padded sub-windows (each its own committed transaction) keeps memory and transaction size
    # bounded and lets progress persist. Sub-windows overlap by the pad and rebuild with deterministic
    # ids, so the split stays lossless. 6 h default; steady-state poll windows (seconds of data) are
    # far below this and never split.
    log_regroup_max_window_seconds: int = 6 * 3600
    # Dead-letter cap: a stitch window (log_regroup_pending run) that FAILS this many finalize attempts
    # in a row is marked abandoned (abandoned_at set) and no longer retried, instead of being re-tried
    # forever. Prevents a poison window (e.g. one on a permanently-dead disk block) from burning the
    # statement_timeout every cycle. Its failure is recorded (attempts / last_error) and alerted loudly.
    log_regroup_max_attempts: int = 3
    # Backoff between Stage 2 retries, using the shared policy in app/services/queueing/retry_policy.
    # Previously a failing window was retried on the very next tick, so all three attempts were spent
    # within seconds — before a transient condition could clear, which made the retries useless.
    log_regroup_backoff_base_seconds: float = 30.0
    log_regroup_backoff_max_seconds: float = 1800.0

    # --- Stage 2 stitch worker: the consumer that owns draining log_regroup_pending ---
    # log_regroup_pending has always been a durable work queue (Stage 1 writes a ticket in the same
    # transaction as the entries), but it had no consumer — so every producer had to remember to call
    # finalize_pending itself: the SFTP transport, the directory watcher, the parse worker. This
    # worker owns it, and the producers now only write tickets.
    # ON by default: unlike the old count(*)-polling grouping worker this replaces, nothing else
    # drains the queue any more, so disabling it would leave data unstitched.
    log_stitch_worker_enabled: bool = True
    log_stitch_poll_seconds: float = 1.0
    # Cap on tenants stitched per drain, so one very busy tenant set cannot monopolise a tick.
    log_stitch_max_customers_per_tick: int = 25

    # --- Analytics worker (N3): folds log_transactions into analytics_facts ---
    # OFF by default. Phase 2 shipped the ticket publisher, so analytics_pending_windows is already
    # accumulating; this switch decides whether anything consumes it. Deploying the consumer dark lets
    # ticket coverage be watched against real traffic before any fact is written.
    analytics_worker_enabled: bool = False
    analytics_poll_seconds: float = 2.0
    # Cap on tenants folded per drain, so one busy tenant set cannot monopolise a tick.
    analytics_max_customers_per_tick: int = 25
    # Chunk 85: how far back the metric preview reads facts for its dry run. A week covers a full
    # working cycle for a warehouse; longer only makes the dry run slower without changing the verdict.
    analytics_preview_window_hours: int = 168
    # Dead-letter after this many failures. Matches the Stage 2 queue: a range that has failed five
    # times is failing for a reason a sixth attempt will not change, and an abandoned ticket is
    # visible on the status card rather than silently retried forever.
    analytics_max_attempts: int = 5
    analytics_backoff_base_seconds: float = 5.0
    analytics_backoff_cap_seconds: float = 900.0

    # Reconciliation worker (Phase 4). REPORT-ONLY: it never repairs, per Phase 7's sequencing.
    # OFF by default for the same reason the analytics worker is -- it is only meaningful once something
    # is folding.
    analytics_reconcile_worker_enabled: bool = False
    analytics_reconcile_interval_seconds: int = 3600
    # The span one pass covers, and how far back it ENDS. The lag matters as much as the span: records
    # are not final for 1.7 h on average, so a window reaching to now would report every still-unsealed
    # contributor as drift, and a check that is always red is a check nobody reads.
    # 48, not 24, since chunk 66: the reconciler only compares buckets its window covers WHOLE, and a
    # 24 h rolling window can never fully contain a tenant-local day - the daily grain would silently
    # never be audited.
    analytics_reconcile_window_hours: int = 48
    analytics_reconcile_lag_hours: int = 6

    # --- Demand forecast (chunk 138-141): nightly, per tenant, over the settled pick rows ---
    # OFF by default like every analytics loop: it is only meaningful once a `pick_release` settlement
    # has rows. The loop wakes every poll, and runs each tenant once per tenant-local day once that
    # day's clock has passed `run_hour_local`, forecasting as of the day before.
    analytics_forecast_worker_enabled: bool = False
    analytics_forecast_poll_seconds: float = 900.0
    analytics_forecast_run_hour_local: int = 3
    # Which settlement's rows are the history, and which settled value counts units.
    analytics_forecast_settlement: str = "pick_release"
    analytics_forecast_units_value: str = "picked"
    # How far back one run reads, the fewest steady days it will forecast from, and the fewest it will
    # let Holt-Winters (three weekly seasons) into the race with.
    analytics_forecast_history_days: int = 120
    analytics_forecast_min_history_days: int = 14
    analytics_forecast_min_days_ets: int = 21
    # Items active on fewer days than this in the last 28 get week and month targets only.
    analytics_forecast_item_daily_min_active_days: int = 10
    analytics_forecast_max_items: int = 2000
    analytics_forecast_backtest_folds: int = 6
    # A bucket is scored this long after it closes, so late-settled lines are in. Two hours, not the
    # reconciler's six: the run happens at 03:00 local and must be able to score the day that ended at
    # midnight, or every score would arrive a day late. The rolling accuracy window; and the headroom
    # added when turning lines per hour into pickers.
    analytics_forecast_score_lag_hours: int = 2
    analytics_forecast_accuracy_window_days: int = 28
    analytics_forecast_staffing_buffer_pct: float = 0.10
    # How far ahead a run writes: daily targets 1..N, weekly 0..N-1 (0 = the week in progress), monthly
    # likewise; and how many calendar days the hourly heatmap covers (eight so seven whole 14:00 -> 08:00
    # shifts can be composed from them).
    analytics_forecast_horizon_days: int = 14
    analytics_forecast_horizon_weeks: int = 5
    analytics_forecast_horizon_months: int = 4
    analytics_forecast_heatmap_days: int = 8
    # Operator override of the automatic ramp trim, per tenant: {"tmp-live": "2026-09-14"}.
    analytics_forecast_history_start: dict[str, str] = {}

    # --- Deliveries at risk (chunks 143-150): every minute, per tenant, over the delivery board ---
    # OFF by default like every analytics loop: it is only meaningful once a `delivery_route` settlement
    # has rows. The loop evaluates each tenant every poll and learns the route profiles once per
    # tenant-local day once that day's clock has passed `profile_hour_local`, as of the day before.
    analytics_at_risk_worker_enabled: bool = False
    analytics_at_risk_poll_seconds: float = 60.0
    analytics_at_risk_profile_hour_local: int = 3
    # Which settlement names the deliveries (departure, route, customer), which one holds the pick
    # lines, and which lookup lists the pick lines a delivery expects.
    analytics_at_risk_settlement: str = "delivery_route"
    analytics_at_risk_pick_settlement: str = "pick_release"
    analytics_at_risk_pick_line_lookup: str = "pick line"
    # How far back the packages-and-loads facts read looks, and how many rows it will read at most.
    analytics_at_risk_board_lookback_hours: int = 36
    analytics_at_risk_facts_cap: int = 20000

    # Gate source retention on healthy analytics state (Phase 4).
    #
    # log_transactions partitions drop at 60 days. If analytics is broken when that happens, the source
    # needed to repair it is gone -- so a wrong total stops being merely undetected and becomes
    # unprovable. This hold buys time to fix analytics before the evidence expires.
    #
    # BOUNDED, and the bound is the important part. consumer_cursors already learned this: blocking
    # retention forever fills the disk, which is a total outage, while losing the ability to prove one
    # tenant's totals is contained. So the hold expires and releases at CRITICAL rather than growing
    # into an incident of its own.
    analytics_retention_gate_enabled: bool = True
    analytics_retention_hold_max_days: int = 14

    # --- Ingest queue: decoupling SSH fetching from Stage 1 parsing (log_source_objects) ---
    # Master switch, ON since 2026-08-05. The fetcher downloads bytes, saves them, and commits a
    # log_source_objects ticket together with the file checkpoint in ONE transaction; log_parse_worker
    # then drains that queue and runs Stage 1. The fetcher no longer holds the SSH connection and the
    # per-host advisory lock across the database work.
    #
    # Turning it OFF returns the fetcher to parsing inline, exactly as before. That is safe at any
    # time: the queue is simply drained to empty and stays empty (both workers also start when
    # unfinished rows exist, regardless of this flag, so a rollback cannot strand queued work).
    #
    # It must be read by BOTH processes - the poller lives in the worker, but the web tier serves
    # on-demand "fetch now" - so it belongs here rather than in a single systemd unit.
    #
    # See docs/plan/2026-08-02_15-47_log-source-objects-fetch-parse-decoupling.md.
    log_parse_worker_enabled: bool = True
    # Dead-letter cap for ONE downloaded byte-range. Deliberately the same number as
    # log_regroup_max_attempts so an operator has a single retry budget to reason about across both
    # stages. Only TRANSIENT failures (bad sector, statement timeout, dropped connection) consume it;
    # a permanent failure (corrupt bytes, missing storage key) abandons on the first attempt because
    # retrying cannot help.
    log_parse_max_attempts: int = 3
    # Backoff base. Attempt N waits base * 2^(N-1) plus up to 25% jitter, so 30s / 60s / 120s by
    # default. Stage 2 has no backoff at all and retries a failing window on every finalize tick,
    # which hammers a degraded disk; this avoids repeating that.
    log_parse_backoff_base_seconds: float = 30.0
    log_parse_backoff_max_seconds: float = 1800.0
    # How long a claimed row stays leased before another worker may reclaim it. Bounds how long a
    # crashed worker can strand its row.
    log_parse_lease_seconds: float = 120.0
    # Backpressure. Today the inline `await` makes it impossible for the fetcher to outrun the
    # database; once decoupled it can, filling ./uploads. A tenant with more than this many rows
    # awaiting parse is skipped for the tick.
    log_parse_queue_max_pending: int = 500
    # Parse-worker loop cadence and per-drain claim cap.
    log_parse_poll_seconds: float = 2.0
    log_parse_batch_size: int = 20
    # Delete the stored file once its row is `ingested` — the first time anything has been able to
    # clean ./uploads, because nothing previously tracked whether a file was successfully ingested.
    log_parse_delete_ingested_files: bool = True

    # Background loops (embedding, watcher, Stage 2 grouping, SSH poll supervisor, notifications,
    # log-space cleanup) must run in EXACTLY ONE process. Under gunicorn -w N the FastAPI lifespan runs
    # per worker, so set RUN_BACKGROUND_WORKERS=false on the web service and run the dedicated
    # `python -m app.worker` process (which always runs them, guarded by a singleton advisory lock).
    # Default true so single-process / dev / `uvicorn main:app` deployments are unchanged.
    # See app/background.py and docs/background-workers-web-worker-split.md.
    run_background_workers: bool = True

    # Per-statement Postgres timeout (ms) applied to every connection, 0 = disabled (default, so no
    # behavior change on existing deployments). A safety net: with the regroup window now bounded
    # (log_regroup_max_window_seconds) every statement is small, so a non-zero value here — e.g.
    # 300000 (5 min) in production — kills a genuine runaway and surfaces it instead of spinning
    # silently. Enable via DB_STATEMENT_TIMEOUT_MS in the environment.
    db_statement_timeout_ms: int = 0

    # Per-statement timeout (ms) the WORKER applies to its own heavy DB ops (log-entry inserts and
    # stitch windows) via `SET LOCAL statement_timeout` — overriding the web-tier db_statement_timeout_ms
    # for those transactions only. On a slow/degraded disk a legitimate insert or window-rebuild can run
    # well past the web guard (30s), so this must be generous; but it is FINITE (not 0) so a pathological
    # bad-sector stall is bounded and skipped rather than hanging the worker indefinitely. 120 s default.
    log_worker_statement_timeout_ms: int = 120000

    # Idempotency-Key store retention (hours). A key row can be replayed until it expires; after that
    # a retry with the same key is treated as a fresh request. 24 h is generous for user double-submit
    # / network-retry windows. The expired rows are swept opportunistically.
    idempotency_ttl_hours: int = 24

    # --- Remote SSH log source (pull-ingestion from the Windows Server) ---
    # Background poller: a supervisor that runs one loop per customer with >= 1 ENABLED source. It is
    # ON by default and idle when no source is enabled (a cheap "any enabled sources?" query per
    # reconcile tick) — so auto-poll is controlled entirely from the frontend via each source's
    # `enabled` flag, with no env to set. This flag is only a global kill-switch: set False to stop
    # ALL background polling regardless of source flags. The on-demand POST /logs/fetch-remote trigger
    # works regardless of this flag.
    ssh_log_fetcher_enabled: bool = True
    ssh_log_fetcher_poll_seconds: float = 60.0
    ssh_connect_timeout_seconds: float = 20.0
    ssh_max_file_size: int = 200 * 1024 * 1024  # 200 MB — mirror the upload cap
    # Fernet key (urlsafe-base64, 32 bytes) used to encrypt inline private-key material / passphrase
    # at rest. Empty ⇒ inline secrets are refused and a private_key_path (file on the backend host)
    # must be used instead.
    ssh_secret_key: str = ""
    # --- tenant secrets (app/services/secrets): webhook URLs today, connector credentials later.
    # Master keys as `kid=<urlsafe base64 of 32 random bytes>,...`; new secrets are wrapped under
    # secrets_active_key_id (defaults to the only key). Rotation: add a key, make it active, run
    # scripts/rotate_secrets_master_key.py, remove the old key. Empty = the store refuses to seal.
    secrets_master_keys: str = ""
    secrets_active_key_id: str = ""

    # --- SSH hardening (see docs/ssh-log-fetch-hardening-and-per-customer-poller.md) ---
    ssh_operation_timeout_seconds: float = 60.0   # per-SFTP-op (glob/stat/open/read/close) hard ceiling
    # The connection test of one source, end to end (connect, list, and the questions after an
    # empty listing). The dialog runs it after every save, so it must end and say so.
    ssh_test_timeout_seconds: float = 30.0
    ssh_keepalive_interval_seconds: float = 15.0  # asyncssh keepalive probe cadence
    ssh_keepalive_count_max: int = 3              # drop the connection after this many missed probes
    ssh_fingerprint_bytes: int = 4096             # head bytes hashed to detect log rotation (per file/poll)
    ssh_checkpoint_retention_days: int = 30       # prune checkpoints for vanished paths older than this
    ssh_fetch_lock_wait_seconds: float = 30.0     # on-demand: max wait to acquire the per-host fetch lock
    ssh_poll_max_concurrent: int = 8              # global cap on concurrent per-customer fetches (DB pool guard)
    ssh_poll_reconcile_seconds: float = 30.0      # how often the poller supervisor re-scans customers
    ssh_auto_disable_after_failures: int = 10     # consecutive failed poller fetches before auto-disable (0 = off)

    # --- Anthropic: the key an "anthropic:…" ANALYTICS_AGENT_MODEL string needs (read from the
    # environment by the provider client). The Claude log agent that owned it went in step 12.
    anthropic_api_key: str = ""
    # The Console workspace of that key, sent as the anthropic-workspace-id header. Needed only
    # when the key is not tied to one workspace; empty sends no header.
    anthropic_workspace_id: str = ""
    # Model strings, comma separated, whose answer calls mark the fixed front of the prompt
    # (tool descriptions and system text) for the provider's prompt cache (chunk 396). Name a
    # model only after it was measured on that provider. Empty = off.
    agent_prompt_cache_models: str = ""
    # Several Teams questions run concurrently and share one rate limit, so this is not optional.

    # --- Analytics agent on LangGraph (chunk 124): provider-neutral, one string picks the model ---
    # "ollama:qwen3:8b" for local testing (Ollama on a laptop, reached through an SSH tunnel to
    # localhost:11434), "anthropic:claude-sonnet-5", "openai:gpt-…" or "bedrock:…" for production.
    analytics_agent_model: str = "ollama:qwen3:8b"
    ollama_base_url: str = "http://127.0.0.1:11434"
    # Bedrock only ("bedrock_converse:<model id>"). Credentials come from the process environment
    # (the consumer's EnvironmentFile), never from .env. London keeps the data in the UK region.
    bedrock_region: str = "eu-west-2"
    analytics_agent_max_iterations: int = 10      # tool-call rounds before the agent must answer
    # The whole run, topic gate included, is cancelled at this point and answers with a fixed
    # sentence. Keep it below teams_sqs_visibility_seconds: the consumer refuses to start otherwise.
    analytics_agent_run_timeout_seconds: float = 120.0
    analytics_agent_max_tokens: int = 4000
    # Ollama only. Qwen3 "thinks" for a thousand tokens before every reply unless told not to, which
    # turns a two-second tool call into a minute; off by default. The context must hold twelve tool
    # schemas plus a grouped read, so it is raised from Ollama's 4k default.
    analytics_agent_think: bool = False
    analytics_agent_context_tokens: int = 16384
    # The router (step 17): fallbacks tried in order when the pinned provider fails mid-run, and
    # a cheaper model for the topic gate when a profile allows one. Empty = none / the primary.
    analytics_agent_fallback_models: str = ""      # comma-separated model strings
    analytics_agent_gate_model: str = ""
    # task -> tier -> ordered model strings, JSON (chunk 372); empty keeps the model above
    analytics_agent_routes: str = ""
    # tenant ("*" = default) -> {"providers": [...], "regions": [...]}, JSON; empty allows all
    agent_provider_policy: str = ""
    # off | shadow | on. shadow (chunk 373) scores every question beside the answer and only
    # records; on (chunk 385) classifies first and lets the result plan the answer
    agent_classifier_mode: str = "off"
    agent_classifier_timeout_seconds: float = 3.0
    # The developer's trace viewer (scripts/trace_review.py) reads questions and answers, so
    # it refuses a live customer space. Set true ONLY in the environment file of a server
    # whose live spaces are development copies; never on a customer's installation.
    agent_trace_review_live_spaces: bool = False
    # classifier model string -> its tuned thresholds, JSON (chunk 378), as printed by
    # scripts/eval_classifier.py; a model not listed decides with the untuned defaults
    agent_classifier_thresholds: str = ""
    # The provider guards (step 18): one model call's timeout, calls in flight per provider per
    # process, consecutive failures that open the breaker, and how long it stays open.
    analytics_agent_call_timeout_seconds: float = 60.0
    analytics_agent_provider_bulkhead: int = 8
    analytics_agent_breaker_failures: int = 3
    analytics_agent_breaker_cooldown_seconds: float = 30.0
    # The price list (step 19), JSON: {"<model string>": {"input_per_million": x,
    # "output_per_million": y, "cached_input_per_million": z}}; a model not listed is recorded
    # with no cost. Prices are the operator's data, never guessed by the code.
    analytics_agent_prices: str = ""

    # --- Microsoft Teams bot (edge on AWS -> SQS -> consumer here -> HTTP answer back to the edge) ---
    # The consumer is its OWN process (`python -m app.teams_consumer`), not one of the singleton
    # worker's loops, so it can run more than one copy; SQS hands each copy different messages.
    teams_sqs_queue_url: str = ""                 # empty = Teams integration off
    teams_aws_region: str = "eu-west-2"
    teams_aws_endpoint_url: str = ""              # LocalStack / moto server for local runs
    teams_edge_dynamodb_table: str = ""           # the edge's single table; bindings are mirrored here
    teams_edge_answers_url: str = ""              # https://<edge>/internal/answers
    teams_edge_shared_secret: str = ""            # X-Edge-Secret the edge expects
    teams_consumer_concurrency: int = 4           # agent runs in flight per consumer process
    teams_sqs_visibility_seconds: int = 600       # must exceed the slowest agent run; extended while running
    teams_sqs_wait_seconds: int = 20              # long-poll wait (SQS max)
    teams_history_turns: int = 6                  # prior turns replayed to the agent (3 exchanges)
    teams_short_titles: bool = True               # chunk 330: a new conversation gets a short title
    # --- Agent admission (step 16): shared counters in Postgres, enforced by the gateway for every
    # channel. The hourly numbers equal the Teams edge's, which refuses first for Teams; the web
    # has only these. Per-tenant overrides come with the tenant knowledge table.
    agent_quota_tenant_per_hour: int = 60         # questions per tenant per hour
    agent_quota_user_per_hour: int = 20           # questions per person per hour
    agent_quota_tenant_in_flight: int = 8         # runs live at once per tenant, all processes
    teams_binding_mirror_sweep_seconds: float = 60.0  # how often the consumer re-pushes stale bindings
    teams_home_snapshot_seconds: float = 60.0     # how often the consumer rewrites the Teams tab's Home snapshot
    # --- the eSmart Eye Teams app (stage D). The snapshot is also computed per site and mirrored
    # under EYE#<customer>; figures are stamped provisional above this unsealed share.
    teams_provisional_share: float = 0.20         # unsealed share above which figures are "provisional"
    # The presentation tools (chart_from_data, show_chart, show_table, show_kpis, state_findings,
    # suggest_followups) the analytics agent may call
    # to answer with typed blocks (step 5). Off = the namespace is registered with no tools.
    analytics_agent_presentation: bool = False
    teams_max_sites_per_customer: int = 3         # per-site snapshots computed per sweep, at most
    # The Ask history (step 6): one person's own questions, kept this long in Postgres and
    # mirrored per person to the edge; the consumer purges older turns in batches every so often.
    teams_history_retention_days: int = 30
    teams_history_entries: int = 100              # exchanges listed per person on the mirror row
    teams_history_purge_seconds: float = 3600.0
    # Access control (step 7): the audit log's retention, how often the consumer rewrites the
    # access rows for the edge, and how long a "with approval" request waits.
    teams_audit_retention_days: int = 90
    #: How long a run's trace is kept (chunk 221); it holds the question and the answer.
    agent_trace_retention_days: int = 90
    # usage records hold no question or answer text; kept for the usage views (chunk 372)
    agent_usage_retention_days: int = 365
    # workflow runs and their steps (chunk 408); owner, 22 Dec 2026: 30 days, like the history
    agent_workflow_retention_days: int = 30
    teams_access_sweep_seconds: float = 60.0
    teams_approval_hours: int = 24
    # The executive Home (step 7d): rewritten every few minutes (it reads four periods for every
    # site), and the fill-rate target its tiles and chart show.
    teams_exec_home_seconds: float = 300.0
    teams_fill_rate_target: float = 0.98
    # The Forecast page opened from Overview (step 30): rewritten every five minutes, on its own loop,
    # because it reads every grain, metric and transaction for each site.
    teams_detail_seconds: float = 300.0
    # The Floor page (chunk 426): the sites whose floor is drawn on the edge, as "customer:site" with
    # commas between them. Empty turns the feed off.
    teams_floor_sites: str = ""
    # Chunk 427: a pass starts when new lines were folded for a customer whose floor is drawn, not
    # when a timer ends. `teams_floor_seconds` is the longest wait between two passes, so a quiet
    # floor is still read once a minute; `teams_floor_min_seconds` is the shortest gap while lines
    # keep arriving; `teams_floor_watch_seconds` is how often "anything new?" is asked.
    teams_floor_seconds: float = 60.0
    teams_floor_min_seconds: float = 5.0
    teams_floor_watch_seconds: float = 2.0
    # Tonight's orders are the largest row that changes (over 100 KB), and a write is charged by
    # its size, so that row is written at most this often. 0 writes it with every pass.
    teams_floor_orders_seconds: float = 60.0
    # Chunk 431: the Floor's pulse (when the floor was last worked out and the warehouse log last
    # read) is written with every pass, but at most this often. A quiet floor is passed once every
    # `teams_floor_seconds`, so the page hears from it at least that often.
    teams_floor_pulse_seconds: float = 30.0
    # Chunk 430: how many nights before tonight the Floor keeps, so a delivery number opens its
    # delivery for that many days. 1 keeps last night only, as before that chunk; each night more
    # is two rows on the edge, built once by a loop of its own. `teams_floor_nights_seconds` is how
    # often that loop looks whether a night has to be built: after noon, and every six hours.
    teams_floor_earlier_nights: int = 10
    teams_floor_nights_seconds: float = 60.0
    # A receipt's Undo (step 8) works this long after the action.
    teams_undo_minutes: int = 10
    # step 43: an email invite not claimed within this many days expires
    teams_invite_days: int = 7
    # chunk 265: a person's own access request waits this many days for a decision
    teams_access_request_days: int = 7
    # The advisories loop (step 9) ticks this often; each agent runs on its own cadence (the
    # advisory_agents table, seeded from the registry: delivery 5 min, stock 15, location 30).
    teams_advisories_tick_seconds: float = 30.0
    # A finding cleared and found again within this many hours of its last card keeps its stamp
    # (step 13), so a count that flaps is one card, not one per run; the cap per group and hour
    # lives on the group itself (notification_groups.max_per_hour).
    teams_advisories_reannounce_hours: float = 2.0
    # The tasks loop (step 10) ticks this often; a reminder or schedule missed while the consumer
    # was down fires once if it is under the catch-up window late, else it is skipped with a note.
    teams_tasks_tick_seconds: float = 30.0
    teams_tasks_catch_up_hours: float = 6.0
    # How many active routines one person may have, until a customer's Admin sets its own
    # number from the Routines page (1 to 100; app/services/preferences, area `routines`).
    # Each routine runs a question through the assistant, so an open number is an open cost.
    teams_tasks_max_active: int = 20
    # A routine that fails this many runs in a row pauses itself and says why on its card,
    # otherwise a broken question would fail every day for ever with nobody told.
    teams_tasks_pause_after_failures: int = 3
    #: step 15: how long a routine's runs stay in the ledger and the History view
    teams_task_runs_retention_days: int = 30
    # The watches loop (step 14) ticks this often; each watch is checked on its kind's cadence
    # (deliveries, routes and measures every 60 s, products, locations and zones every 300 s). A
    # downgrade (a tier going down) must hold for the settle time before it is a change, so a
    # bouncing tier is one event. A person keeps at most this many active watches.
    teams_watches_tick_seconds: float = 30.0
    teams_watches_settle_seconds: float = 120.0
    teams_watches_limit: int = 10

    # --- HTTP API callers (app/api/service_auth.py). Every route under /api/v1 needs a bearer token
    # from this list, `name=token,name=token`; the name says which system is calling. Names listed
    # in api_admin_callers may use the admin routes. api_auth_required=false is the rollout mode: a
    # call without a token passes with a warning (api.auth.anonymous); a wrong token never passes.
    api_service_tokens: str = ""
    api_admin_callers: str = ""
    api_auth_required: bool = False

    # --- Notifications (rules → in-process bus → channels: Teams/Slack/WhatsApp) ---
    # Background worker: evaluates rules over recently-finalized transactions, publishes events to
    # the in-process bus, and the dispatcher fans them out to each customer's enabled channels.
    # Delivery is durable store-and-forward (Postgres outbox + per-channel delivery rows), so a
    # channel/internet outage never drops an alert — it is retried when connectivity returns.
    # There is deliberately NO deployment-wide on/off flag here. The switch is per tenant
    # (`customers.notifications_enabled`) and is read every tick, so it can be operated from the UI.
    # A single boot-time boolean lived here before and made that impossible: it decided whether the
    # worker task was ever created, so nothing existed at runtime to observe a change.
    notification_poll_seconds: float = 10.0
    # Streaming rules only consider transactions whose start is within this window — a flood guard so
    # enabling the worker on an existing DB doesn't replay the entire error history at once.
    notification_lookback_seconds: int = 3600
    # Exponential-ish backoff schedule (seconds) indexed by attempt count; the last value is reused
    # for every further attempt. Keeps retrying a failed delivery until it succeeds or hits the cap.
    notification_retry_backoff_seconds: list[int] = [30, 60, 300, 900, 3600]
    # After this many failed attempts a delivery is dead-lettered (status=dead) instead of retried
    # forever. Kept high so long outages (overnight, multi-hour) still recover on their own.
    notification_max_attempts: int = 50
    # How far behind the present the rule engine reads. NOT an optimisation: log_transactions.created_at
    # is stamped when Python builds the row, not when Postgres commits it, so a long Stage 2
    # transaction can commit a row whose timestamp already sits behind the cursor. Reading only up to
    # now() - this would skip that row permanently, and dedupe cannot recover something never seen.
    # Must exceed the longest Stage 2 transaction.
    notification_cursor_lag_seconds: int = 60
    # Rows the engine will read for one customer in a single tick. A truncated batch advances the
    # cursor only as far as it actually read, so a backlog is drained over several ticks rather than
    # skipped.
    notification_candidate_limit: int = 2000
    # Require a transaction to be SEALED before any rule may alert on it. Off by default: an
    # `incomplete` transaction is always gated (it routinely becomes `success`, and alerting on a
    # state that usually corrects itself would be noise; since chunk 64 the dedup_key carries the
    # status, so a later genuine flip to `error` re-alerts), but error/soft/success alert
    # immediately so a real failure is not delayed by the 15-minute seal window. Turn this on to
    # close the remaining edge - a late error entry flipping an already-responded transaction - at
    # the cost of that delay on every alert.
    notification_alert_only_sealed: bool = False
    # Deliveries attempted per drain pass. Since enqueuing no longer sends, this bounds how much
    # actually leaves the system per tick — crude pacing that keeps a burst from becoming one wall of
    # HTTP. Step 5 replaces it with a real per-channel budget; until then it is the only limiter.
    notification_delivery_batch: int = 100
    # Per-channel send ceiling within notification_rate_window_seconds. A channel overrides it with
    # {"max_per_minute": N} in its config JSONB - Teams and Slack do not throttle alike, and one
    # tenant's tight webhook should not force every other channel down to its rate. Deliveries beyond
    # the budget are RESCHEDULED, never dropped and never counted as failed attempts.
    notification_channel_max_per_minute: int = 20
    notification_rate_window_seconds: int = 60
    # Individual cards one RULE may send per rollup window before the rest are collapsed into a single
    # summary. Overridable per rule with {"burst_cap": N} in its match JSONB; 0 means "always
    # summarise, never send an individual card". Pacing protects the webhook; this protects the person
    # reading the channel, for whom 500 cards delivered slowly is still 500 cards.
    notification_rule_burst_cap: int = 5
    notification_rollup_window_seconds: int = 300
    # How long a consumer may go without publishing its position before retention stops waiting for
    # it. Blocking forever on a dead consumer fills the disk (a total outage); ignoring it loses data
    # for that one consumer (bad, but contained), so this fails in the survivable direction and logs
    # CRITICAL when it does. Generous enough that an ordinary deploy or restart never trips it, or
    # the alarm would be noise. 24 h.
    consumer_cursor_stale_after_seconds: int = 86400
    # Optional public base URL of the app/frontend; when set, alert cards include a deep link to the
    # transaction view. Empty ⇒ cards just show the transaction id/fields.
    app_public_base_url: str = ""

    # --- Log-space cleanup (disposable auto-expiry + presence sweep) ---
    # Background worker: hard-purges disposable log spaces whose expires_at is due (same purge as
    # DELETE /customers/{code}) and sweeps stale presence rows. OFF by default; the DELETE endpoint
    # works regardless of this flag.
    logspace_cleanup_worker_enabled: bool = False
    logspace_cleanup_poll_seconds: float = 3600.0  # hourly — expiry is a slow, day-scale process
    # Default TTL for a newly-created disposable: expires_at = created + this. 30 days. Used only at
    # create time to stamp expires_at; the worker then acts on the stored expires_at.
    logspace_disposable_ttl_seconds: int = 2592000  # 30 days
    # Presence rows not refreshed within this window are considered stale — filtered out on read and
    # bulk-swept by the worker. 12 h, so a closed/crashed client stops showing as "present".
    logspace_presence_ttl_seconds: int = 43200  # 12 hours


settings = Settings()
