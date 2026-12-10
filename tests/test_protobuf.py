"""Tests for the schema-independent Nuve protobuf decoder."""

from __future__ import annotations

import struct
from datetime import UTC, datetime
from typing import Any

import pytest

from custom_components.nuve_local.protobuf import (
    ProtobufDecodeError,
    _decode_int64,
    decode_event_payload,
    decode_monitor_payload,
    decode_monitor_records,
)


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while value >= 0x80:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _field_varint(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _field_bytes(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _field_float(number: int, value: float) -> bytes:
    return _varint((number << 3) | 5) + struct.pack("<f", value)


def _field_fixed32(number: int, value: int) -> bytes:
    return _varint((number << 3) | 5) + value.to_bytes(4, "little")


def _field_fixed64(number: int, value: int) -> bytes:
    return _varint((number << 3) | 1) + value.to_bytes(8, "little")


def _record(timestamp: int, *fields: bytes) -> bytes:
    timestamp_message = _field_varint(1, timestamp)
    return _field_bytes(1, timestamp_message) + b"".join(fields)


def _event(*, timestamp: int = 1_786_237_105, name: int = 1, target: bytes = b"home") -> bytes:
    return b"".join(
        (
            _field_bytes(1, _field_varint(1, timestamp)),
            _field_varint(2, name),
            _field_bytes(3, target),
        )
    )


def test_decode_event_payload_validates_records_and_returns_only_count() -> None:
    payload = _field_bytes(1, _event()) + _field_bytes(
        1, _event(timestamp=1_786_237_106, name=3, target=b"")
    )

    assert decode_event_payload(payload) == 2


def test_decode_event_payload_accepts_proto3_omitted_default_event_name() -> None:
    # proto3 omits EventNameType 0 (NONE); only the Timestamp is required.
    assert decode_event_payload(_field_bytes(1, _field_bytes(1, _field_varint(1, 1)))) == 1


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        _field_bytes(1, _field_varint(2, 1)),
        _field_bytes(1, _event(name=4)),
        _field_bytes(1, _event(target=b"\xff")),
        _field_bytes(1, _event() + _field_varint(4, 1)),
        _field_bytes(1, _event() + _field_varint(2, 1)),
        _field_varint(1, 1),
    ],
)
def test_decode_event_payload_rejects_malformed_or_unknown_fields(payload: bytes) -> None:
    with pytest.raises(ProtobufDecodeError):
        decode_event_payload(payload)


def test_decode_monitor_payload_folds_incremental_records() -> None:
    first = _record(
        1_786_237_105,
        _field_float(2, 21.0),
        _field_float(3, 45.0),
        _field_float(4, 21.5),
        _field_float(5, 53.0),
        _field_float(6, 32.0),
        _field_float(7, 1010.0),
        _field_float(17, 20.0),
        _field_float(18, 23.0),
        _field_varint(9, 0),
        _field_varint(10, 1),
        _field_varint(11, 1),
        _field_varint(13, 1),
        _field_varint(14, 2),
        _field_varint(15, 2),
    )
    second = _record(1_786_237_106, _field_float(5, 54.0), _field_varint(16, 1))
    payload = _field_bytes(1, first) + _field_bytes(1, second)
    received_at = datetime(2026, 8, 9, 1, 0, tzinfo=UTC)

    state = decode_monitor_payload(payload, received_at=received_at)

    assert state.target_temperature == 21.0
    assert state.target_humidity == 45.0
    assert state.current_temperature == 21.5
    assert state.current_humidity == 54.0
    assert state.mcu_temperature == 32.0
    assert state.air_pressure == 1010.0
    assert state.auto_temperature_low == 20.0
    assert state.auto_temperature_high == 23.0
    assert state.heating_stage == 1
    assert state.fan_active is True
    assert state.monitor_is_sync is True
    assert state.sample_time == datetime.fromtimestamp(1_786_237_106, tz=UTC)
    assert state.last_seen == received_at
    assert state.records_received == 2

    # The runtime path: the same envelope stays two causally separate records.
    full, sparse = decode_monitor_records(payload, received_at=received_at)
    assert full.monitor_is_sync is True
    assert full.sample_time == datetime.fromtimestamp(1_786_237_105, tz=UTC)
    assert full.target_temperature == 21.0
    assert full.current_humidity == 53.0
    assert full.fan_active is True
    assert full.online is None
    assert full.records_received == 1
    assert full.last_seen == received_at
    assert sparse.monitor_is_sync is False
    assert sparse.sample_time == datetime.fromtimestamp(1_786_237_106, tz=UTC)
    assert sparse.current_humidity == 54.0
    assert sparse.online is True
    # A sparse record carries only its own fields, never the full record's.
    assert sparse.target_temperature is None
    assert sparse.auto_temperature_low is None
    assert sparse.fan_active is None
    assert sparse.records_received == 1
    assert sparse.last_seen == received_at


@pytest.mark.parametrize("payload", [b"", b"\x0a\x05\x08", b"\x0b"])
@pytest.mark.parametrize("decode", [decode_monitor_records, decode_monitor_payload])
def test_decode_monitor_rejects_malformed_payload(payload: bytes, decode: Any) -> None:
    with pytest.raises(ProtobufDecodeError):
        decode(payload, received_at=datetime.now(UTC))


def test_out_of_range_promoted_value_is_dropped() -> None:
    record = _record(1_786_237_105, _field_float(5, 150.0))
    state = decode_monitor_payload(
        _field_bytes(1, record), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )

    assert state.current_humidity is None


def test_schedule_type_promotes_only_descriptor_enum_values() -> None:
    valid = _record(1_786_237_105, _field_varint(19, 8))
    undefined = _record(1_786_237_106, _field_varint(19, 4))

    valid_state = decode_monitor_payload(
        _field_bytes(1, valid), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    undefined_state = decode_monitor_payload(
        _field_bytes(1, undefined), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )

    assert valid_state.schedule_type == 8
    assert undefined_state.schedule_type is None


def _timestamp_message(*fields: bytes) -> bytes:
    return _field_bytes(1, b"".join(fields))


def test_monitor_records_keep_per_record_time_and_sync_scope() -> None:
    full = _record(
        1_786_237_100,
        _field_float(2, 21.0),
        _field_varint(13, 1),
        _field_varint(15, 2),
    )
    sparse = _record(1_786_237_160, _field_float(2, 22.0))
    received_at = datetime(2026, 8, 9, 1, 0, tzinfo=UTC)

    states = decode_monitor_records(
        _field_bytes(1, full) + _field_bytes(1, sparse), received_at=received_at
    )

    # The pre-delivery full snapshot keeps its own (earlier) timestamp; it does
    # not inherit the later sparse record's post-delivery time.
    assert [state.sample_time for state in states] == [
        datetime.fromtimestamp(1_786_237_100, tz=UTC),
        datetime.fromtimestamp(1_786_237_160, tz=UTC),
    ]
    assert [state.monitor_is_sync for state in states] == [True, False]
    assert states[0].target_temperature == 21.0
    assert states[1].target_temperature == 22.0
    assert all(state.records_received == 1 for state in states)


def test_sync_record_without_timestamp_does_not_inherit_earlier_time() -> None:
    sparse = _record(1_786_237_100, _field_float(5, 50.0))
    untimed_sync = _field_float(2, 21.0) + _field_varint(13, 1)
    untimed_sparse = _field_float(5, 51.0)
    states = decode_monitor_records(
        _field_bytes(1, sparse) + _field_bytes(1, untimed_sync) + _field_bytes(1, untimed_sparse),
        received_at=datetime(2026, 8, 9, tzinfo=UTC),
    )

    assert states[1].sample_time is None
    # A later untimed sparse record inherits only the earlier (reset) time.
    assert states[2].sample_time is None

    folded = decode_monitor_payload(
        _field_bytes(1, sparse) + _field_bytes(1, untimed_sync),
        received_at=datetime(2026, 8, 9, tzinfo=UTC),
    )
    assert folded.sample_time is None
    assert folded.current_humidity is None


def test_untimed_sparse_record_inherits_only_an_earlier_time() -> None:
    first = _record(1_786_237_100, _field_float(5, 50.0))
    untimed = _field_float(5, 51.0)
    states = decode_monitor_records(
        _field_bytes(1, first) + _field_bytes(1, untimed),
        received_at=datetime(2026, 8, 9, tzinfo=UTC),
    )
    assert states[1].sample_time == datetime.fromtimestamp(1_786_237_100, tz=UTC)


def test_out_of_range_float_does_not_replace_earlier_valid_value_in_batch() -> None:
    valid = _record(1_786_237_100, _field_float(7, 1010.0))
    implausible = _record(1_786_237_101, _field_float(7, 5000.0))
    folded = decode_monitor_payload(
        _field_bytes(1, valid) + _field_bytes(1, implausible),
        received_at=datetime(2026, 8, 9, tzinfo=UTC),
    )
    assert folded.air_pressure == 1010.0


def test_explicit_zero_pressure_is_a_clearing_sentinel() -> None:
    zero = _record(1_786_237_100, _field_float(7, 0.0))
    omitted = _record(1_786_237_100, _field_float(5, 40.0))
    received_at = datetime(2026, 8, 9, tzinfo=UTC)

    (cleared,) = decode_monitor_records(_field_bytes(1, zero), received_at=received_at)
    (untouched,) = decode_monitor_records(_field_bytes(1, omitted), received_at=received_at)

    assert cleared.air_pressure is None
    assert cleared.cleared_fields == frozenset({"air_pressure"})
    assert untouched.cleared_fields == frozenset()

    valid = _record(1_786_237_099, _field_float(7, 1010.0))
    folded = decode_monitor_payload(
        _field_bytes(1, valid) + _field_bytes(1, zero), received_at=received_at
    )
    assert folded.air_pressure is None


def test_timestamp_scans_whole_submessage_as_int64() -> None:
    seconds = 1_786_237_105
    # Duplicate seconds: protobuf scalars are last-one-wins; nanos are ignored.
    record = _timestamp_message(
        _field_varint(1, 1), _field_varint(2, 500), _field_varint(1, seconds)
    )
    (state,) = decode_monitor_records(
        _field_bytes(1, record), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    assert state.sample_time == datetime.fromtimestamp(seconds, tz=UTC)

    negative = _timestamp_message(_field_varint(1, (1 << 64) - 1))
    (before_epoch,) = decode_monitor_records(
        _field_bytes(1, negative), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    assert before_epoch.sample_time == datetime.fromtimestamp(-1, tz=UTC)

    overflow = _timestamp_message(_field_varint(1, (1 << 63) - 1))
    (unrepresentable,) = decode_monitor_records(
        _field_bytes(1, overflow), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    assert unrepresentable.sample_time is None

    empty = _timestamp_message()
    (missing,) = decode_monitor_records(
        _field_bytes(1, empty), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    assert missing.sample_time is None


@pytest.mark.parametrize("payload", [b"\x80", _varint(1 << 3) + b"\x80"])
def test_varint_continuing_past_the_end_of_the_buffer_is_truncated(payload: bytes) -> None:
    # The last byte sets the continuation bit, so the next read is exactly at len(data).
    with pytest.raises(ProtobufDecodeError, match="truncated varint"):
        decode_event_payload(payload)


@pytest.mark.parametrize(
    ("raw", "signed"),
    [
        (0, 0),
        ((1 << 63) - 1, (1 << 63) - 1),
        (1 << 63, -(1 << 63)),
        ((1 << 63) + 1, -(1 << 63) + 1),
        ((1 << 64) - 1, -1),
    ],
)
def test_int64_varint_is_twos_complement_at_the_sign_boundary(raw: int, signed: int) -> None:
    assert _decode_int64(raw) == signed


def test_pre_epoch_event_timestamp_is_decoded_as_negative_seconds() -> None:
    assert decode_event_payload(_field_bytes(1, _event(timestamp=(1 << 64) - 1))) == 1


def test_fixed64_ending_at_buffer_end_is_accepted_but_seven_bytes_are_truncated() -> None:
    received_at = datetime(2026, 8, 9, tzinfo=UTC)
    record = _record(1_786_237_105, _field_float(5, 50.0), _field_fixed64(20, 1))
    payload = _field_bytes(1, record) + _field_fixed64(2, 0x0102030405060708)

    (state,) = decode_monitor_records(payload, received_at=received_at)
    assert state.current_humidity == 50.0

    with pytest.raises(ProtobufDecodeError, match="truncated fixed64"):
        decode_monitor_records(payload[:-1], received_at=received_at)


def _sample_time(*timestamp_fields: bytes) -> datetime | None:
    (state,) = decode_monitor_records(
        _field_bytes(1, _timestamp_message(*timestamp_fields)),
        received_at=datetime(2026, 8, 9, tzinfo=UTC),
    )
    return state.sample_time


def test_monitor_timestamp_seconds_come_only_from_a_field_one_varint() -> None:
    seconds = 1_786_237_105
    expected = datetime.fromtimestamp(seconds, tz=UTC)
    # A trailing nanos varint must not be read as the seconds.
    assert _sample_time(_field_varint(1, seconds), _field_varint(2, 500)) == expected
    # Field 1 in any other wire type carries no seconds.
    assert _sample_time(_field_fixed32(1, seconds)) is None
    assert _sample_time(_field_fixed64(1, seconds)) is None
    assert _sample_time(_field_bytes(1, _field_varint(1, seconds))) is None


@pytest.mark.parametrize(
    "timestamp",
    [
        _field_fixed32(1, 1_786_237_105),
        _field_fixed64(1, 1_786_237_105),
        _field_bytes(1, _field_varint(1, 1_786_237_105)),
        _field_varint(1, 1_786_237_105) + _field_bytes(2, b""),
        _field_varint(1, 1_786_237_105) + _field_varint(3, 0),
    ],
)
def test_event_timestamp_rejects_wrong_wire_types_and_unknown_fields(timestamp: bytes) -> None:
    event = _field_bytes(1, timestamp) + _field_varint(2, 1)
    with pytest.raises(ProtobufDecodeError, match="event timestamp contains an unsupported field"):
        decode_event_payload(_field_bytes(1, event))


_VALID_EVENT_TIMESTAMP = _field_bytes(1, _field_varint(1, 1_786_237_105))


@pytest.mark.parametrize(
    "event",
    [
        _field_varint(1, 1_786_237_105),
        _VALID_EVENT_TIMESTAMP + _field_bytes(2, b"\x01"),
        _VALID_EVENT_TIMESTAMP + _field_varint(3, 1),
        _VALID_EVENT_TIMESTAMP + _field_fixed64(3, 1),
        _VALID_EVENT_TIMESTAMP + _field_bytes(4, b"home"),
    ],
)
def test_event_rejects_known_fields_in_the_wrong_wire_type(event: bytes) -> None:
    with pytest.raises(ProtobufDecodeError, match="event contains an unsupported field"):
        decode_event_payload(_field_bytes(1, event))


def test_monitor_record_timestamp_is_read_only_from_a_field_one_submessage() -> None:
    received_at = datetime(2026, 8, 9, tzinfo=UTC)
    timestamp = _field_varint(1, 1_786_237_105)

    # Field 1 as a varint is not a timestamp and does not break the record.
    (varint_field,) = decode_monitor_records(
        _field_bytes(1, _field_varint(1, 7) + _field_float(5, 50.0)), received_at=received_at
    )
    assert varint_field.sample_time is None
    assert varint_field.current_humidity == 50.0

    # A timestamp-shaped submessage under another field number is ignored.
    (other_field,) = decode_monitor_records(
        _field_bytes(1, _field_bytes(20, timestamp) + _field_float(5, 50.0)),
        received_at=received_at,
    )
    assert other_field.sample_time is None
    assert other_field.current_humidity == 50.0


def test_monitor_varint_fields_ignore_fixed64_encodings() -> None:
    record = _record(
        1_786_237_105,
        _field_fixed64(15, 2),
        _field_fixed64(13, 1),
        _field_varint(16, 1),
    )
    (state,) = decode_monitor_records(
        _field_bytes(1, record), received_at=datetime(2026, 8, 9, tzinfo=UTC)
    )

    assert state.mode is None
    assert state.monitor_is_sync is False
    assert state.online is True


def test_monitor_envelope_accepts_only_field_one_submessages_as_records() -> None:
    received_at = datetime(2026, 8, 9, tzinfo=UTC)
    record = _record(1_786_237_105, _field_float(5, 50.0))

    for envelope in (_field_varint(1, 1), _field_fixed64(1, 1), _field_bytes(2, record)):
        with pytest.raises(ProtobufDecodeError, match="no field-1 records"):
            decode_monitor_records(envelope, received_at=received_at)

    states = decode_monitor_records(
        _field_bytes(2, record) + _field_bytes(1, record) + _field_varint(1, 1),
        received_at=received_at,
    )
    assert len(states) == 1
    assert states[0].current_humidity == 50.0
