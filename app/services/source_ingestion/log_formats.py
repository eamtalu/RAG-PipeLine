"""What the fetcher must know about each kind of log, before any of it is parsed.

The SSH fetcher moves bytes and does not read them, but three things about a kind change HOW it
may move them: whether a range may end inside a line, whether the kind may take the old
inline path that parses inside the fetcher, and whether a folder with nothing in it yet is a
fault or a wait. Those facts live here, apart from the ingestors
(`ingestors.py`), so the fetcher can ask without importing any parser.
Used by `mnp_log_ingestion/remote/remote_fetcher.py`.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.persistence.models.log_ssh_source import WMS_SERVER_LOG_FORMAT
from app.settings import settings

#: The WMS server log: the kind of every source that existed before kinds did.
WMS_SERVER_LOG = WMS_SERVER_LOG_FORMAT
#: The handheld app's telemetry log: one JSON object per line.
HANDHELD_TELEMETRY = "handheld_telemetry"


@dataclass(frozen=True, slots=True)
class LogFormatTraits:
    """How the fetcher treats one kind of log."""

    #: The checkpoint of the active file stops at the last newline, because a record cut in two
    #: cannot be read by this kind's parser, and its second half would arrive alone.
    checkpoints_complete_lines: bool = False
    #: The kind exists only behind the parse queue. The inline path parses with the WMS parser,
    #: so a source of this kind is not fetched at all while the queue is switched off.
    is_queue_only: bool = False
    #: A folder that is missing, or holds no matching file yet, is not a failing server: the
    #: source waits and is polled again, because not every machine writes this kind of log yet.
    waits_for_its_files: bool = False
    #: A listed file that cannot be read (permission, a broken path) fails the poll. Without
    #: this the file is passed over as if it had vanished, and a source that reads nothing
    #: reports a healthy poll.
    fails_on_unreadable_file: bool = False


_AS_BEFORE_KINDS_EXISTED = LogFormatTraits()

_TRAITS: dict[str, LogFormatTraits] = {
    WMS_SERVER_LOG: _AS_BEFORE_KINDS_EXISTED,
    HANDHELD_TELEMETRY: LogFormatTraits(checkpoints_complete_lines=True, is_queue_only=True,
                                        waits_for_its_files=True,
                                        fails_on_unreadable_file=True),
}


def is_switched_on(log_format: str) -> bool:
    """Whether sources of this kind are fetched on this server at all.

    (WMS server log) -> True, always ; (handheld telemetry) -> the setting
    `handheld_telemetry_sources_enabled` is one switch for the kind: off, no source can be
    created with it AND the ones that exist are not fetched. Ranges already queued are still
    parsed, because their checkpoints have moved past those bytes.
    """
    if log_format == HANDHELD_TELEMETRY:
        return bool(settings.handheld_telemetry_sources_enabled)
    return True


def traits_of(log_format: str) -> LogFormatTraits:
    """The fetch rules of a kind; a kind nobody described is fetched as the WMS log always was.

    >>> traits_of("handheld_telemetry").checkpoints_complete_lines
    True
    >>> traits_of("m3_dotnet") == traits_of("a_kind_nobody_described")
    True
    """
    return _TRAITS.get(log_format, _AS_BEFORE_KINDS_EXISTED)
