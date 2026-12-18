"""Reads the handheld telemetry log: one JSON line into one typed record.

A line has an envelope that every event shares and `attrs`, whose keys depend on the event. The
fields worth filtering and counting on are lifted out as typed values; `attrs` is kept whole, so
nothing the handheld sent is lost. A line that cannot be read becomes a `RejectedLine` with its
reason and its text, never an exception: one bad line must not cost the lines around it.
Used by the handheld telemetry ingestor.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from app.services.source_ingestion.handheld_telemetry.event_names import normalise_event_name

#: How much of an unreadable line is kept; enough to see what went wrong, bounded for the row.
MAX_REJECTED_TEXT_BYTES = 8192

#: What an INTEGER column holds; a number outside it is left empty, never stored wrong.
_INT32_MIN, _INT32_MAX = -(2 ** 31), 2 ** 31 - 1
#: What the BIGINT `seq` column holds.
_INT64_MAX = 2 ** 63 - 1
#: Digits a person would call a number. `str.isdigit` also accepts "²" and "٣", which `int`
#: refuses or reads as something the sender did not mean; 18 digits always fit the conversion.
_PLAIN_INTEGER = re.compile(r"^-?[0-9]{1,18}$")

#: The envelope keys this parser understands. Any other top-level key is kept in `attrs`.
_ENVELOPE_KEYS = frozenset({
    "ts", "level", "event", "seq", "session", "device_number", "device_name", "user",
    "warehouse", "transaction", "app_version", "attrs"})


@dataclass(frozen=True, slots=True)
class HandheldEvent:
    """One line of the log, typed. Text fields are None when the handheld sent nothing."""

    line_number: int
    device_at: datetime          # the handheld's own clock, as an aware UTC instant
    server_time: datetime | None  # the WMS server's wall-clock from the reply, no zone yet
    level: str | None
    event: str                   # the `area.action` name it is counted under
    event_raw: str               # the name exactly as sent
    session_id: str
    seq: int
    device_name: str             # the serial: the only stable identity of a handheld
    device_number: int | None    # 0 until the handheld is configured
    user_name: str | None
    warehouse: str | None
    transaction_name: str | None
    app_version: str | None
    req_id: str | None
    http_method: str | None
    path: str | None
    api_method: str | None
    status: int | None
    total_ms: int | None
    ttfb_ms: int | None
    dns_ms: int | None
    connect_ms: int | None
    req_bytes: int | None
    resp_bytes: int | None
    is_conn_reused: bool | None
    failure: str | None
    exception: str | None
    api_error_code: str | None
    attrs: dict[str, Any]


@dataclass(frozen=True, slots=True)
class RejectedLine:
    """A line that could not become an event: where it was, why, and its text (capped)."""

    line_number: int
    reason: str
    raw_text: str


@dataclass(frozen=True, slots=True)
class ParsedRange:
    """What one range of the file held, in file order."""

    events: list[HandheldEvent]
    rejected: list[RejectedLine]


class _Unreadable(ValueError):
    """Raised inside this module only, with the reason a line is rejected."""


def _text(value: Any, max_length: int) -> str | None:
    """A trimmed text of at most `max_length`, or None for nothing; numbers become their digits.

    >>> _text("  JSMITH ", 64), _text("", 64), _text(None, 64), _text(12345, 64), _text("abcdef", 3)
    ('JSMITH', None, None, '12345', 'abc')
    """
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    return str(value).strip()[:max_length] or None


def _any_whole_number(value: Any) -> int | None:
    """An integer sent as a number or as plain digits, of any size; anything else is None.

    >>> _any_whole_number(49), _any_whole_number("127"), _any_whole_number(12.0)
    (49, 127, 12)
    >>> _any_whole_number("-5"), _any_whole_number(True), _any_whole_number("fast")
    (-5, None, None)
    >>> _any_whole_number("²"), _any_whole_number("--5")
    (None, None)
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str) and _PLAIN_INTEGER.match(value.strip()):
        return int(value.strip())
    return None


def _whole_number(value: Any) -> int | None:
    """An integer that fits an INTEGER column; a wrong type or a number too big is None.

    >>> _whole_number(49), _whole_number("127"), _whole_number(2 ** 31), _whole_number("fast")
    (49, 127, None, None)
    """
    number = _any_whole_number(value)
    if number is None or not _INT32_MIN <= number <= _INT32_MAX:
        return None
    return number


def _device_instant(value: Any) -> datetime:
    """The handheld's ISO time as an aware UTC instant; refuses a missing or unreadable one.

    >>> _device_instant("2026-12-16T11:47:59.202Z").isoformat()
    '2026-12-16T11:47:59.202000+00:00'
    >>> _device_instant("2026-12-16T12:47:59+01:00").isoformat()
    '2026-12-16T11:47:59+00:00'
    """
    if not isinstance(value, str) or not value.strip():
        raise _Unreadable("missing ts")
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise _Unreadable("unreadable ts") from None
    if moment.tzinfo is None:
        # the app writes UTC with a Z; a time without a zone is taken as that same convention
        return moment.replace(tzinfo=timezone.utc)
    try:
        return moment.astimezone(timezone.utc)
    except OverflowError:
        # 0001-01-01+05:00 is a valid text whose UTC instant lies before the calendar starts
        raise _Unreadable("unreadable ts") from None


def _server_wall_clock(value: Any) -> datetime | None:
    """The server's "YYYY-MM-DD HH:MM:SS.mmm" as a naive time, or None when absent or unreadable.

    >>> _server_wall_clock("2026-12-16 10:55:08.234")
    datetime.datetime(2026, 12, 16, 10, 55, 8, 234000)
    >>> _server_wall_clock("soon") is None
    True
    """
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.strip()).replace(tzinfo=None)
    except ValueError:
        return None


def _required_text(record: dict, key: str, max_length: int) -> str:
    """A text the line cannot be stored without; refuses a missing or empty one by its key."""
    value = _text(record.get(key), max_length)
    if value is None:
        raise _Unreadable(f"missing {key}")
    return value


def _required_seq(record: dict) -> int:
    """The line's place in its session; without it the line has no identity."""
    seq = _any_whole_number(record.get("seq"))
    if seq is None:
        raise _Unreadable("missing seq")
    if not 0 <= seq <= _INT64_MAX:
        raise _Unreadable("seq out of range")
    return seq


def _attrs_of(record: dict) -> dict[str, Any]:
    """The event's own fields, plus any envelope key this parser does not know yet.

    ({"attrs": {"a": 1}, "battery": 81}) -> {"a": 1, "_envelope": {"battery": 81}}
    ({"attrs": "oops"}) -> {"_unreadable_attrs": "oops"}
    """
    sent = record.get("attrs")
    if sent is None:
        attrs: dict[str, Any] = {}
    elif isinstance(sent, dict):
        attrs = dict(sent)
    else:
        attrs = {"_unreadable_attrs": sent}
    unknown = {key: value for key, value in record.items() if key not in _ENVELOPE_KEYS}
    if unknown:
        attrs["_envelope"] = unknown
    return attrs


def _load_object(line: str) -> dict:
    """The JSON object a line holds; refuses anything else with the reason."""
    try:
        record = json.loads(line)
    except ValueError:
        raise _Unreadable("not valid JSON") from None
    if not isinstance(record, dict):
        raise _Unreadable("not a JSON object")
    return record


def _build_event(record: dict, line_number: int) -> HandheldEvent:
    """A typed event from a decoded line; raises `_Unreadable` when its identity is missing."""
    # Step 1: Read the fields a row cannot exist without first, so that a line with no session,
    # sequence, handheld, event or time is rejected by name before anything else is looked at.
    session_id = _required_text(record, "session", 64)
    seq = _required_seq(record)
    device_name = _required_text(record, "device_name", 64)
    event_raw = _required_text(record, "event", 256)
    device_at = _device_instant(record.get("ts"))

    # Step 2: Lift the countable fields out of attrs leniently, because a wrong type in one of
    # them must leave that one field empty, not cost the whole line; attrs keeps the original.
    attrs = _attrs_of(record)
    is_conn_reused = attrs.get("conn_reused")
    return HandheldEvent(
        line_number=line_number,
        device_at=device_at,
        server_time=_server_wall_clock(attrs.get("server_time")),
        level=_text(record.get("level"), 16),
        event=normalise_event_name(event_raw),
        event_raw=event_raw,
        session_id=session_id,
        seq=seq,
        device_name=device_name,
        device_number=_whole_number(record.get("device_number")),
        user_name=_text(record.get("user"), 64),
        warehouse=_text(record.get("warehouse"), 16),
        transaction_name=_text(record.get("transaction"), 128),
        app_version=_text(record.get("app_version"), 32),
        req_id=_text(attrs.get("req_id"), 128),
        http_method=_text(attrs.get("http"), 8),
        path=_text(attrs.get("path"), 512),
        api_method=_text(attrs.get("method"), 128),
        status=_whole_number(attrs.get("status")),
        total_ms=_whole_number(attrs.get("total_ms")),
        ttfb_ms=_whole_number(attrs.get("ttfb_ms")),
        dns_ms=_whole_number(attrs.get("dns_ms")),
        connect_ms=_whole_number(attrs.get("connect_ms")),
        req_bytes=_whole_number(attrs.get("req_bytes")),
        resp_bytes=_whole_number(attrs.get("resp_bytes")),
        is_conn_reused=is_conn_reused if isinstance(is_conn_reused, bool) else None,
        failure=_text(attrs.get("failure"), 64),
        exception=_text(attrs.get("exception"), 256),
        api_error_code=_text(attrs.get("api_error_code"), 32),
        attrs=attrs,
    )


def _capped(text: str) -> str:
    """The text cut to `MAX_REJECTED_TEXT_BYTES` of UTF-8, never in the middle of a character."""
    return text.encode("utf-8")[:MAX_REJECTED_TEXT_BYTES].decode("utf-8", errors="ignore")


def parse_line(line: str, line_number: int) -> HandheldEvent | RejectedLine:
    """One line as an event, or as a rejected line with the reason; never raises.

    Never, including for a fault nobody foresaw: a line that breaks this code is rejected under
    the name of what it raised, because the lines after it in the range are not at fault.

    >>> parse_line('{"ts":"2026-12-18T10:20:34', 5)
    RejectedLine(line_number=5, reason='not valid JSON', raw_text='{"ts":"2026-12-18T10:20:34')
    """
    try:
        return _build_event(_load_object(line), line_number)
    except _Unreadable as refused:
        return RejectedLine(line_number=line_number, reason=str(refused), raw_text=_capped(line))
    except Exception as fault:  # noqa: BLE001 - one line must never cost the range around it
        return RejectedLine(line_number=line_number, raw_text=_capped(line),
                            reason=f"unreadable line ({type(fault).__name__})")


def parse_range(text: str) -> ParsedRange:
    """Every line of a range, in file order; blank lines are skipped but still counted.

    >>> parse_range("\\n[1]\\n").rejected
    [RejectedLine(line_number=2, reason='not a JSON object', raw_text='[1]')]
    """
    events: list[HandheldEvent] = []
    rejected: list[RejectedLine] = []
    for line_number, raw_line in enumerate(text.lstrip("\ufeff").split("\n"), start=1):
        line = raw_line.strip()
        if not line:
            continue
        outcome = parse_line(line, line_number)
        (events if isinstance(outcome, HandheldEvent) else rejected).append(outcome)
    return ParsedRange(events=events, rejected=rejected)
