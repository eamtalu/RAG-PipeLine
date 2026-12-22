"""Full hard-purge of a log space (customer_code) and everything it owns.

Shared by DELETE /api/v1/customers/{code} and the auto-expiry worker. A disposable log space owns a
brand-new customer_code (1:1) into which logs are ingested; deleting it is a real purge, not a soft
deactivate. Permanent spaces are purged the same way on admin delete.

Cascade map (so this stays correct as the schema grows):
  - Deleting `jobs` for the tenant CASCADEs to chunks, chunks_entity, embedding_queue, log_entries,
    log_transactions (all FK job_id ON DELETE CASCADE).
  - `log_source_objects` has NO job/tenant FK, so it is deleted explicitly — and its downloaded
    bytes are unlinked from object storage first, or they outlive the purge as orphan files.
  - `log_entry_assignment` likewise has no FK (they were removed so daily partitions can be
    dropped), so it too is deleted explicitly.
  - The raw pgvector `embeddings` table is keyed by chunk/entity id with NO foreign key, so it is
    purged explicitly here (by the ids of the tenant's chunks/entities) before the jobs go.
  - Deleting `notification_events` CASCADEs its deliveries; deleting `log_ssh_sources` CASCADEs its
    file checkpoints.
  - Deleting the `customers` row CASCADEs customer_display_names + logspace_presence.
  - The nine `analytics_*` tables have NO foreign key of any kind: `customer_code` is a soft tenant key
    there, exactly as it is on `log_entry_assignment`. So nothing cascades on their behalf and every one
    is deleted explicitly (F13). A table missing from that loop leaves its rows behind forever, and
    nobody looks at a deleted tenant's data again.
The remaining customer_code-keyed tables have no job/tenant FK, so they are deleted explicitly.
"""

import logging

from sqlalchemy import select, delete, text, bindparam
from sqlalchemy.ext.asyncio import AsyncSession

from app.persistence.models.customer import Customer
from app.persistence.models.job import Job
from app.persistence.models.chunk import Chunk
from app.persistence.models.ChunkEntity import ChunkEntity
from app.persistence.models.saved_view import SavedView
from app.persistence.models.log_regroup_run import LogRegroupRun
from app.persistence.models.log_regroup_pending import LogRegroupPending
from app.persistence.models.log_ssh_source import LogSshSource
from app.persistence.models.log_ssh_file_checkpoint import LogSshFileCheckpoint
from app.persistence.models.log_ssh_fetch_run import LogSshFetchRun
from app.persistence.models.log_entry_assignment import LogEntryAssignment
from app.persistence.models.log_source_object import LogSourceObject
from app.persistence.models.handheld_telemetry import (
    HandheldDevice, HandheldEvent, HandheldSession,
)
from app.persistence.models.source_rejected_line import SourceRejectedLine
from app.persistence.models.analytics_pending_window import AnalyticsPendingWindow
from app.persistence.models.analytics_fact import AnalyticsFact, AnalyticsFactLedger
from app.persistence.models.analytics_record_fact import AnalyticsRecordFact
from app.persistence.models.analytics_ml import AnalyticsFeatureSet, AnalyticsPrediction
from app.persistence.models.analytics_forecast import (AnalyticsForecastAccuracy, AnalyticsForecastRun,
                                                       AnalyticsForecastSeries)
from app.persistence.models.analytics_at_risk import (AnalyticsAtRiskCheck, AnalyticsAtRiskDelivery,
                                                      AnalyticsAtRiskRouteProfile, AnalyticsAtRiskSettings,
                                                      AnalyticsAtRiskTenantState)
from app.persistence.models.analytics_settlement import AnalyticsSettledRow, AnalyticsSettlement
from app.persistence.models.analytics_lookup import AnalyticsLookup, AnalyticsLookupValue
from app.persistence.models.analytics_field_meaning import AnalyticsFieldMeaning
from app.persistence.models.analytics_transaction_registry import AnalyticsTransactionRegistry
from app.persistence.models.analytics_field_registry import AnalyticsFieldRegistry
from app.persistence.models.analytics_metric import AnalyticsMetric
from app.persistence.models.analytics_rollup import (AnalyticsHourlyRollup, AnalyticsDailyRollup,
                                                     AnalyticsMonthlyRollup)
from app.persistence.models.analytics_tenant_state import AnalyticsTenantState
from app.persistence.models.analytics_quality_issue import AnalyticsQualityIssue
from app.persistence.storage.local import LocalStorage
from app.settings import settings
from app.persistence.models.notification import (
    CustomerNotificationChannel,
    NotificationRule,
    NotificationEvent,
)
from app.persistence.models.agent_run import AgentRun
from app.persistence.models.agent_trace import AgentTrace
from app.persistence.models.agent_in_flight import AgentInFlight
from app.persistence.models.quota_window import QuotaWindow
from app.persistence.models.usage_daily import UsageDaily
from app.persistence.models.agent_usage_event import AgentUsageEvent
from app.persistence.models.workflow_run import WorkflowRun, WorkflowStep
from app.persistence.models.mcp import McpActionApproval, McpPinnedTool, McpServer
from app.persistence.models.agent_focus_subject import AgentFocusSubject
from app.persistence.models.agent_pending_choice import AgentPendingChoice
from app.persistence.models.tenant_secret import TenantSecret

logger = logging.getLogger(__name__)


async def purge_source_objects_files(db: AsyncSession, customer_code: str) -> int:
    """Unlink the stored bytes for a tenant's ingest-queue rows. Returns how many files were removed.

    Shared by the tenant purge and the full-wipe API so both close the same orphan-file hole.
    """
    keys = list((await db.execute(
        select(LogSourceObject.storage_key).where(LogSourceObject.customer_code == customer_code)
    )).scalars().all())
    if not keys:
        return 0
    storage = LocalStorage(settings.upload_dir)
    removed = 0
    for key in keys:
        try:
            if await storage.exists(key):
                await storage.delete(key)
                removed += 1
        except Exception:  # a missing/locked file must never abort an explicit purge
            logger.warning("could not delete stored log bytes %r during purge of %r",
                           key, customer_code, exc_info=True)
    return removed


async def purge_handheld_telemetry(db: AsyncSession, customer_code: str) -> int:
    """Remove a data space's handheld telemetry and its refused lines; returns events removed.

    None of these tables has a job or tenant foreign key (chunk 364), so nothing cascades to
    them and a purge or a wipe that forgot them would leave the rows behind. Used by the tenant
    purge below and by the full wipe of a data space's logs (`DELETE /logs/data`).
    """
    events = await db.execute(
        delete(HandheldEvent).where(HandheldEvent.customer_code == customer_code))
    for model in (HandheldSession, HandheldDevice, SourceRejectedLine):
        await db.execute(delete(model).where(model.customer_code == customer_code))
    return events.rowcount or 0


async def _purge_source_objects(db: AsyncSession, customer_code: str) -> None:
    removed = await purge_source_objects_files(db, customer_code)
    await db.execute(delete(LogSourceObject).where(LogSourceObject.customer_code == customer_code))
    if removed:
        logger.info("Purge %r: removed %d stored ingest file(s)", customer_code, removed)


async def purge_logspace(db: AsyncSession, customer_code: str) -> bool:
    """Hard-delete a log space and all data keyed by its customer_code. Commits on success.

    Returns False (and makes no changes) if the code is not a registered customer.
    """
    exists = await db.scalar(select(Customer.id).where(Customer.customer_code == customer_code))
    if exists is None:
        return False

    # 1) Raw pgvector embeddings — no FK, keyed by the string id of each chunk/entity. Collect those
    #    ids from the tenant's jobs and delete the matching rows before the jobs (and their chunks) go.
    job_ids = list(
        (await db.execute(select(Job.id).where(Job.customer_code == customer_code))).scalars().all()
    )
    if job_ids:
        chunk_ids = list(
            (await db.execute(select(Chunk.id).where(Chunk.job_id.in_(job_ids)))).scalars().all()
        )
        entity_ids = list(
            (await db.execute(select(ChunkEntity.id).where(ChunkEntity.job_id.in_(job_ids)))).scalars().all()
        )
        emb_ids = [str(i) for i in (*chunk_ids, *entity_ids)]
        if emb_ids:
            stmt = text("DELETE FROM embeddings WHERE id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            )
            await db.execute(stmt, {"ids": emb_ids})

    # 2a) Assignments have NO foreign key to cascade from — the FKs were removed so that daily
    #     partitions can be dropped — so the jobs cascade below never reaches them.
    await db.execute(delete(LogEntryAssignment).where(
        LogEntryAssignment.customer_code == customer_code))

    # 2a-analytics) F13: the analytics platform keys on `customer_code`, a SOFT tenant key with no
    #     foreign key anywhere, exactly like log_entry_assignment. So nothing cascades on its behalf and
    #     each table must be deleted explicitly. A table missing from this list leaves its rows behind
    #     forever, and nobody looks at a deleted tenant's data again.
    #
    #     Note this is the OPPOSITE of what F12 asks for on the ordinary delete paths. There, a window's
    #     contents changed and the fix is to publish a ticket so the range diff corrects the totals.
    #     Here the TENANT is going away, so correcting its totals is meaningless: publishing a ticket
    #     would have the worker try to fold a tenant that no longer exists.
    # R1 added the two registry tables. This list is enumerated BY NAME, so nothing warns you when a
    # new analytics table is missing from it - a tenant delete would simply leave its rows orphaned.
    # Chunk 144 added the five deliveries-at-risk tables and, found missing while doing so, the
    # settlement, lookup and field-meaning tables that chunks 100 to 129 introduced.
    for _analytics in (AnalyticsQualityIssue, AnalyticsMonthlyRollup, AnalyticsDailyRollup,
                       AnalyticsHourlyRollup, AnalyticsFactLedger, AnalyticsFact,
                       AnalyticsTenantState, AnalyticsMetric, AnalyticsPendingWindow,
                       AnalyticsTransactionRegistry, AnalyticsFieldRegistry, AnalyticsFieldMeaning,
                       AnalyticsRecordFact, AnalyticsPrediction,
                       AnalyticsFeatureSet, AnalyticsForecastAccuracy, AnalyticsForecastSeries,
                       AnalyticsForecastRun,
                       AnalyticsSettledRow, AnalyticsSettlement, AnalyticsLookupValue, AnalyticsLookup,
                       AnalyticsAtRiskCheck, AnalyticsAtRiskDelivery, AnalyticsAtRiskRouteProfile,
                       AnalyticsAtRiskSettings, AnalyticsAtRiskTenantState):
        await db.execute(delete(_analytics).where(_analytics.customer_code == customer_code))

    # 2b) Jobs → cascades chunks, chunks_entity, embedding_queue, log_entries, log_transactions.
    await db.execute(delete(Job).where(Job.customer_code == customer_code))

    # 2c) Ingest-queue rows have NO job/tenant FK cascade, so they must be deleted explicitly — and
    #     their downloaded bytes unlinked first, or the files sit in ./uploads forever with nothing
    #     left referencing them. Best-effort per file: a missing/unreadable file must not abort a
    #     purge that the operator explicitly asked for.
    await _purge_source_objects(db, customer_code)
    await purge_handheld_telemetry(db, customer_code)

    # 3) Remaining customer_code-keyed tables that have no job/tenant FK cascade.
    await db.execute(delete(LogRegroupRun).where(LogRegroupRun.customer_code == customer_code))
    await db.execute(delete(LogRegroupPending).where(LogRegroupPending.customer_code == customer_code))
    await db.execute(delete(LogSshFetchRun).where(LogSshFetchRun.customer_code == customer_code))
    await db.execute(delete(LogSshFileCheckpoint).where(LogSshFileCheckpoint.customer_code == customer_code))
    await db.execute(delete(LogSshSource).where(LogSshSource.customer_code == customer_code))
    await db.execute(delete(SavedView).where(SavedView.customer_code == customer_code))
    # events first — cascades notification_deliveries; then rules + channels.
    await db.execute(delete(NotificationEvent).where(NotificationEvent.customer_code == customer_code))
    await db.execute(delete(NotificationRule).where(NotificationRule.customer_code == customer_code))
    await db.execute(delete(CustomerNotificationChannel).where(
        CustomerNotificationChannel.customer_code == customer_code))
    # The tenant's sealed secrets (webhook URLs), its agent run ledger and its stored run traces:
    # soft tenant key, no FK.
    await db.execute(delete(TenantSecret).where(TenantSecret.customer_code == customer_code))
    await db.execute(delete(AgentRun).where(AgentRun.customer_code == customer_code))
    await db.execute(delete(AgentTrace).where(AgentTrace.customer_code == customer_code))
    await db.execute(delete(AgentInFlight).where(AgentInFlight.customer_code == customer_code))
    await db.execute(delete(QuotaWindow).where(QuotaWindow.customer_code == customer_code))
    await db.execute(delete(UsageDaily).where(UsageDaily.customer_code == customer_code))
    await db.execute(
        delete(AgentUsageEvent).where(AgentUsageEvent.customer_code == customer_code))
    await db.execute(
        delete(AgentFocusSubject).where(AgentFocusSubject.customer_code == customer_code))
    await db.execute(
        delete(AgentPendingChoice).where(AgentPendingChoice.customer_code == customer_code))
    # workflow state: steps first, though deleting the run would cascade them too
    await db.execute(delete(WorkflowStep).where(WorkflowStep.customer_code == customer_code))
    await db.execute(delete(WorkflowRun).where(WorkflowRun.customer_code == customer_code))
    # approved MCP servers with their pins, and the approvals of writes
    await db.execute(
        delete(McpActionApproval).where(McpActionApproval.customer_code == customer_code))
    await db.execute(delete(McpPinnedTool).where(McpPinnedTool.customer_code == customer_code))
    await db.execute(delete(McpServer).where(McpServer.customer_code == customer_code))

    # 4) The tenant row → cascades customer_display_names + logspace_presence.
    await db.execute(delete(Customer).where(Customer.customer_code == customer_code))

    await db.commit()
    logger.info("Purged log space %r (%d job(s) and all associated data)", customer_code, len(job_ids))
    return True
