"""Tests for Nuve telemetry sensor presentation."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from homeassistant.const import EntityCategory
from homeassistant.core import State
from homeassistant.helpers.restore_state import ExtraStoredData

from custom_components.nuve_local.const import (
    MAX_ALERT_ID,
    MAX_ALERT_TYPE_LENGTH,
    MAX_ALERTS_PER_PUSH,
)
from custom_components.nuve_local.models import NuveState, NuveSystemType
from custom_components.nuve_local.protocol import SYSTEM_SETTINGS_KEYS
from custom_components.nuve_local.runtime import NuveRuntime
from custom_components.nuve_local.sensor import (
    RUNTIME_SENSORS,
    SENSORS,
    NuveRestoredSensor,
    _NuveExtraStoredData,
    _parse_iso_datetime,
)
from tests.helpers import SYSTEM_BINARY_SENSOR_FIELDS, SYSTEM_SENSOR_FIELDS, settings_upload


def _runtime(state: NuveState) -> NuveRuntime:
    return NuveRuntime(serial="00-000-000000", state=state)


def test_air_quality_sensor_preserves_unlabelled_firmware_categories() -> None:
    description = next(item for item in SENSORS if item.key == "air_quality_level")

    assert description.options == ["none", "level_0", "level_1", "level_2"]
    assert description.value_fn(_runtime(NuveState(air_quality_level=0))) == "none"
    assert description.value_fn(_runtime(NuveState(air_quality_level=1))) == "level_0"
    assert description.value_fn(_runtime(NuveState(air_quality_level=3))) == "level_2"
    assert description.value_fn(_runtime(NuveState())) is None


def test_proven_diagnostic_telemetry_has_dedicated_sensors() -> None:
    descriptions = {item.key: item for item in SENSORS}
    state = NuveState(
        air_pressure=1008.0,
        cooling_stage=2,
        heating_stage=0,
        mcu_temperature=31.5,
        system_type=NuveSystemType.HEAT_PUMP,
        schedule_type=8,
        target_humidity=45.0,
    )

    runtime = _runtime(state)
    assert descriptions["air_pressure"].value_fn(runtime) == 1008.0
    assert descriptions["air_pressure"].entity_registry_enabled_default is True
    assert descriptions["cooling_stage"].value_fn(runtime) == 2
    assert descriptions["heating_stage"].value_fn(runtime) == 0
    assert descriptions["mcu_temperature"].value_fn(runtime) == 31.5
    assert descriptions["system_type"].value_fn(runtime) == "heat_pump"
    assert descriptions["schedule_type"].value_fn(runtime) == "hold"
    assert descriptions["target_humidity"].value_fn(runtime) == 45.0


def test_enum_sensors_reject_unknown_wire_values() -> None:
    descriptions = {item.key: item for item in SENSORS}

    assert descriptions["system_type"].value_fn(_runtime(NuveState())) is None
    assert descriptions["schedule_type"].value_fn(_runtime(NuveState(schedule_type=99))) is None


def test_private_settings_diagnostics_expose_firmware_and_raw_strength_only() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    runtime.settings_snapshot = settings_upload(runtime.serial)
    descriptions = {item.key: item for item in RUNTIME_SENSORS}

    assert descriptions["firmware_version"].value_fn(runtime) == "1.5.7.4"
    assert descriptions["wifi_strength"].value_fn(runtime) == "-50"
    assert "wifi_name" not in descriptions


def test_installer_sensors_are_complete_read_only_diagnostics() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    runtime.settings_snapshot = settings_upload(runtime.serial)
    descriptions = {item.key: item for item in RUNTIME_SENSORS}

    assert descriptions["configured_equipment_type"].value_fn(runtime) == "heat_pump"
    assert descriptions["configured_cooling_stages"].value_fn(runtime) == 2
    assert descriptions["dual_fuel_manual_heating_code"].value_fn(runtime) == 2
    assert descriptions["accessory_wire"].value_fn(runtime) == "None"
    assert descriptions["accessory_mode_code"].value_fn(runtime) == 0
    for description in RUNTIME_SENSORS:
        if description.key not in {"firmware_version", "wifi_strength"}:
            assert description.entity_registry_enabled_default is False
            assert description.entity_category == EntityCategory.DIAGNOSTIC

    assert SYSTEM_SENSOR_FIELDS | SYSTEM_BINARY_SENSOR_FIELDS | {"wifiStrength"} == (
        SYSTEM_SETTINGS_KEYS - {"sn", "wifiName"}
    )
    assert "sn" not in SYSTEM_SENSOR_FIELDS
    assert "wifiName" not in SYSTEM_SENSOR_FIELDS


def test_sensor_helpers_reject_bool_accessories_and_blank_strings() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    upload = settings_upload(runtime.serial)
    upload["system"]["systemAccessories"]["mode"] = True
    upload["firmware"]["firmware-version"] = ""
    upload["system"]["wifiStrength"] = ""
    runtime.settings_snapshot = upload
    descriptions = {item.key: item for item in RUNTIME_SENSORS}

    assert descriptions["accessory_mode_code"].value_fn(runtime) is None
    assert descriptions["firmware_version"].value_fn(runtime) is None
    assert descriptions["wifi_strength"].value_fn(runtime) is None


def test_parse_iso_datetime_rejects_blank_invalid_overflow_and_naive() -> None:
    assert _parse_iso_datetime(None) is None
    assert _parse_iso_datetime("") is None
    assert _parse_iso_datetime("not-a-timestamp") is None
    assert _parse_iso_datetime("2026-12-10T10:00:00") is None
    assert _parse_iso_datetime("0001-01-01T00:00:00+05:00") is None
    assert _parse_iso_datetime("9999-12-31T23:59:59-05:00") is None
    parsed = _parse_iso_datetime("2026-12-10T12:00:00+02:00")
    assert parsed == datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    assert parsed is not None
    assert parsed.tzinfo is UTC


def test_runtime_restore_alert_validates_and_preserves_monotonic_id() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    restored_at = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    # Boundary rejections
    assert not runtime.async_restore_alert((), received_at=restored_at, alert_id=1, alert_count=1)
    assert not runtime.async_restore_alert(
        tuple(f"a{i}" for i in range(MAX_ALERTS_PER_PUSH + 1)),
        received_at=restored_at,
        alert_id=1,
        alert_count=1,
    )
    assert not runtime.async_restore_alert(
        ("",), received_at=restored_at, alert_id=1, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("x" * (MAX_ALERT_TYPE_LENGTH + 1),), received_at=restored_at, alert_id=1, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("bad\x07type",), received_at=restored_at, alert_id=1, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("temp_high",),
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC).replace(tzinfo=None),
        alert_id=1,
        alert_count=1,
    )
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=restored_at, alert_id=True, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=restored_at, alert_id=0, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=restored_at, alert_id=MAX_ALERT_ID + 1, alert_count=1
    )
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=restored_at, alert_id=1, alert_count=True
    )
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=restored_at, alert_id=1, alert_count=0
    )
    assert not runtime.async_restore_alert(
        ("temp_high",),
        received_at=restored_at,
        alert_id=1.5,  # type: ignore[arg-type]
        alert_count=1,
    )
    assert not runtime.async_restore_alert(
        ("temp_high",),
        received_at=restored_at,
        alert_id=1,
        alert_count=1.5,  # type: ignore[arg-type]
    )
    # Extreme aware timestamp causing OverflowError on astimezone(UTC) must not partially mutate
    overflow_dt = datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5)))
    assert not runtime.async_restore_alert(
        ("temp_high",), received_at=overflow_dt, alert_id=1, alert_count=1
    )
    assert runtime.last_alert_type is None
    assert runtime.last_alert_types == ()
    assert runtime.last_alert_at is None
    assert runtime.last_alert_id is None
    assert runtime.alert_count == 0

    # Non-UTC offset is normalized to UTC and listeners are notified on restore
    notified = 0

    def _on_update() -> None:
        nonlocal notified
        notified += 1

    runtime.async_subscribe(_on_update)
    offset_dt = datetime(2026, 12, 10, 11, 0, tzinfo=timezone(timedelta(hours=2)))
    max_types = tuple(f"t{i}" for i in range(MAX_ALERTS_PER_PUSH))
    assert runtime.async_restore_alert(
        max_types, received_at=offset_dt, alert_id=MAX_ALERT_ID, alert_count=1
    )
    assert notified == 1
    assert runtime.last_alert_type == "t0"
    assert runtime.last_alert_types == max_types
    assert runtime.last_alert_at == restored_at
    assert runtime.last_alert_at is not None
    assert runtime.last_alert_at.tzinfo is UTC
    assert runtime.last_alert_id == MAX_ALERT_ID
    assert runtime.alert_count == 1

    # Once populated, a second restore cannot overwrite live/restored state
    assert not runtime.async_restore_alert(
        ("other",), received_at=restored_at, alert_id=5, alert_count=2
    )
    assert runtime.last_alert_type == "t0"

    # A live alert recorded before restore always wins
    runtime_live = NuveRuntime(serial="00-000-000000")
    live_id = runtime_live.async_record_alert(("fan_malfunction",), received_at=restored_at)
    assert not runtime_live.async_restore_alert(
        ("temp_high",), received_at=restored_at - timedelta(hours=1), alert_id=999, alert_count=9
    )
    assert runtime_live.last_alert_type == "fan_malfunction"
    assert runtime_live.last_alert_id == live_id
    assert runtime_live.alert_count == 1

    # Next live alert after restored high ID stays strictly monotonic even on backwards clock
    runtime2 = NuveRuntime(serial="00-000-000000")
    assert runtime2.async_restore_alert(
        ("x" * MAX_ALERT_TYPE_LENGTH,),
        received_at=restored_at,
        alert_id=99_999_999,
        alert_count=4,
    )
    earlier = restored_at - timedelta(hours=2)
    next_id = runtime2.async_record_alert(("fan_malfunction",), received_at=earlier)
    assert next_id == 100_000_000
    assert runtime2.alert_count == 5


def test_runtime_restore_startup_report_validates_and_respects_live_precedence() -> None:
    runtime = NuveRuntime(serial="00-000-000000")
    ts = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)

    assert not runtime.async_restore_startup_report(
        received_at=datetime(2026, 12, 10, 9, 0, tzinfo=UTC).replace(tzinfo=None),
        report_count=1,
    )
    assert not runtime.async_restore_startup_report(received_at=ts, report_count=True)
    assert not runtime.async_restore_startup_report(received_at=ts, report_count=0)
    assert not runtime.async_restore_startup_report(
        received_at=ts,
        report_count=1.5,  # type: ignore[arg-type]
    )
    overflow_dt = datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-5)))
    assert not runtime.async_restore_startup_report(received_at=overflow_dt, report_count=1)
    assert runtime.last_startup_report_at is None

    notified = 0

    def _on_startup() -> None:
        nonlocal notified
        notified += 1

    runtime.async_subscribe(_on_startup)
    offset_ts = datetime(2026, 12, 10, 11, 0, tzinfo=timezone(timedelta(hours=2)))
    assert runtime.async_restore_startup_report(received_at=offset_ts, report_count=3)
    assert notified == 1
    assert runtime.last_startup_report_at == ts
    assert runtime.last_startup_report_at is not None
    assert runtime.last_startup_report_at.tzinfo is UTC
    assert runtime.startup_report_count == 3

    # A live report recorded before restore cannot be overwritten
    runtime_live = NuveRuntime(serial="00-000-000000")
    runtime_live.async_record_startup_report(received_at=ts)
    assert not runtime_live.async_restore_startup_report(
        received_at=ts - timedelta(hours=1), report_count=9
    )
    assert runtime_live.last_startup_report_at == ts
    assert runtime_live.startup_report_count == 1


def test_restored_sensor_extra_data_and_legacy_fallback() -> None:
    async def scenario() -> None:
        alert_desc = next(item for item in SENSORS if item.key == "last_alert")
        startup_desc = next(item for item in SENSORS if item.key == "last_startup_report")
        ts = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)

        # Extra data is None before any event, exact dict afterwards
        rt = NuveRuntime(serial="00-000-000000")
        alert_sensor = NuveRestoredSensor(rt, alert_desc)
        startup_sensor = NuveRestoredSensor(rt, startup_desc)
        assert alert_sensor.extra_restore_state_data is None
        assert startup_sensor.extra_restore_state_data is None

        aid = rt.async_record_alert(("temp_high", "air_quality"), received_at=ts)
        rt.async_record_startup_report(received_at=ts)
        alert_extra = alert_sensor.extra_restore_state_data
        startup_extra = startup_sensor.extra_restore_state_data
        assert alert_extra is not None
        assert alert_extra.as_dict() == {
            "alert_types": ["temp_high", "air_quality"],
            "received_at": ts.isoformat(),
            "alert_id": aid,
            "alert_count": 1,
        }
        assert startup_extra is not None
        assert startup_extra.as_dict() == {
            "received_at": ts.isoformat(),
            "report_count": 1,
        }

        # Corrupt extra data falls back defensively to stored State attributes/state
        class _StubSensor(NuveRestoredSensor):
            def __init__(
                self,
                runtime: NuveRuntime,
                desc: Any,
                *,
                extra: ExtraStoredData | None,
                state: State | None,
            ) -> None:
                super().__init__(runtime, desc)
                self._extra = extra
                self._state = state

            async def async_get_last_extra_data(self) -> ExtraStoredData | None:
                return self._extra

            async def async_get_last_state(self) -> State | None:
                return self._state

            def async_on_remove(self, func: Any) -> None:
                return None

            def async_write_ha_state(self) -> None:
                return None

        rt_legacy = NuveRuntime(serial="00-000-000000")
        legacy_alert = _StubSensor(
            rt_legacy,
            alert_desc,
            extra=_NuveExtraStoredData({"alert_types": [123]}),
            state=State(
                "sensor.nuve_samo_last_alert",
                "temp_high",
                {
                    "alert_types": ["temp_high"],
                    "received_at": ts.isoformat(),
                    "alert_id": 42,
                    "alert_count": 2,
                },
            ),
        )
        await legacy_alert.async_added_to_hass()
        assert rt_legacy.last_alert_type == "temp_high"
        assert rt_legacy.last_alert_id == 42
        assert rt_legacy.alert_count == 2

        legacy_startup = _StubSensor(
            rt_legacy,
            startup_desc,
            extra=None,
            state=State("sensor.nuve_samo_last_startup_report", ts.isoformat()),
        )
        await legacy_startup.async_added_to_hass()
        assert rt_legacy.last_startup_report_at == ts
        assert rt_legacy.startup_report_count == 1

        # Unavailable/corrupt state leaves runtime untouched
        rt_empty = NuveRuntime(serial="00-000-000000")
        bad_startup = _StubSensor(
            rt_empty,
            startup_desc,
            extra=_NuveExtraStoredData({"received_at": "bad", "report_count": "nope"}),
            state=State("sensor.nuve_samo_last_startup_report", "unavailable"),
        )
        await bad_startup.async_added_to_hass()
        assert rt_empty.last_startup_report_at is None
        assert rt_empty.startup_report_count == 0

        # Single-field corrupt extra payloads must all fail cleanly (not partially apply)
        valid_alert = {
            "alert_types": ["temp_high"],
            "received_at": ts.isoformat(),
            "alert_id": 55,
            "alert_count": 2,
        }
        for bad_payload in (
            {**valid_alert, "alert_types": "not-a-list"},
            {**valid_alert, "alert_types": [123]},
            {**valid_alert, "received_at": "not-a-date"},
            {**valid_alert, "received_at": "0001-01-01T00:00:00+05:00"},
            {**valid_alert, "alert_id": "55"},
            {**valid_alert, "alert_id": True},
            {**valid_alert, "alert_count": "2"},
            {**valid_alert, "alert_count": True},
        ):
            rt_bad = NuveRuntime(serial="00-000-000000")
            s_bad = _StubSensor(
                rt_bad, alert_desc, extra=_NuveExtraStoredData(bad_payload), state=None
            )
            await s_bad.async_added_to_hass()
            assert rt_bad.last_alert_type is None

        # Non-mapping extra_data and live-event-before-added precedence
        class _NonMappingExtra(ExtraStoredData):
            def as_dict(self) -> Any:
                return ["not", "a", "dict"]

        rt_nonmap = NuveRuntime(serial="00-000-000000")
        await _StubSensor(
            rt_nonmap, alert_desc, extra=_NonMappingExtra(), state=None
        ).async_added_to_hass()
        assert rt_nonmap.last_alert_type is None

        rt_live_first = NuveRuntime(serial="00-000-000000")
        live_aid = rt_live_first.async_record_alert(("fan_malfunction",), received_at=ts)
        await _StubSensor(
            rt_live_first,
            alert_desc,
            extra=_NuveExtraStoredData(valid_alert),
            state=None,
        ).async_added_to_hass()
        assert rt_live_first.last_alert_type == "fan_malfunction"
        assert rt_live_first.last_alert_id == live_aid

        for bad_startup_payload in (
            {"received_at": "bad", "report_count": 2},
            {"received_at": "9999-12-31T23:59:59-05:00", "report_count": 2},
            {"received_at": ts.isoformat(), "report_count": "2"},
            {"received_at": ts.isoformat(), "report_count": True},
        ):
            rt_bad = NuveRuntime(serial="00-000-000000")
            s_bad = _StubSensor(
                rt_bad, startup_desc, extra=_NuveExtraStoredData(bad_startup_payload), state=None
            )
            await s_bad.async_added_to_hass()
            assert rt_bad.last_startup_report_at is None

    asyncio.run(scenario())
