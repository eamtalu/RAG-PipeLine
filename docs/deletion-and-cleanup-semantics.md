# Deletion & Cleanup Semantics

Reference for what each "delete" action removes vs keeps. There are **two distinct delete actions**;
they are very different in blast radius. Verify against the code before relying on details.

- Single SSH server delete → `app/api/v1/log_sources.py::delete_ssh_source` + `LogSshSourceRepository.delete`.
- Permanent logspace delete → `app/services/logspace_cleanup.py::purge_logspace` (called by `DELETE /api/v1/customers/{code}` and the auto-expiry worker).

---

## 1. Delete a single SSH server — `DELETE /api/v1/logs/ssh-sources/{id}`

**Scope: the connection and its resume state only. Collected logs are kept.**

Removes:
- The `log_ssh_sources` row (host/port/user, auth, pinned fingerprint).
- Its `log_ssh_file_checkpoints` — deleted automatically by the FK `ON DELETE CASCADE` (`log_ssh_file_checkpoint.py`: `ForeignKey("log_ssh_sources.id", ondelete="CASCADE")`).

Keeps:
- **All ingested logs** (`log_entries` / `log_transactions`). They are keyed by `(customer_code, entry_hash)` and only carry the source as a text label (`log_entries.source_file`) — there is **no FK to the source**, so deleting the server does not touch the data it collected.
- **Stored handheld telemetry**, when the server is a telemetry source (`handheld_events`, `handheld_sessions`, `handheld_devices`, `source_rejected_lines`). These carry the source as a text label (`source_name`) only, like the WMS logs.
- **Fetch-run history** (`log_ssh_fetch_runs`). `source_id` has **no FK**, so past runs remain (now referencing a deleted source id). The history list still shows them.

Functional impact:
- **One of several servers:** the other servers are unaffected and keep polling; the customer's poll loop continues with the remaining sources.
- **The only / last enabled server:** the customer now has 0 enabled sources → the poller supervisor reaps that customer's loop within one reconcile tick (~`ssh_poll_reconcile_seconds`). Polling stops cleanly for that customer.
- **Mid-fetch delete:** graceful/isolated — `_record_success`/`_record_failure` do `db.get → None → no-op`; a stray checkpoint write hits the FK and is caught by per-source error isolation; a tracked run loads 0 sources and completes. No damage to other servers. (There is no auto-cancel of an in-flight run on delete.)

Gotcha:
- **Re-adding the same server** is treated as brand-new (its checkpoints cascaded away) → the first fetch re-transfers/backfills all current files (content dedup drops duplicate rows, but bytes are re-pulled). Re-onboard with a start point (`mode:"seed"` = from now, or `mode:"timestamp"`) to avoid it — same as a fresh add.

---

## 2. Permanent logspace delete — `DELETE /api/v1/customers/{code}` (`purge_logspace`)

**Scope: a complete, irreversible hard-purge of everything keyed to that `customer_code`.** This is a real purge, not a soft deactivate.

In one committed transaction it deletes, for the `customer_code`:
1. **All ingested log data** — `log_entries` and `log_transactions` (via `Job` FK `ON DELETE CASCADE`), plus `jobs`, `chunks`, `chunks_entity`, the embedding queue, and the pgvector `embeddings` rows (embeddings have no FK, so their ids are gathered from the tenant's chunks/entities and deleted explicitly first).
2. **All SSH connections** — `log_ssh_sources`.
3. **All checkpoints** — `log_ssh_file_checkpoints`.
4. **All fetch-run history** — `log_ssh_fetch_runs`.
5. **Regroup state** — `log_regroup_runs`, `log_regroup_pending`.
6. **Handheld telemetry** - `handheld_events`, `handheld_sessions`, `handheld_devices`, `source_rejected_lines` (`purge_handheld_telemetry` in `logspace_cleanup.py`). The full wipe of a logspace's logs, `DELETE /api/v1/logs/data?confirm=true`, removes them too and reports `handheld_events_deleted`.
7. **Saved views & notifications** — `saved_views`, notification events / rules / channels.
8. **The logspace itself** — the `customers` registry row for that `customer_code`.

Functional impact:
- **The `customer_code` no longer exists.** Every subsequent API call carrying that `X-Customer-Code` returns **404** (all endpoints are gated by the customer-exists dependency).
- **Polling stops for the tenant** (no enabled sources remain → its poll loop is reaped next reconcile tick).
- **In-flight fetches during a purge** degrade gracefully (source/customer gone → bookkeeping no-ops, stray writes fail in isolation, tracked runs load 0 sources and finish).
- **Irreversible** — nothing is recoverable. The frontend must gate this behind a strong confirmation ("permanently deletes all logs and servers for this space — cannot be undone").

---

## 3. Retention of handheld telemetry (not a delete action, but it deletes)

**Scope: old telemetry rows only, on every logspace, without anyone asking.**

- `handheld_events` is not partitioned by day, so its old rows are deleted in small batches on the hourly partition worker tick (`app/services/source_ingestion/handheld_telemetry/retention.py`).
- A row goes `handheld_events_retention_days` (60) after it was stored (`ingested_at`), never by the handheld's own clock.
- Sessions and handhelds are recomputed in the same transaction; a session or handheld with nothing left is removed.
- `source_rejected_lines` are pruned by their own `created_at` with the same number of days.
- WMS data is not touched by this; its retention is the daily partitions.

---

## Contrast at a glance

| | Delete one SSH server | Delete logspace (purge) |
|---|---|---|
| SSH connection(s) | that one removed | all removed |
| Checkpoints | that source's removed (cascade) | all removed |
| Fetch-run history | **kept** (no FK) | all removed (by `customer_code`) |
| Ingested logs (`log_entries`/`log_transactions`) | **kept** | all removed (Job cascade) |
| Handheld telemetry (4 tables) | **kept** | all removed |
| Embeddings / chunks / jobs | untouched | all removed |
| Saved views / notifications | untouched | all removed |
| The logspace (`customers` row) | untouched | removed |
| Other servers of the tenant | untouched | n/a (tenant gone) |
| Reversible | n/a | no — hard purge |
