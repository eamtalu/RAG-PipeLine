"""Chunk 362: reading one line of the handheld telemetry log (pure code, no database).

The handheld app writes one JSON object per line: an envelope that is the same for every event
(`ts, level, event, seq, session, device_number, device_name, user, warehouse, transaction,
app_version`) and `attrs`, whose keys depend on the event. This chunk turns a line into a typed
record and a range of lines into records plus the lines that could not be read. Nothing is stored
here and no source can have this kind yet.

What the parser must hold to:
- a line is never dropped silently: it becomes an event or a rejected line with its reason;
- the handheld's own time is kept exactly (it is part of the row's identity later);
- an empty text means "not known" (before sign-in there is no user and no warehouse);
- an event name that is not `area.action` is filed under one, and the raw name is kept;
- a field of the wrong type is left empty and the line is still stored, because `attrs` keeps
  the original value.
"""

import json
from datetime import datetime, timezone

from app.services.source_ingestion.handheld_telemetry import parser
from app.services.source_ingestion.handheld_telemetry.event_names import normalise_event_name
from app.services.source_ingestion.handheld_telemetry.parser import HandheldEvent, RejectedLine


def _line(**changes) -> str:
    record = {
        "ts": "2026-12-16T11:47:59.202Z", "level": "INFO", "event": "net.call", "seq": 127,
        "session": "5dc37eca-c03f-4f63-959c-cc5701373133", "device_number": 22,
        "device_name": "DEV0001", "user": "JSMITH", "warehouse": "AAA", "transaction": "Putaway",
        "app_version": "0.1.72",
        "attrs": {"req_id": "22-2026-12-16_11:47:59.120-642", "method": "GetToken", "http": "GET",
                  "path": "/api/server/GetToken", "status": 200, "ttfb_ms": 48, "total_ms": 49,
                  "resp_bytes": 129, "conn_reused": True,
                  "server_time": "2026-12-16 10:55:08.234"},
    }
    for key, value in changes.items():
        if value is _ABSENT:
            record.pop(key, None)
        else:
            record[key] = value
    return json.dumps(record)


_ABSENT = object()


# =============================================================== one good line
def test_a_call_line_becomes_a_typed_event():
    event = parser.parse_line(_line(), line_number=7)

    assert isinstance(event, HandheldEvent)
    assert event.line_number == 7
    assert event.device_at == datetime(2026, 12, 16, 11, 47, 59, 202000, tzinfo=timezone.utc)
    assert event.server_time == datetime(2026, 12, 16, 10, 55, 8, 234000)
    assert event.server_time.tzinfo is None, "server wall-clock; the zone is the customer's"
    assert (event.level, event.event, event.event_raw) == ("INFO", "net.call", "net.call")
    assert (event.session_id, event.seq) == ("5dc37eca-c03f-4f63-959c-cc5701373133", 127)
    assert (event.device_name, event.device_number) == ("DEV0001", 22)
    assert (event.user_name, event.warehouse) == ("JSMITH", "AAA")
    assert event.transaction_name == "Putaway"
    assert event.app_version == "0.1.72"
    assert event.req_id == "22-2026-12-16_11:47:59.120-642"
    assert (event.http_method, event.api_method) == ("GET", "GetToken")
    assert event.path == "/api/server/GetToken"
    assert (event.status, event.total_ms, event.ttfb_ms, event.resp_bytes) == (200, 49, 48, 129)
    assert event.is_conn_reused is True
    assert (event.dns_ms, event.connect_ms, event.req_bytes) == (None, None, None)
    assert event.attrs["server_time"] == "2026-12-16 10:55:08.234"


def test_a_call_that_never_reached_the_server_keeps_its_failure():
    event = parser.parse_line(_line(level="ERROR", attrs={
        "req_id": "90-x", "http": "POST", "status": 0, "total_ms": 5, "conn_reused": False,
        "failure": "unknown_host", "exception": "UnknownHostException"}), 1)

    assert (event.status, event.failure) == (0, "unknown_host")
    assert event.exception == "UnknownHostException"
    assert event.server_time is None
    assert event.is_conn_reused is False


def test_an_api_refusal_keeps_its_error_code():
    event = parser.parse_line(_line(level="WARN", attrs={
        "req_id": "22-y", "status": 400, "api_error_code": "3090",
        "api_error_msg": "Receiving number is invalid"}), 1)

    assert (event.status, event.api_error_code) == (400, "3090")
    assert event.attrs["api_error_msg"] == "Receiving number is invalid"


def test_before_sign_in_there_is_no_person_and_no_warehouse():
    event = parser.parse_line(_line(user="", warehouse="", transaction="  ", device_number=0), 1)

    assert (event.user_name, event.warehouse, event.transaction_name) == (None, None, None)
    assert event.device_number == 0, "0 is what an unconfigured handheld sends; it is kept as sent"


def test_an_event_without_call_fields_leaves_them_empty():
    event = parser.parse_line(_line(event="session.app_start", attrs={
        "sdk": 34, "model": "CK67", "manufacturer": "Honeywell", "server": "http://wms:80",
        "build": "release"}), 1)

    assert event.event == "session.app_start"
    assert (event.req_id, event.status, event.total_ms) == (None, None, None)
    assert event.is_conn_reused is None
    assert event.attrs["server"] == "http://wms:80"


# =============================================================== event names
def test_names_that_are_already_area_action_are_kept():
    for name in ("net.call", "session.app_start", "telemetry.upload", "app.crash"):
        assert normalise_event_name(name) == name


def test_a_picking_configuration_sentence_is_filed_under_one_name():
    event = parser.parse_line(_line(event="Picking Configuration for Split Pick",
                                    transaction="Split Pick", attrs={"route_enabled": True}), 1)

    assert event.event == "picking.configuration"
    assert event.event_raw == "Picking Configuration for Split Pick"
    assert event.transaction_name == "Split Pick"


def test_a_name_nobody_has_seen_is_stored_under_other_and_never_dropped():
    assert normalise_event_name("Battery Low Warning!") == "other.battery_low_warning"
    assert normalise_event_name("  ") == "other.unnamed"
    assert len(normalise_event_name("x" * 300)) <= 64


# =============================================================== lines that cannot be read
def _reason(line: str) -> str:
    rejected = parser.parse_line(line, 3)
    assert isinstance(rejected, RejectedLine), rejected
    assert rejected.line_number == 3
    return rejected.reason


def test_half_a_json_object_is_rejected_with_its_text_kept():
    half = '{"ts":"2026-12-18T10:20:34'
    rejected = parser.parse_line(half, 3)

    assert isinstance(rejected, RejectedLine)
    assert rejected.reason == "not valid JSON"
    assert rejected.raw_text == half


def test_json_that_is_not_an_object_is_rejected():
    assert _reason("[1, 2, 3]") == "not a JSON object"
    assert _reason('"just text"') == "not a JSON object"


def test_a_line_without_its_identity_is_rejected_by_name():
    assert _reason(_line(session=_ABSENT)) == "missing session"
    assert _reason(_line(session="")) == "missing session"
    assert _reason(_line(seq=_ABSENT)) == "missing seq"
    assert _reason(_line(seq="twelve")) == "malformed seq"
    assert _reason(_line(seq=True)) == "malformed seq"
    assert _reason(_line(device_name=_ABSENT)) == "missing device_name"
    assert _reason(_line(device_name=None)) == "missing device_name"
    assert _reason(_line(event=_ABSENT)) == "missing event"
    assert _reason(_line(ts=_ABSENT)) == "missing ts"
    assert _reason(_line(ts="yesterday")) == "unreadable ts"


def test_a_very_long_broken_line_is_kept_only_up_to_the_cap():
    rejected = parser.parse_line("{" + "x" * 50_000, 1)

    assert len(rejected.raw_text.encode()) <= parser.MAX_REJECTED_TEXT_BYTES


def test_a_seq_that_is_not_a_json_integer_is_malformed_not_guessed():
    """`"127"` and `127.0` could be read as 127, but then two spellings would be one event."""
    for odd in ("127", 127.0, 12.5, [127], {"n": 127}):
        assert _reason(_line(seq=odd)) == "malformed seq", odd


# =============================================================== tolerant fields
def test_a_field_of_the_wrong_type_is_left_empty_and_the_line_is_still_stored():
    event = parser.parse_line(_line(attrs={
        "status": "OK", "total_ms": "fast", "conn_reused": "yes", "req_id": 12345,
        "server_time": "soon"}), 1)

    assert isinstance(event, HandheldEvent)
    assert (event.status, event.total_ms) == (None, None)
    assert (event.is_conn_reused, event.server_time) == (None, None)
    assert event.req_id == "12345"
    assert event.attrs["status"] == "OK", "the original value stays in attrs"


def test_attrs_that_are_not_an_object_do_not_lose_the_line():
    event = parser.parse_line(_line(attrs="oops"), 1)

    assert isinstance(event, HandheldEvent)
    assert event.attrs == {"_unreadable_attrs": "oops"}


def test_envelope_keys_a_newer_app_adds_are_kept_in_attrs():
    event = parser.parse_line(_line(server="http://wms:80", battery=81), 1)

    assert event.attrs["_envelope"] == {"server": "http://wms:80", "battery": 81}


def test_text_longer_than_its_column_is_cut_not_refused():
    event = parser.parse_line(_line(user="U" * 500, transaction="T" * 500), 1)

    assert len(event.user_name) == 64 and len(event.transaction_name) == 128


def test_a_time_with_an_offset_is_stored_as_the_same_instant_in_utc():
    event = parser.parse_line(_line(ts="2026-12-16T12:47:59.202+01:00"), 1)

    assert event.device_at == datetime(2026, 12, 16, 11, 47, 59, 202000, tzinfo=timezone.utc)


# =============================================================== a range of lines
def test_a_range_gives_events_and_rejects_and_counts_physical_lines():
    text = "\n".join([_line(seq=1), "", '{"ts":"2026-12-18T10:20:34', _line(seq=2), "   "]) + "\n"

    parsed = parser.parse_range(text)

    assert [e.seq for e in parsed.events] == [1, 2]
    assert [e.line_number for e in parsed.events] == [1, 4]
    assert [(r.line_number, r.reason) for r in parsed.rejected] == [(3, "not valid JSON")]


def test_windows_line_ends_and_a_byte_order_mark_do_not_break_a_range():
    text = "\ufeff" + _line(seq=1) + "\r\n" + _line(seq=2) + "\r\n"

    parsed = parser.parse_range(text)

    assert [e.seq for e in parsed.events] == [1, 2] and parsed.rejected == []


def test_an_empty_range_is_empty():
    parsed = parser.parse_range("")

    assert parsed.events == [] and parsed.rejected == []


# =============================================================== one bad line never costs another
def _good_after(bad_line: str):
    """Parse a range of [bad line, good line]; the good one must come back whatever the bad did."""
    parsed = parser.parse_range(bad_line + "\n" + _line(seq=2) + "\n")
    assert [e.seq for e in parsed.events if e.line_number == 2] == [2], "the line after was lost"
    return parsed


def test_digits_that_are_not_plain_numbers_leave_the_field_empty():
    """`"²".isdigit()` is true and `int("²")` raises: the check and the conversion must agree."""
    for odd in ("²", "--5", "٣", "1e3", "0x10", " "):
        parsed = _good_after(_line(seq=1, attrs={"status": odd, "total_ms": odd}))
        first = parsed.events[0]
        assert (first.seq, first.status, first.total_ms) == (1, None, None), odd
        assert first.attrs["status"] == odd


def test_a_plain_negative_number_in_text_is_read():
    assert parser.parse_line(_line(attrs={"total_ms": "-5"}), 1).total_ms == -5


def test_a_number_too_big_for_its_column_is_left_empty_not_stored_wrong():
    event = parser.parse_line(_line(device_number=10 ** 12, attrs={
        "status": 2 ** 31, "resp_bytes": 10 ** 30, "total_ms": 2 ** 31 - 1}), 1)

    assert (event.device_number, event.status, event.resp_bytes) == (None, None, None)
    assert event.total_ms == 2 ** 31 - 1


def test_a_seq_that_is_not_a_usable_number_rejects_only_its_own_line():
    for odd, reason in (("²", "malformed seq"), (10 ** 30, "seq out of range"),
                        (-1, "seq out of range")):
        parsed = _good_after(_line(seq=odd))
        assert [(r.line_number, r.reason) for r in parsed.rejected] == [(1, reason)], odd


def test_a_time_at_the_edge_of_the_calendar_rejects_only_its_own_line():
    """Moving 0001-01-01+05:00 or 9999-12-31-05:00 to UTC leaves the calendar: OverflowError."""
    for edge in ("0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"):
        parsed = _good_after(_line(seq=1, ts=edge))
        assert [(r.line_number, r.reason) for r in parsed.rejected] == [(1, "unreadable ts")], edge


def test_json_nested_too_deep_to_decode_rejects_only_its_own_line():
    parsed = _good_after("[" * 100_000)
    assert [r.line_number for r in parsed.rejected] == [1]


def test_a_fault_nobody_foresaw_still_rejects_only_its_own_line(monkeypatch):
    """The last line of defence: whatever a line does to the code, the range goes on."""
    real = parser._build_event

    def _explode_on_seq_1(record, line_number, **options):
        if record.get("seq") == 1:
            raise ZeroDivisionError("something nobody foresaw")
        return real(record, line_number, **options)
    monkeypatch.setattr(parser, "_build_event", _explode_on_seq_1)

    parsed = _good_after(_line(seq=1))

    assert [(r.line_number, r.reason) for r in parsed.rejected] == [
        (1, "unreadable line (ZeroDivisionError)")]


# =============================================================== values the database refuses
# PostgreSQL refuses NaN and Infinity in JSONB, a NUL in JSONB and in text, and text that is not
# valid UTF-8 (an unpaired surrogate). Python's JSON decoder accepts all of them, so the parser is
# where they stop: per line, before anything is batched for an insert.
def _storable_in_postgres(event: HandheldEvent) -> None:
    as_json = json.dumps(event.attrs, allow_nan=False)        # raises on NaN / Infinity
    as_json.encode("utf-8")                                    # raises on an unpaired surrogate
    assert "\\u0000" not in as_json and "\x00" not in as_json
    for value in (event.user_name, event.warehouse, event.transaction_name, event.event_raw,
                  event.session_id, event.device_name, event.req_id, event.path, event.exception):
        if value is not None:
            assert "\x00" not in value
            value.encode("utf-8")


def _raw(attrs_json: str, user_json: str = '"JSMITH"', seq: int = 1) -> str:
    """A line written by hand, for values `json.dumps` would refuse to write itself."""
    return ('{"ts":"2026-12-16T11:47:59.202Z","level":"INFO","event":"net.call","seq":%d,'
            '"session":"s-1","device_number":1,"device_name":"DEV0001","user":%s,"attrs":%s}'
            % (seq, user_json, attrs_json))


def test_numbers_that_are_not_finite_reject_only_their_own_line():
    """1e309 matters most: it is valid JSON text, and Python reads it as infinity."""
    for odd, reason in (("NaN", "not valid JSON"), ("Infinity", "not valid JSON"),
                        ("-Infinity", "not valid JSON"),
                        ("1e309", "number outside what can be stored"),
                        ("-1e309", "number outside what can be stored")):
        parsed = _good_after(_raw('{"x":%s}' % odd))
        assert [(r.line_number, r.reason) for r in parsed.rejected] == [(1, reason)], odd
    nested = _good_after(_raw('{"deep":{"list":[1,{"x":1e309}]}}'))
    assert [r.reason for r in nested.rejected] == ["number outside what can be stored"]


def test_an_ordinary_large_or_small_number_is_still_read():
    event = parser.parse_line(_raw('{"big":1e308,"small":1e-320,"n":-0.0}'), 1)

    assert isinstance(event, HandheldEvent)
    assert event.attrs["big"] == 1e308
    _storable_in_postgres(event)


def test_a_nul_inside_text_is_replaced_and_the_event_is_kept_and_marked():
    event = parser.parse_line(_raw('{"message":"a\\u0000b","stack":["x\\u0000"]}',
                                   user_json='"JS\\u0000MITH"'), 1)

    assert isinstance(event, HandheldEvent)
    assert event.attrs["message"] == "a\ufffdb" and event.attrs["stack"] == ["x\ufffd"]
    assert event.user_name == "JS\ufffdMITH"
    assert event.attrs["_replaced_characters"] is True
    _storable_in_postgres(event)


def test_an_unpaired_surrogate_is_replaced_and_a_real_pair_is_left_alone():
    broken = parser.parse_line(_raw('{"message":"half \\ud83d pair"}'), 1)
    whole = parser.parse_line(_raw('{"message":"smile \\ud83d\\ude00"}'), 1)

    assert broken.attrs["message"] == "half \ufffd pair"
    assert broken.attrs["_replaced_characters"] is True
    assert whole.attrs["message"] == "smile \U0001F600"
    assert "_replaced_characters" not in whole.attrs
    _storable_in_postgres(broken)
    _storable_in_postgres(whole)


def test_a_key_the_database_would_refuse_is_cleaned_too():
    event = parser.parse_line(_raw('{"bad\\u0000key":1}'), 1)

    assert event.attrs["bad\ufffdkey"] == 1
    _storable_in_postgres(event)


def test_an_ordinary_line_is_not_marked():
    assert "_replaced_characters" not in parser.parse_line(_line(), 1).attrs


def test_the_kept_text_of_a_rejected_line_is_storable_too():
    rejected = parser.parse_line('{"half\x00 line \udcff', 1)

    assert isinstance(rejected, RejectedLine)
    assert "\x00" not in rejected.raw_text
    rejected.raw_text.encode("utf-8")
    assert rejected.raw_text.startswith('{"half\ufffd line')


def test_whatever_a_line_holds_what_comes_out_is_storable():
    nasty = [_raw('{"x":"\\u0000"}'), _raw('{"x":"\\udfff\\ud800"}'), _raw('{"x":NaN}'),
             _raw('{"x":1e309}'), _raw('{"x":"ok"}', user_json='"\\ud800"'),
             _raw('{"\\u0000":{"\\ud800":["\\u0000",null,true,1.5]}}')]

    parsed = parser.parse_range("\n".join(nasty) + "\n" + _line(seq=99) + "\n")

    assert len(parsed.events) + len(parsed.rejected) == len(nasty) + 1, "no line may vanish"
    assert parsed.events[-1].seq == 99
    for event in parsed.events:
        _storable_in_postgres(event)
    for rejected in parsed.rejected:
        rejected.raw_text.encode("utf-8")


# =============================================================== identity is never rewritten
# session, device_name and seq ARE the event: two lines with the same three are one event. So
# these are taken exactly as sent or the line is rejected. Trimming, cutting or cleaning one of
# them would let two different events become the same row.
def test_a_session_with_a_nul_and_one_with_the_replacement_character_stay_apart():
    """Cleaned, both would read "s\ufffd1" and the second would be dropped as a duplicate."""
    with_nul = parser.parse_line(_raw('{}').replace('"s-1"', '"s\\u00001"'), 1)
    with_mark = parser.parse_line(_raw('{}').replace('"s-1"', '"s\ufffd1"'), 1)

    assert isinstance(with_nul, RejectedLine) and with_nul.reason == "malformed session"
    assert isinstance(with_mark, HandheldEvent) and with_mark.session_id == "s\ufffd1"


def test_an_identity_text_the_database_would_refuse_rejects_the_line():
    for field in ("session", "device_name"):
        for odd in (r"a\u0000b", r"a\ud800b", r"a\u0007b", r"line\nbreak"):
            line = _line().replace('"%s": "' % field, '"%s": "%s' % (field, odd), 1)
            assert _reason(line) == "malformed %s" % field, (field, odd)


def test_an_identity_text_with_space_around_it_is_malformed_not_trimmed():
    assert _reason(_line(session=" abc ")) == "malformed session"
    assert _reason(_line(device_name="DEV0001 ")) == "malformed device_name"
    assert _reason(_line(session="   ")) == "malformed session"


def test_an_identity_text_too_long_for_its_column_is_rejected_not_cut():
    """Cut to 64, two sessions that differ only after character 64 would be one session."""
    assert _reason(_line(session="s" * 65)) == "session too long"
    assert _reason(_line(device_name="d" * 65)) == "device_name too long"
    assert parser.parse_line(_line(session="s" * 64), 1).session_id == "s" * 64


def test_an_identity_that_is_not_text_is_malformed_not_converted():
    """A number 12 and the text "12" must not become the same session."""
    for odd in (12, 12.5, True, ["s"], {"id": "s"}):
        assert _reason(_line(session=odd)) == "malformed session", odd
        assert _reason(_line(device_name=odd)) == "malformed device_name", odd


def test_text_that_only_describes_is_still_cleaned_and_cut():
    event = parser.parse_line(_raw('{"message":"a\\u0000b"}', user_json='"U\\u0000"'), 1)

    assert event.user_name == "U\ufffd" and event.attrs["message"] == "a\ufffdb"
    assert len(parser.parse_line(_line(user="U" * 500), 1).user_name) == 64
