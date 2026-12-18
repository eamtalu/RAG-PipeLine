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

#: The kind every source had before kinds existed, and the database default of both columns.
WMS_SERVER_LOG = WMS_SERVER_LOG_FORMAT

_INGESTORS: dict[str, type[SourceObjectIngestor]] = {
    WMS_SERVER_LOG: WmsServerLogIngestor,
    HANDHELD_TELEMETRY: HandheldTelemetryIngestor,
}

#: The kinds a source may be CREATED with. Narrower than the kinds that can be read: the
#: handheld telemetry ingestor exists and is tested, but no source may have that kind until it
#: is switched on here, so nothing of it can be fetched or stored on a server yet.
_CREATABLE: tuple[str, ...] = (WMS_SERVER_LOG,)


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
    """The kinds a source may be created with today.

    >>> creatable_log_formats()
    ('m3_dotnet',)
    """
    return _CREATABLE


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
