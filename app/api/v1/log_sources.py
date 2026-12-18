"""Remote SSH log-source API — manage a tenant's Windows Servers and pull their logs.

A customer can register one or more `LogSshSource` rows (each a Windows Server running OpenSSH),
test connectivity, and trigger an on-demand pull (now, or from a timestamp). The pull reuses the
existing Stage 1 ingest + Stage 2 finalize; it runs in the background and is polled like a Job.
"""

import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.settings import settings
from app.config.database import get_session
from app.api.deps import get_current_customer, get_active_customer
from app.persistence.models.log_ssh_source import LogSshSource, WMS_SERVER_LOG_FORMAT
from app.persistence.models.log_ssh_fetch_run import (
    LogSshFetchRun, LogSshFetchRunStatus, LogSshFetchMode, LogSshFetchPhase,
)
from app.persistence.repositories.log_ssh_source_repository import (
    LogSshSourceRepository, get_log_ssh_source_repository,
)
from app.services.mnp_log_ingestion.remote import ssh_client, secrets
from app.services.mnp_log_ingestion.remote.remote_fetcher import run_ssh_fetch_tracked
from app.services.source_ingestion.ingestors import creatable_log_formats, label_of

router = APIRouter(prefix="/logs", tags=["log-sources"])

# strong refs to in-flight background fetch tasks, keyed by run_id (so cancel can find its task;
# asyncio only weak-refs tasks). Discarded on completion via add_done_callback.
_fetch_tasks: dict[uuid.UUID, asyncio.Task] = {}


# --------------------------------------------------------------------------- schemas
class SshSourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, description="tenant-local label, e.g. 'prod-wms-1'")
    host: str = Field(..., min_length=1)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(..., min_length=1)
    remote_log_dir: str = Field(..., min_length=1, description="POSIX path on the server, e.g. 'C:/logs/m3'")
    file_glob: str = Field(default="*.log")
    log_format: str = Field(default=WMS_SERVER_LOG_FORMAT, min_length=1, max_length=32,
                            description="the kind of log in this folder; fixed once created")
    enabled: bool = Field(default=False, description="include in the background poller")
    poll_interval_seconds: float | None = Field(default=None, ge=5)
    # auth — provide a key file path on the backend host, OR inline PEM material (encrypted at rest)
    private_key_path: str | None = None
    private_key: str | None = Field(default=None, description="PEM private key; stored Fernet-encrypted")
    key_passphrase: str | None = None


class SshSourceUpdate(BaseModel):
    host: str | None = Field(default=None, min_length=1)
    port: int | None = Field(default=None, ge=1, le=65535)
    username: str | None = Field(default=None, min_length=1)
    remote_log_dir: str | None = Field(default=None, min_length=1)
    file_glob: str | None = None
    #: Sent as null to drop a start point the source still owes ("from now" chosen while there
    #: was nothing to apply it to). "All existing history" sends it; a plain enable does not,
    #: because that is a resume. Only null is accepted: a start is set by a fetch, never here.
    pending_start_mode: None = None
    # accepted only so that an attempt to change it is refused by name instead of ignored
    log_format: str | None = Field(default=None, max_length=32)
    enabled: bool | None = None
    poll_interval_seconds: float | None = Field(default=None, ge=5)
    private_key_path: str | None = None
    private_key: str | None = None
    key_passphrase: str | None = None


class FetchRemoteRequest(BaseModel):
    source_id: uuid.UUID | None = Field(default=None, description="one source; omit to fetch all the tenant's")
    from_timestamp: datetime | None = Field(default=None, description="ensure coverage from this time")
    mode: LogSshFetchMode | None = Field(default=None, description="incremental | timestamp | full")


def _auth_method(src: LogSshSource) -> str:
    if src.private_key_path:
        return "path"
    if src.private_key_enc:
        return "inline"
    return "none"


def _effective_poll_seconds(src: LogSshSource) -> float:
    """Resolved cadence: the source's own interval, else the global default."""
    return float(src.poll_interval_seconds) if src.poll_interval_seconds else settings.ssh_log_fetcher_poll_seconds


def _status(src: LogSshSource) -> str:
    """Server-computed connection status the frontend renders (single source of truth):
    live | stale | degraded | waiting | pending | auto_disabled | disabled. See the design doc §9.6."""
    if not src.enabled:
        return "auto_disabled" if src.auto_disabled_at else "disabled"
    if src.last_attempt_at is None:
        return "pending"                 # enabled but never polled yet
    if src.last_error:
        return "degraded"                # enabled and currently failing (last_error clears on success)
    if src.waiting_reason and _was_attempted_lately(src):
        return "waiting"                 # the server answers; the folder or file is not there yet
    if src.last_ok_at is not None:
        age = (datetime.now(timezone.utc) - src.last_ok_at).total_seconds()
        if age <= 3 * _effective_poll_seconds(src):
            return "live"
    return "stale"                       # enabled, no recent successful poll


def _was_attempted_lately(src: LogSshSource) -> bool:
    """Whether the last poll is recent enough for what it found to still be said as a fact.

    (polled 30 s ago, every 60 s) -> True ; (polled an hour ago, every 60 s) -> False: the
    poller has stopped looking, so "waiting" would be a guess and the row reads "stale".
    """
    age = (datetime.now(timezone.utc) - src.last_attempt_at).total_seconds()
    return age <= 3 * _effective_poll_seconds(src)


def _to_out(src: LogSshSource) -> dict:
    """Public view — never leaks key material or passphrases."""
    return {
        "id": str(src.id),
        "customer_code": src.customer_code,
        "name": src.name,
        "host": src.host,
        "port": src.port,
        "username": src.username,
        "remote_log_dir": src.remote_log_dir,
        "file_glob": src.file_glob,
        "log_format": src.log_format,
        "log_format_label": label_of(src.log_format),
        "enabled": src.enabled,
        "poll_interval_seconds": src.poll_interval_seconds,
        "effective_poll_seconds": _effective_poll_seconds(src),
        "auth_method": _auth_method(src),
        "host_key_fingerprint": src.host_key_fingerprint,
        "status": _status(src),
        "waiting_reason": src.waiting_reason,
        # a start point kept for the first file: "seed" (from now), "timestamp", or null
        "pending_start_mode": src.pending_start_mode,
        "pending_start_from": (src.pending_start_from.isoformat()
                               if src.pending_start_from else None),
        "last_ok_at": src.last_ok_at.isoformat() if src.last_ok_at else None,
        "last_attempt_at": src.last_attempt_at.isoformat() if src.last_attempt_at else None,
        "last_error": src.last_error,
        "consecutive_failures": src.consecutive_failures,
        "auto_disabled_at": src.auto_disabled_at.isoformat() if src.auto_disabled_at else None,
        "created_at": src.created_at.isoformat() if src.created_at else None,
        "updated_at": src.updated_at.isoformat() if src.updated_at else None,
    }


def _encrypt_auth(values: dict, *, key_path: str | None, key_pem: str | None, passphrase: str | None) -> None:
    """Fold auth fields into a values dict for create/update, encrypting inline material. A key_path
    and inline PEM are mutually exclusive — setting one clears the other."""
    try:
        if key_path is not None:
            values["private_key_path"] = key_path or None
            if key_path:
                values["private_key_enc"] = None
        if key_pem:
            values["private_key_enc"] = secrets.encrypt(key_pem)
            values["private_key_path"] = None
        if passphrase is not None:
            values["key_passphrase_enc"] = secrets.encrypt(passphrase) if passphrase else None
    except secrets.SecretsError as exc:
        raise HTTPException(400, detail=str(exc))


# --------------------------------------------------------------------------- CRUD
@router.get("/ssh-sources")
async def list_ssh_sources(customer: str = Depends(get_current_customer),
                           repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    return {"sources": [_to_out(s) for s in await repo.list_for_customer(customer)]}


@router.get("/ssh-sources/log-formats")
async def list_log_formats(customer: str = Depends(get_current_customer)):
    """The kinds of log a new source may be created with on this server, for the form's choice.

    Declared before `/ssh-sources/{source_id}`, or that route would take "log-formats" for an id.
    """
    return {"log_formats": [{"key": key, "label": label_of(key)}
                            for key in creatable_log_formats()]}


@router.post("/ssh-sources", status_code=201)
async def create_ssh_source(body: SshSourceCreate,
                            customer: str = Depends(get_active_customer),
                            repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    if await repo.get_by_name(customer, body.name):
        raise HTTPException(409, detail=f"A source named {body.name!r} already exists for this customer.")
    if not body.private_key_path and not body.private_key:
        raise HTTPException(400, detail="Provide private_key_path or private_key for SSH key auth.")
    if body.log_format not in creatable_log_formats():
        raise HTTPException(422, detail=f"A source cannot be created with log_format "
                                        f"{body.log_format!r}. Allowed: "
                                        f"{', '.join(creatable_log_formats())}.")
    values = dict(customer_code=customer, name=body.name, host=body.host, port=body.port,
                  username=body.username, remote_log_dir=body.remote_log_dir, file_glob=body.file_glob,
                  log_format=body.log_format,
                  enabled=body.enabled, poll_interval_seconds=body.poll_interval_seconds)
    _encrypt_auth(values, key_path=body.private_key_path, key_pem=body.private_key,
                  passphrase=body.key_passphrase)
    return _to_out(await repo.create(**values))


@router.get("/ssh-sources/{source_id}")
async def get_ssh_source(source_id: uuid.UUID, customer: str = Depends(get_current_customer),
                         repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    src = await repo.get(customer, source_id)
    if not src:
        raise HTTPException(404, detail="SSH source not found")
    return _to_out(src)


@router.patch("/ssh-sources/{source_id}")
async def update_ssh_source(source_id: uuid.UUID, body: SshSourceUpdate,
                            customer: str = Depends(get_active_customer),
                            repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    src = await repo.get(customer, source_id)
    if not src:
        raise HTTPException(404, detail="SSH source not found")
    fields = body.model_dump(exclude_unset=True)
    # The kind is fixed for the life of a source: its checkpoints say how many bytes were read AS
    # that kind, so the same bytes would never be read as the new one.
    requested_format = fields.pop("log_format", None)
    if requested_format is not None and requested_format != src.log_format:
        raise HTTPException(409, detail=(
            f"The log_format of a source cannot be changed (it is {src.log_format!r}). "
            "Delete this source and create a new one with the other kind."))
    # secrets handled separately so they're encrypted, not stored raw
    key_path = fields.pop("private_key_path", None) if "private_key_path" in fields else None
    key_pem = fields.pop("private_key", None) if "private_key" in fields else None
    passphrase = fields.pop("key_passphrase", None) if "key_passphrase" in fields else None
    values = dict(fields)
    if key_path is not None or key_pem is not None or passphrase is not None:
        # if the connection details change, an old pinned fingerprint may no longer apply
        _encrypt_auth(values, key_path=key_path, key_pem=key_pem, passphrase=passphrase)
    if "pending_start_mode" in fields:
        values["pending_start_from"] = None  # the pair goes together
    if any(k in fields for k in ("host", "port", "username")):
        values["host_key_fingerprint"] = None  # re-pin on next connect
    # A hint about what was not there describes the old place; the next test or poll says anew.
    if any(k in fields for k in ("host", "port", "remote_log_dir", "file_glob")):
        values["waiting_reason"] = None
    # Re-enabling arms the circuit breaker afresh: clear the failure counter and the auto-disable
    # marker so a source resumed after an outage starts clean (see design doc §4.5).
    if fields.get("enabled") is True:
        values["consecutive_failures"] = 0
        values["auto_disabled_at"] = None
    return _to_out(await repo.update(src, **values))


@router.delete("/ssh-sources/{source_id}", status_code=204)
async def delete_ssh_source(source_id: uuid.UUID, customer: str = Depends(get_active_customer),
                            repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    src = await repo.get(customer, source_id)
    if not src:
        raise HTTPException(404, detail="SSH source not found")
    await repo.delete(src)


@router.post("/ssh-sources/{source_id}/test")
async def test_ssh_source(source_id: uuid.UUID, customer: str = Depends(get_active_customer),
                          repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    """Connect, list the remote dir, and pin the host fingerprint on first success."""
    src = await repo.get(customer, source_id)
    if not src:
        raise HTTPException(404, detail="SSH source not found")
    try:
        # One bound for the whole test. Each step has its own timeout, but they add up to
        # minutes, and the dialog runs this test after every save.
        result = await asyncio.wait_for(ssh_client.test_connection(src),
                                        timeout=settings.ssh_test_timeout_seconds)
    except asyncio.TimeoutError:
        raise HTTPException(502, detail=(
            f"The connection test timed out after {settings.ssh_test_timeout_seconds:.0f}s: "
            f"{src.host} did not answer in time."))
    except ssh_client.SshHostKeyMismatch as exc:
        raise HTTPException(409, detail=str(exc))
    except (ssh_client.SshConnectionError, ssh_client.SshConfigError, secrets.SecretsError) as exc:
        raise HTTPException(502, detail=str(exc))
    # The test's finding stays on the row, so it can be read later without testing again: the
    # hint of a kind that waits, or nothing once a file was found. A row with auto-poll off
    # is never polled, so this is the only way it gets one.
    found = {"waiting_reason": result.get("waiting")}
    if not src.host_key_fingerprint and result.get("fingerprint"):
        found["host_key_fingerprint"] = result["fingerprint"]
    await repo.update(src, **found)
    return {"ok": True, **result}


# --------------------------------------------------------------------------- fetch
def _run_out(run: LogSshFetchRun) -> dict:
    return {
        "run_id": str(run.id),
        "customer_code": run.customer_code,
        "source_id": str(run.source_id) if run.source_id else None,
        "mode": run.mode.value,
        "requested_from": run.requested_from.isoformat() if run.requested_from else None,
        "status": run.status.value,
        "phase": run.phase.value if run.phase else None,
        "progress": run.progress,
        "files_considered": run.files_considered,
        "files_fetched": run.files_fetched,
        "bytes_fetched": run.bytes_fetched,
        "entries_ingested": run.entries_ingested,
        "error": run.error,
        "result": run.result,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


async def _running_run_id(db: AsyncSession, customer: str, source_id: uuid.UUID | None):
    """The id of an in-flight run for this (customer, source), or None. Used to reject a duplicate."""
    stmt = select(LogSshFetchRun.id).where(
        LogSshFetchRun.customer_code == customer,
        LogSshFetchRun.status == LogSshFetchRunStatus.running,
    )
    stmt = stmt.where(LogSshFetchRun.source_id == source_id if source_id is not None
                      else LogSshFetchRun.source_id.is_(None))
    return await db.scalar(stmt)


@router.post("/fetch-remote", status_code=202)
async def fetch_remote(body: FetchRemoteRequest, customer: str = Depends(get_active_customer),
                       db: AsyncSession = Depends(get_session),
                       repo: LogSshSourceRepository = Depends(get_log_ssh_source_repository)):
    """Trigger a background pull from the tenant's Windows Server(s). NON-BLOCKING: returns 202 + a
    run_id; poll GET /logs/fetch-remote/runs/{run_id} until status is completed/failed/cancelled.

    Ownership contract: a manual fetch of an `enabled` (auto-polled) source is 409'd — disable it
    first; a "fetch all" (source_id omitted) pulls only the disabled sources. A second request while
    a run is already in progress is 409'd, echoing the in-flight run_id so the UI can attach to it.
    """
    if body.source_id is not None:
        src = await repo.get(customer, body.source_id)
        if not src:
            raise HTTPException(404, detail="SSH source not found")
        if src.enabled:
            raise HTTPException(409, detail="Source is auto-polled; disable it before fetching manually.")
    existing = await _running_run_id(db, customer, body.source_id)
    if existing is not None:
        raise HTTPException(409, detail={"message": "A fetch is already in progress for this target",
                                         "run_id": str(existing)})
    mode = body.mode or (LogSshFetchMode.timestamp if body.from_timestamp else LogSshFetchMode.incremental)

    run = LogSshFetchRun(customer_code=customer, source_id=body.source_id, mode=mode,
                         requested_from=body.from_timestamp)
    db.add(run)
    await db.commit()
    await db.refresh(run)

    task = asyncio.create_task(
        run_ssh_fetch_tracked(run.id, customer, body.source_id, mode, body.from_timestamp)
    )
    _fetch_tasks[run.id] = task
    task.add_done_callback(lambda t, rid=run.id: _fetch_tasks.pop(rid, None))
    return {"run_id": str(run.id), "status": run.status.value, "mode": mode.value,
            "poll": f"/api/v1/logs/fetch-remote/runs/{run.id}"}


@router.get("/fetch-remote/runs")
async def list_fetch_runs(customer: str = Depends(get_current_customer),
                          db: AsyncSession = Depends(get_session),
                          source_id: uuid.UUID | None = Query(default=None),
                          status: LogSshFetchRunStatus | None = Query(default=None),
                          limit: int = Query(default=50, ge=1, le=200),
                          offset: int = Query(default=0, ge=0)):
    """Fetch-run history for the tenant, newest first. Optional `source_id` / `status` filters."""
    stmt = select(LogSshFetchRun).where(LogSshFetchRun.customer_code == customer)
    if source_id is not None:
        stmt = stmt.where(LogSshFetchRun.source_id == source_id)
    if status is not None:
        stmt = stmt.where(LogSshFetchRun.status == status)
    stmt = stmt.order_by(LogSshFetchRun.created_at.desc()).limit(limit).offset(offset)
    runs = (await db.execute(stmt)).scalars().all()
    return {"runs": [_run_out(r) for r in runs]}


@router.get("/fetch-remote/runs/{run_id}")
async def get_fetch_run(run_id: uuid.UUID, customer: str = Depends(get_current_customer),
                        db: AsyncSession = Depends(get_session)):
    run = await db.get(LogSshFetchRun, run_id)
    if not run or run.customer_code != customer:
        raise HTTPException(404, detail="Fetch run not found")
    return _run_out(run)


@router.post("/fetch-remote/runs/{run_id}/cancel")
async def cancel_fetch_run(run_id: uuid.UUID, customer: str = Depends(get_active_customer),
                           db: AsyncSession = Depends(get_session)):
    """Cancel an in-flight fetch: 404 if not the tenant's; 409 (no-op) if already terminal; otherwise
    cancel the background task and mark the run `cancelled`. Already-ingested bytes stay (dedup-safe)
    and the next fetch resumes from the last checkpoint."""
    run = await db.get(LogSshFetchRun, run_id)
    if not run or run.customer_code != customer:
        raise HTTPException(404, detail="Fetch run not found")
    if run.status != LogSshFetchRunStatus.running:
        raise HTTPException(409, detail=f"Run is already {run.status.value}; nothing to cancel")
    task = _fetch_tasks.get(run_id)
    if task is not None:
        task.cancel()
    run.status = LogSshFetchRunStatus.cancelled
    run.phase = LogSshFetchPhase.done
    run.error = "Cancelled by operator"
    run.finished_at = datetime.now(timezone.utc)
    await db.commit()
    return {"run_id": str(run_id), "status": run.status.value}
