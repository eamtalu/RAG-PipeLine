"""Which ingestor reads which kind of log.

The one place a log kind (`log_ssh_sources.log_format`, copied onto each `log_source_objects`
row) is turned into code. Used by `workers/log_parse_worker.py` to pick the ingestor of a claimed
range, and by `api/v1/log_sources.py` to refuse a kind nobody can read.
"""

from __future__ import annotations

from app.persistence.models.log_ssh_source import WMS_SERVER_LOG_FORMAT
from app.services.source_ingestion.contract import SourceObjectIngestor
from app.services.source_ingestion.handheld_telemetry.ingestor import HandheldTelemetryIngestor
from app.services.source_ingestion.log_formats import HANDHELD_TELEMETRY
from app.services.source_ingestion.wms_server_log import WmsServerLogIngestor
from app.settings import settings

#: The kind every source had before kinds existed, and the database default of both columns.
WMS_SERVER_LOG = WMS_SERVER_LOG_FORMAT

_INGESTORS: dict[str, type[SourceObjectIngestor]] = {
    WMS_SERVER_LOG: WmsServerLogIngestor,
    HANDHELD_TELEMETRY: HandheldTelemetryIngestor,
}

#: What a person sees for each kind, in the order they are offered.
_LABELS: dict[str, str] = {
    WMS_SERVER_LOG: "WMS server log",
    HANDHELD_TELEMETRY: "Handheld telemetry",
}


class UnknownLogFormat(ValueError):
    """A source or a queued range names a kind with no ingestor.

    A ValueError on purpose: the shared retry policy treats it as permanent, so the range is
    abandoned at the first attempt and its bytes stay on disk for a re-arm.
    """


def known_log_formats() -> tuple[str, ...]:
    """The kinds a queued range can be read as, in a stable order.

    >>> known_log_formats()
    ('handheld_telemetry', 'm3_dotnet')
    """
    return tuple(sorted(_INGESTORS))


def creatable_log_formats() -> tuple[str, ...]:
    """The kinds a source may be created with on this server, the WMS server log first.

    (switch off) -> ("m3_dotnet",) ; (switch on) -> ("m3_dotnet", "handheld_telemetry")
    Narrower than the kinds that can be read: the handheld telemetry ingestor always exists, so
    it is tested and a queued range of it is never stranded, but a source may have that kind
    only where `handheld_telemetry_sources_enabled` is on.
    """
    if settings.handheld_telemetry_sources_enabled:
        return (WMS_SERVER_LOG, HANDHELD_TELEMETRY)
    return (WMS_SERVER_LOG,)


def label_of(log_format: str) -> str:
    """The name a person sees for a kind; the key itself for one nobody named.

    >>> label_of("handheld_telemetry"), label_of("printer_log")
    ('Handheld telemetry', 'printer_log')
    """
    return _LABELS.get(log_format, log_format)


def ingestor_for(log_format: str) -> SourceObjectIngestor:
    """The ingestor that reads this kind of log.

    >>> type(ingestor_for("m3_dotnet")).__name__
    'WmsServerLogIngestor'
    >>> try:
    ...     ingestor_for("printer_log")
    ... except UnknownLogFormat as refused:
    ...     print(refused)
    no ingestor for log format 'printer_log' (known: handheld_telemetry, m3_dotnet)
    """
    ingestor_class = _INGESTORS.get(log_format)
    if ingestor_class is None:
        raise UnknownLogFormat(
            f"no ingestor for log format {log_format!r} (known: {', '.join(known_log_formats())})")
    return ingestor_class()
