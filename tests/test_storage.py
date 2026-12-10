"""Tests for private baseline integrity and recovery metadata."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from homeassistant.exceptions import HomeAssistantError, UnsupportedStorageVersionError

from custom_components.nuve_local.protocol import NuveProtocolError
from custom_components.nuve_local.storage import (
    NuveBaselineStore,
    _build_storage_envelope,
    validate_stored_baselines,
)
from tests.helpers import settings_upload

SERIAL = "00-000-000000"
REVISION = "2026-08-09 06:00:00"


def _data() -> dict[str, object]:
    return {
        "settings": settings_upload(SERIAL),
        "settings_revision": REVISION,
        "auto_mode": {"auto_temp_low": 19.0, "auto_temp_high": 23.0},
        "auto_mode_revision": "2026-08-09 06:00:01",
    }


def test_storage_envelope_binds_serial_hashes_and_immutable_initial_capture() -> None:
    first_at = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
    first = _build_storage_envelope(_data(), serial=SERIAL, previous=None, saved_at=first_at)
    restored = validate_stored_baselines(first, serial=SERIAL)
    assert restored["settings"]["temp"] == 21.5
    assert first["complete"] is True
    assert first["serial_binding"] == SERIAL
    assert first["initial_capture"]["settings"]["temp"] == 21.5
    assert first["previous_good"] is None

    changed = _data()
    changed["settings"]["temp"] = 22.0
    second = _build_storage_envelope(
        changed,
        serial=SERIAL,
        previous=first,
        saved_at=first_at + timedelta(minutes=1),
    )
    assert second["initial_capture"] == first["initial_capture"]
    assert second["previous_good"]["settings"]["temp"] == 21.5


def test_corrupt_or_foreign_baseline_is_rejected() -> None:
    first = _build_storage_envelope(
        _data(),
        serial=SERIAL,
        previous=None,
        saved_at=datetime(2026, 8, 9, 6, 0, tzinfo=UTC),
    )
    changed = _data()
    changed["settings"]["temp"] = 22.0
    second = _build_storage_envelope(
        changed,
        serial=SERIAL,
        previous=first,
        saved_at=datetime(2026, 8, 9, 6, 1, tzinfo=UTC),
    )
    corrupt = copy.deepcopy(second)
    corrupt["settings"]["temp"] = 30.0

    with pytest.raises(NuveProtocolError):
        validate_stored_baselines(corrupt, serial=SERIAL)
    with pytest.raises(NuveProtocolError):
        validate_stored_baselines(second, serial="different")


def test_uncertain_command_delivery_boundary_survives_validation() -> None:
    delivered_at = datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC)
    data = _data()
    data["uncertain_command"] = {
        "kind": "settings",
        "desired": {"temp": 22.0},
        "delivered_at": delivered_at.isoformat(),
        "revision": "2026-08-09 06:00:02",
    }
    envelope = _build_storage_envelope(
        data,
        serial=SERIAL,
        previous=None,
        saved_at=delivered_at,
    )

    restored = validate_stored_baselines(envelope, serial=SERIAL)
    assert restored["uncertain_command"] == {
        "kind": "settings",
        "desired": {"temp": 22.0},
        "delivered_at": delivered_at,
        "revision": "2026-08-09 06:00:02",
        "journaled_at": None,
        "prior_revision": None,
    }

    data["uncertain_command"]["delivered_at"] = None
    provisional = _build_storage_envelope(
        data,
        serial=SERIAL,
        previous=envelope,
        saved_at=delivered_at,
    )
    restored = validate_stored_baselines(provisional, serial=SERIAL)
    assert restored["uncertain_command"]["delivered_at"] is None
    # A legacy write-ahead journal falls back to its envelope save time as a
    # conservative upper bound for when its body could have been sent.
    assert restored["uncertain_command"]["journaled_at"] == delivered_at


def test_write_ahead_journal_horizon_and_prior_revision_round_trip() -> None:
    journaled_at = datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC)
    data = _data()
    data["uncertain_command"] = {
        "kind": "settings",
        "desired": {"temp": 22.0},
        "delivered_at": None,
        "revision": "2026-08-09 06:00:02",
        "journaled_at": journaled_at.isoformat(),
        "prior_revision": REVISION,
    }
    envelope = _build_storage_envelope(
        data, serial=SERIAL, previous=None, saved_at=journaled_at + timedelta(minutes=5)
    )
    restored = validate_stored_baselines(envelope, serial=SERIAL)
    assert restored["uncertain_command"]["journaled_at"] == journaled_at
    assert restored["uncertain_command"]["prior_revision"] == REVISION

    for key, value in (("journaled_at", "not-a-time"), ("prior_revision", "2026-8-9 6:00:00")):
        broken = copy.deepcopy(data)
        broken["uncertain_command"][key] = value
        broken_envelope = _build_storage_envelope(
            broken, serial=SERIAL, previous=None, saved_at=journaled_at
        )
        with pytest.raises(NuveProtocolError):
            validate_stored_baselines(broken_envelope, serial=SERIAL)


def test_integral_auto_bounds_hash_as_their_restored_float_projection() -> None:
    data = _data()
    data["auto_mode"] = {"auto_temp_low": 19, "auto_temp_high": 23}
    envelope = _build_storage_envelope(
        data, serial=SERIAL, previous=None, saved_at=datetime(2026, 8, 9, tzinfo=UTC)
    )
    restored = validate_stored_baselines(envelope, serial=SERIAL)
    assert restored["auto_mode"] == {"auto_temp_low": 19.0, "auto_temp_high": 23.0}


def test_complete_display_journal_accepts_extra_device_keys() -> None:
    saved_at = datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC)
    data = _data()
    data["settings"]["settings"]["futureFirmwareKey"] = 7
    data["settings"]["backlight"]["futureFirmwareKey"] = "x"
    for section in ("settings", "backlight"):
        journal = copy.deepcopy(data)
        journal["uncertain_command"] = {
            "kind": "settings",
            "desired": {section: copy.deepcopy(data["settings"][section])},
            "delivered_at": saved_at.isoformat(),
            "revision": "2026-08-09 06:00:02",
        }
        envelope = _build_storage_envelope(journal, serial=SERIAL, previous=None, saved_at=saved_at)
        restored = validate_stored_baselines(envelope, serial=SERIAL)
        assert restored["uncertain_command"]["desired"][section]["futureFirmwareKey"] is not None


def test_uncertain_scheduled_fan_command_survives_validation() -> None:
    saved_at = datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC)
    data = _data()
    data["uncertain_command"] = {
        "kind": "settings",
        "desired": {"fan": {"mode": 1, "workingPerHour": 40}},
        "delivered_at": None,
        "revision": "2026-08-09 06:00:02",
    }
    envelope = _build_storage_envelope(
        data,
        serial=SERIAL,
        previous=None,
        saved_at=saved_at,
    )

    restored = validate_stored_baselines(envelope, serial=SERIAL)
    assert restored["uncertain_command"]["desired"] == data["uncertain_command"]["desired"]


@pytest.mark.parametrize("section", ["backlight", "settings"])
def test_uncertain_display_command_survives_validation(section: str) -> None:
    saved_at = datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC)
    data = _data()
    data["uncertain_command"] = {
        "kind": "settings",
        "desired": {section: copy.deepcopy(data["settings"][section])},
        "delivered_at": saved_at.isoformat(),
        "revision": "2026-08-09 06:00:02",
    }
    envelope = _build_storage_envelope(
        data,
        serial=SERIAL,
        previous=None,
        saved_at=saved_at,
    )

    restored = validate_stored_baselines(envelope, serial=SERIAL)
    assert restored["uncertain_command"]["desired"] == data["uncertain_command"]["desired"]


@pytest.mark.parametrize(
    "desired",
    [
        {"fan": {"mode": 3, "workingPerHour": 40}},
        {"fan": {"mode": 1, "workingPerHour": 9}},
        {"fan": {"mode": 1, "workingPerHour": 40}, "hold_period": "2: UntilChanged"},
        {"fan": {"mode": 1, "workingPerHour": 40}, "temp": 22.0},
    ],
)
def test_uncertain_fan_command_rejects_unproven_state(desired: dict[str, Any]) -> None:
    data = _data()
    data["uncertain_command"] = {
        "kind": "settings",
        "desired": desired,
        "delivered_at": None,
        "revision": "2026-08-09 06:00:02",
    }
    envelope = _build_storage_envelope(
        data,
        serial=SERIAL,
        previous=None,
        saved_at=datetime(2026, 8, 9, 6, 0, 2, tzinfo=UTC),
    )

    with pytest.raises(NuveProtocolError, match="uncertain fan"):
        validate_stored_baselines(envelope, serial=SERIAL)


class _UnderlyingStore:
    version = 1
    minor_version = 1
    key = "nuve_local.test.baselines"

    def __init__(
        self,
        path: Path,
        *,
        swallow_write: bool = False,
        defer_write: bool = False,
    ) -> None:
        self.path = str(path)
        self.swallow_write = swallow_write
        self.defer_write = defer_write
        self.persisted: dict[str, Any] | None = None
        self._data: dict[str, Any] | None = None

    async def async_save(self, data: dict[str, Any]) -> None:
        if self.defer_write:
            self._data = copy.deepcopy(data)
            return
        if not self.swallow_write:
            self.persisted = copy.deepcopy(data)
            Path(self.path).write_text(
                json.dumps(
                    {
                        "version": self.version,
                        "minor_version": self.minor_version,
                        "key": self.key,
                        "data": data,
                    }
                )
            )

    async def async_load(self) -> dict[str, Any] | None:
        if self._data is not None:
            return copy.deepcopy(self._data)
        return copy.deepcopy(self.persisted)


class _FakeHass:
    async def async_add_executor_job(self, target: Any, *args: Any) -> Any:
        return target(*args)


def _baseline_store(underlying: _UnderlyingStore) -> NuveBaselineStore:
    store = object.__new__(NuveBaselineStore)
    store._hass = _FakeHass()
    store._serial = SERIAL
    store._last_good_envelope = None
    store._store = underlying
    return store


def test_store_requires_verified_readback_before_accepting_commit(tmp_path: Path) -> None:
    async def scenario() -> None:
        swallowed = _baseline_store(
            _UnderlyingStore(tmp_path / "swallowed.json", swallow_write=True)
        )
        with pytest.raises(NuveProtocolError, match="commit could not be verified"):
            await swallowed.async_save(_data())
        assert swallowed._last_good_envelope is None

        deferred = _baseline_store(_UnderlyingStore(tmp_path / "deferred.json", defer_write=True))
        with pytest.raises(NuveProtocolError, match="deferred"):
            await deferred.async_save(_data())
        assert deferred._last_good_envelope is None

        durable = _baseline_store(_UnderlyingStore(tmp_path / "durable.json"))
        await durable.async_save(_data())
        assert durable._last_good_envelope is not None

    import asyncio

    asyncio.run(scenario())


def test_load_distinguishes_clean_start_from_existing_corrupt_storage(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        absent_underlying = _UnderlyingStore(tmp_path / "absent.json")
        absent = _baseline_store(absent_underlying)
        assert await absent.async_load(serial=SERIAL) == {}
        assert absent._last_good_envelope is None

        malformed_path = tmp_path / "malformed.json"
        malformed_path.write_text("{")
        malformed = _baseline_store(_UnderlyingStore(malformed_path))
        assert await malformed.async_load(serial=SERIAL) == {"persistence_fault": True}

        corrupt_envelope = _build_storage_envelope(
            _data(),
            serial=SERIAL,
            previous=None,
            saved_at=datetime(2026, 8, 9, 6, 0, tzinfo=UTC),
        )
        corrupt_envelope["settings"]["temp"] = 30.0
        corrupt_underlying = _UnderlyingStore(tmp_path / "corrupt.json")
        corrupt_underlying.persisted = corrupt_envelope
        corrupt = _baseline_store(corrupt_underlying)
        assert await corrupt.async_load(serial=SERIAL) == {"persistence_fault": True}

    import asyncio

    asyncio.run(scenario())


class _RaisingStore(_UnderlyingStore):
    def __init__(self, path: Path, error: BaseException) -> None:
        super().__init__(path)
        self.error = error

    async def async_load(self) -> dict[str, Any] | None:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        HomeAssistantError("synthetic permission denied"),
        UnsupportedStorageVersionError("nuve_local.test.baselines", 9, 1),
        KeyError("data"),
        TypeError("list indices must be integers"),
    ],
)
def test_unreadable_store_degrades_to_read_only_telemetry(
    tmp_path: Path, error: BaseException
) -> None:
    async def scenario() -> None:
        path = tmp_path / "unreadable.json"
        path.write_text("{}")
        store = _baseline_store(_RaisingStore(path, error))
        assert await store.async_load(serial=SERIAL) == {"persistence_fault": True}

    import asyncio

    asyncio.run(scenario())


def test_load_retains_valid_empty_envelope_and_latches_previous_recovery(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        saved_at = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
        empty_envelope = _build_storage_envelope(
            {}, serial=SERIAL, previous=None, saved_at=saved_at
        )
        empty_underlying = _UnderlyingStore(tmp_path / "empty.json")
        empty_underlying.persisted = empty_envelope
        empty = _baseline_store(empty_underlying)
        assert await empty.async_load(serial=SERIAL) == {}
        assert empty._last_good_envelope == empty_envelope

        first = _build_storage_envelope(_data(), serial=SERIAL, previous=None, saved_at=saved_at)
        second_data = _data()
        second_data["settings"]["temp"] = 22.0
        second = _build_storage_envelope(
            second_data,
            serial=SERIAL,
            previous=first,
            saved_at=saved_at + timedelta(minutes=1),
        )
        second["settings"]["temp"] = 30.0
        recovered_underlying = _UnderlyingStore(tmp_path / "recovered.json")
        recovered_underlying.persisted = second
        recovered = _baseline_store(recovered_underlying)
        restored = await recovered.async_load(serial=SERIAL)
        assert restored["settings"]["temp"] == 21.5
        assert restored["recovered_from_previous"] is True
        # The recovered copy is resealed as the new current envelope, chained
        # to the previous-good copy, with revision floors raised past any
        # revision the lost write could have issued.
        resealed = recovered_underlying.persisted
        assert resealed is not None
        assert resealed["previous_good"] == {
            key: value for key, value in first.items() if key != "previous_good"
        }
        assert resealed["initial_capture"] == first["initial_capture"]
        assert recovered._last_good_envelope == resealed
        assert restored["settings_revision_floor"] > REVISION
        assert restored["auto_revision_floor"] > "2026-08-09 06:00:01"

        # The next reload loads that copy directly and no longer re-latches.
        reloaded = _baseline_store(recovered_underlying)
        again = await reloaded.async_load(serial=SERIAL)
        assert "recovered_from_previous" not in again
        assert again["settings"]["temp"] == 21.5
        assert again["settings_revision_floor"] == restored["settings_revision_floor"]

        # A reseal that cannot be committed leaves this session recovered.
        unsealable_underlying = _UnderlyingStore(tmp_path / "unsealable.json", swallow_write=True)
        unsealable_underlying.persisted = copy.deepcopy(second)
        unsealable = _baseline_store(unsealable_underlying)
        still = await unsealable.async_load(serial=SERIAL)
        assert still["recovered_from_previous"] is True
        assert unsealable_underlying.persisted == second

        both_bad = copy.deepcopy(second)
        both_bad["previous_good"]["settings"]["temp"] = 31.0
        both_bad_underlying = _UnderlyingStore(tmp_path / "both-bad.json")
        both_bad_underlying.persisted = both_bad
        bad = _baseline_store(both_bad_underlying)
        assert await bad.async_load(serial=SERIAL) == {"persistence_fault": True}

    import asyncio

    asyncio.run(scenario())


def _corrupt_second_envelope() -> tuple[dict[str, Any], dict[str, Any]]:
    saved_at = datetime(2026, 8, 9, 6, 0, tzinfo=UTC)
    first = _build_storage_envelope(_data(), serial=SERIAL, previous=None, saved_at=saved_at)
    second_data = _data()
    second_data["settings"]["temp"] = 22.0
    second = _build_storage_envelope(
        second_data, serial=SERIAL, previous=first, saved_at=saved_at + timedelta(minutes=1)
    )
    second["settings"]["temp"] = 30.0
    return first, second


def test_resealed_recovery_carries_a_durable_resync_marker(tmp_path: Path) -> None:
    async def scenario() -> None:
        _first, second = _corrupt_second_envelope()
        underlying = _UnderlyingStore(tmp_path / "recovered.json")
        underlying.persisted = second
        restored = await _baseline_store(underlying).async_load(serial=SERIAL)
        assert restored["recovered_from_previous"] is True
        assert restored["recovery_resync_required"] is True
        resealed = underlying.persisted
        assert resealed is not None and resealed["recovery_resync_required"] is True

        # The resealed (writable) session restores the marker, not the latch.
        again = await _baseline_store(underlying).async_load(serial=SERIAL)
        assert "recovered_from_previous" not in again
        assert again["recovery_resync_required"] is True

        # Clearing it is an ordinary durable save without the key.
        store = _baseline_store(underlying)
        await store.async_load(serial=SERIAL)
        cleared = {key: value for key, value in again.items() if key != "recovery_resync_required"}
        await store.async_save(cleared)
        final = await _baseline_store(underlying).async_load(serial=SERIAL)
        assert "recovery_resync_required" not in final

    import asyncio

    asyncio.run(scenario())


def test_stored_recovery_marker_must_be_true() -> None:
    envelope = _build_storage_envelope(
        {**_data(), "recovery_resync_required": False},
        serial=SERIAL,
        previous=None,
        saved_at=datetime(2026, 8, 9, 6, 0, tzinfo=UTC),
    )
    with pytest.raises(NuveProtocolError, match="recovery marker"):
        validate_stored_baselines(envelope, serial=SERIAL)


class _ExplodingSaveStore(_UnderlyingStore):
    async def async_save(self, data: dict[str, Any]) -> None:
        raise RuntimeError("synthetic unexpected reseal failure")


def test_unexpected_reseal_error_degrades_to_read_only_recovery(tmp_path: Path) -> None:
    async def scenario() -> None:
        _first, second = _corrupt_second_envelope()
        underlying = _ExplodingSaveStore(tmp_path / "exploding.json")
        underlying.persisted = copy.deepcopy(second)
        restored = await _baseline_store(underlying).async_load(serial=SERIAL)
        # Setup continues on the recovered copy, latched read-only for this session.
        assert restored["recovered_from_previous"] is True
        assert restored["settings"]["temp"] == 21.5
        assert underlying.persisted == second

    import asyncio

    asyncio.run(scenario())


class _RewrappingStore(_UnderlyingStore):
    """Commit a Store file whose wrapper or data a test has altered after the write."""

    def __init__(self, path: Path, rewrap: Any) -> None:
        super().__init__(path)
        self.rewrap = rewrap

    async def async_save(self, data: dict[str, Any]) -> None:
        self.persisted = copy.deepcopy(data)
        outer = {
            "version": self.version,
            "minor_version": self.minor_version,
            "key": self.key,
            "data": copy.deepcopy(data),
        }
        Path(self.path).write_text(json.dumps(self.rewrap(outer)))


def _with(**changes: Any) -> Any:
    return lambda outer: {**outer, **changes}


def _stale_data(outer: dict[str, Any]) -> dict[str, Any]:
    """A readable, well-wrapped object that is not the envelope just written."""

    return {**outer, "data": {**outer["data"], "commit_id": "0" * 32}}


UNVERIFIABLE_COMMITS = {
    "stale data object": _stale_data,
    "wrapper is a list": lambda outer: [outer],
    "wrong version": _with(version=2),
    "wrong minor version": _with(minor_version=2),
    "wrong key": _with(key="nuve_local.other.baselines"),
    "data is not an object": lambda outer: {**outer, "data": [outer["data"]]},
}


@pytest.mark.parametrize("case", UNVERIFIABLE_COMMITS, ids=list(UNVERIFIABLE_COMMITS))
def test_store_refuses_a_commit_whose_readback_is_not_the_exact_envelope(
    tmp_path: Path, case: str
) -> None:
    async def scenario() -> None:
        underlying = _RewrappingStore(tmp_path / "rewrapped.json", UNVERIFIABLE_COMMITS[case])
        store = _baseline_store(underlying)
        with pytest.raises(NuveProtocolError, match="commit could not be verified"):
            await store.async_save(_data())
        assert store._last_good_envelope is None

    import asyncio

    asyncio.run(scenario())


def test_store_accepts_a_readback_wrapper_without_a_minor_version(tmp_path: Path) -> None:
    async def scenario() -> None:
        def drop_minor(outer: dict[str, Any]) -> dict[str, Any]:
            return {key: value for key, value in outer.items() if key != "minor_version"}

        store = _baseline_store(_RewrappingStore(tmp_path / "legacy.json", drop_minor))
        await store.async_save(_data())
        assert store._last_good_envelope is not None
        assert store._last_good_envelope["settings"]["temp"] == 21.5

    import asyncio

    asyncio.run(scenario())


@pytest.mark.parametrize("section", ["settings", "auto_mode"])
def test_partial_baseline_saves_incomplete_and_restores_only_its_section(
    tmp_path: Path, section: str
) -> None:
    async def scenario() -> None:
        data = {key: value for key, value in _data().items() if key.startswith(section)}
        underlying = _UnderlyingStore(tmp_path / "partial.json")
        await _baseline_store(underlying).async_save(data)

        persisted = underlying.persisted
        assert persisted is not None
        assert persisted["complete"] is False
        # Only a settings upload seeds the immutable initial capture.
        assert ("initial_capture" in persisted) is (section == "settings")

        restored = await _baseline_store(underlying).async_load(serial=SERIAL)
        assert set(restored) == set(data)
        assert restored[f"{section}_revision"] == data[f"{section}_revision"]

    import asyncio

    asyncio.run(scenario())


@pytest.mark.parametrize("missing", ["settings", "settings_revision"])
def test_settings_without_its_revision_pair_is_refused_before_commit(
    tmp_path: Path, missing: str
) -> None:
    async def scenario() -> None:
        data = _data()
        del data[missing]
        underlying = _UnderlyingStore(tmp_path / "unpaired.json")
        store = _baseline_store(underlying)
        with pytest.raises(NuveProtocolError, match="storage validation failed"):
            await store.async_save(data)
        assert underlying.persisted is None
        assert store._last_good_envelope is None

    import asyncio

    asyncio.run(scenario())
