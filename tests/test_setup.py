"""Setup-time safety and lifecycle tests."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.exceptions import ConfigEntryNotReady

from custom_components.nuve_local import async_setup_entry, async_unload_entry
from custom_components.nuve_local.sources import validated_outdoor_temperature_c

# America/Puerto_Rico keeps UTC-4 all year, so the expected offset is a constant
# and these tests do not depend on the date they run (Halifax failed every winter).
TEST_TIME_ZONE = "America/Puerto_Rico"
TEST_UTC_OFFSET = -4 * 3600


@pytest.fixture(autouse=True)
def stub_repairs_manager(monkeypatch: Any) -> None:
    """Keep setup fakes focused on integration lifecycle, not HA's registry internals."""

    class FakeRepairManager:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def start(self) -> None:
            pass

        def shutdown(self) -> None:
            pass

    monkeypatch.setattr(
        "custom_components.nuve_local.NuveRepairManager",
        FakeRepairManager,
    )


async def _run_unload_callbacks(entry: FakeEntry) -> None:
    """Run the entry's cleanups the way Home Assistant does after a successful unload."""

    for callback in entry.unload_callbacks:
        result = callback()
        if asyncio.iscoroutine(result):
            await result


def test_outdoor_temperature_requires_an_explicit_valid_unit() -> None:
    assert validated_outdoor_temperature_c("50", "°F") == pytest.approx(10.0)
    with pytest.raises(ValueError, match="missing its unit"):
        validated_outdoor_temperature_c("50", None)


@dataclass
class FakeBus:
    def async_listen_once(self, event: str, callback: Any) -> Any:
        return lambda: None


@dataclass
class FakeConfigEntries:
    async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
        raise AssertionError("platform setup must not run after listener start fails")


@dataclass
class FakeHass:
    bus: FakeBus = field(default_factory=FakeBus)
    config_entries: FakeConfigEntries = field(default_factory=FakeConfigEntries)


@dataclass
class FakeEntry:
    data: dict[str, Any]
    options: dict[str, Any] = field(default_factory=dict)
    entry_id: str = "test-entry"
    runtime_data: Any = None
    unload_callbacks: list[Any] = field(default_factory=list)

    def async_on_unload(self, callback: Any) -> None:
        self.unload_callbacks.append(callback)


def test_listener_start_failure_cleans_restored_bootstrap_timer(monkeypatch: Any) -> None:
    async def scenario() -> None:
        now = datetime.now(UTC)
        revision = now.strftime("%Y-%m-%d %H:%M:%S")

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {
                    "settings_revision_floor": revision,
                    "auto_revision_floor": revision,
                    "bootstrap": {
                        "revision": revision,
                        "armed_at": now.isoformat(),
                        "expires_at": (now + timedelta(minutes=1)).isoformat(),
                        "settings_served": False,
                        "auto_served": False,
                    },
                }

        stopped = False

        async def failing_start(self: Any) -> None:
            raise OSError("synthetic bind failure")

        async def tracked_stop(self: Any) -> None:
            nonlocal stopped
            stopped = True
            await self._runtime.async_shutdown()

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr(
            "custom_components.nuve_local.server.NuveApiServer.async_start", failing_start
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.server.NuveApiServer.async_stop", tracked_stop
        )
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "api_hostname": "nuve-local.example.net",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
            }
        )

        with pytest.raises(ConfigEntryNotReady, match="listener could not start"):
            await async_setup_entry(FakeHass(), entry)  # type: ignore[arg-type]
        assert stopped is True
        assert entry.runtime_data.runtime._stopped is True
        assert entry.runtime_data.runtime._bootstrap_timer.scheduled is False

    asyncio.run(scenario())


def test_successful_setup_and_unload_own_the_server_lifecycle(monkeypatch: Any) -> None:
    async def scenario() -> None:
        lifecycle: list[str] = []

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        class FakeServer:
            def __init__(self, **kwargs: Any) -> None:
                self._runtime = kwargs["runtime"]

            async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
                return None

            async def async_start(self) -> None:
                lifecycle.append("started")

            async def async_stop(self) -> None:
                lifecycle.append("stopped")
                await self._runtime.async_shutdown()

        class SuccessfulConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                lifecycle.append("platforms_forwarded")

            async def async_unload_platforms(self, entry: Any, platforms: list[str]) -> bool:
                lifecycle.append("platforms_unloaded")
                return True

        @dataclass
        class LifecycleHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: SuccessfulConfigEntries = field(default_factory=SuccessfulConfigEntries)

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
            }
        )
        hass = LifecycleHass()

        assert await async_setup_entry(hass, entry) is True  # type: ignore[arg-type]
        assert lifecycle == ["started", "platforms_forwarded"]
        assert await async_unload_entry(hass, entry) is True  # type: ignore[arg-type]
        assert lifecycle == ["started", "platforms_forwarded", "platforms_unloaded", "stopped"]
        assert entry.runtime_data.runtime._stopped is True

    asyncio.run(scenario())


def test_failed_platform_unload_preserves_the_running_server() -> None:
    async def scenario() -> None:
        stopped = False

        class FakeServer:
            async def async_stop(self) -> None:
                nonlocal stopped
                stopped = True

        class RefusingConfigEntries:
            async def async_unload_platforms(self, entry: Any, platforms: list[str]) -> bool:
                return False

        @dataclass
        class UnloadHass:
            config_entries: RefusingConfigEntries = field(default_factory=RefusingConfigEntries)

        entry = FakeEntry(data={})
        entry.runtime_data = type("RuntimeData", (), {"server": FakeServer()})()

        assert await async_unload_entry(UnloadHass(), entry) is False  # type: ignore[arg-type]
        assert stopped is False

    asyncio.run(scenario())


def test_platform_setup_failure_stops_the_listener(monkeypatch: Any) -> None:
    async def scenario() -> None:
        lifecycle: list[str] = []

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        class FakeServer:
            def __init__(self, **kwargs: Any) -> None:
                self._runtime = kwargs["runtime"]

            async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
                return None

            async def async_start(self) -> None:
                lifecycle.append("started")

            async def async_stop(self) -> None:
                lifecycle.append("stopped")
                await self._runtime.async_shutdown()

        class FailingConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                raise RuntimeError("synthetic platform failure")

        @dataclass
        class FailingHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: FailingConfigEntries = field(default_factory=FailingConfigEntries)

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
            }
        )

        with pytest.raises(RuntimeError, match="synthetic platform failure"):
            await async_setup_entry(FailingHass(), entry)  # type: ignore[arg-type]
        assert lifecycle == ["started", "stopped"]
        assert entry.runtime_data.runtime._stopped is True

    asyncio.run(scenario())


def test_setup_uses_current_override_and_caches_daily_weather(monkeypatch: Any) -> None:
    async def scenario() -> None:
        @dataclass
        class FakeState:
            state: str
            attributes: dict[str, Any]
            name: str
            last_reported: datetime

        now = datetime.now(UTC)
        state_map = {
            "sensor.outdoor": FakeState(
                state="68",
                attributes={"unit_of_measurement": "°F", "humidity": 55},
                name="Garden sensor",
                last_reported=now,
            ),
            "weather.local": FakeState(
                state="partlycloudy",
                attributes={
                    "temperature": 12,
                    "temperature_unit": "°C",
                    "humidity": 70,
                    "supported_features": 1,
                },
                name="Amherst",
                last_reported=now,
            ),
        }

        class FakeStates:
            def get(self, entity_id: str) -> Any:
                return state_map.get(entity_id)

        class FakeServices:
            calls: list[tuple[Any, ...]] = []

            async def async_call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                self.calls.append((args, kwargs))
                return {
                    "weather.local": {
                        "forecast": [
                            {
                                "datetime": now.date().isoformat(),
                                "temperature": 24,
                                "templow": 17,
                                "humidity": 70,
                                "condition": "partlycloudy",
                            }
                        ]
                    }
                }

        class SuccessfulConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                return None

        @dataclass
        class FakeConfig:
            time_zone: str = TEST_TIME_ZONE
            country: str = "CA"

        @dataclass
        class WeatherHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: SuccessfulConfigEntries = field(default_factory=SuccessfulConfigEntries)
            states: FakeStates = field(default_factory=FakeStates)
            services: FakeServices = field(default_factory=FakeServices)
            config: FakeConfig = field(default_factory=FakeConfig)
            created_tasks: list[asyncio.Task[Any]] = field(default_factory=list)

            def async_create_task(self, coro: Any, name: str) -> asyncio.Task[Any]:
                task = asyncio.create_task(coro, name=name)
                self.created_tasks.append(task)
                return task

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        class FakeServer:
            def __init__(self, **kwargs: Any) -> None:
                self._runtime = kwargs["runtime"]

            async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
                return None

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                await self._runtime.async_shutdown()

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
        state_change_callbacks: list[Any] = []

        def track_state_change(*args: Any, **kwargs: Any) -> Any:
            state_change_callbacks.append(args[2])
            return lambda: None

        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_change_event",
            track_state_change,
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_report_event",
            lambda *args, **kwargs: lambda: None,
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_time_interval",
            lambda *args, **kwargs: lambda: None,
        )
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
                "outdoor_temperature_entity": "sensor.outdoor",
                "weather_entity": "weather.local",
            }
        )
        hass = WeatherHass()

        assert await async_setup_entry(hass, entry) is True  # type: ignore[arg-type]
        runtime = entry.runtime_data.runtime
        assert runtime.outdoor_temperature_c == pytest.approx(20.0)
        assert runtime.outdoor_source == "override_sensor"
        assert runtime.outdoor_location_name == "Amherst"
        assert runtime.outdoor_humidity_percent == 55.0
        assert runtime.outdoor_weather == {
            "icon": "02d",
            "description": "partly cloudy",
        }
        assert runtime.forecast_healthy is True
        assert runtime.forecast_payload is not None
        assert runtime.forecast_payload["city"] == {
            "name": "Amherst",
            "country": "CA",
            "timezone": TEST_UTC_OFFSET,
        }
        assert runtime.forecast_payload["list"][0]["temp"] == {
            "day": 24.0,
            "min": 17.0,
            "max": 24.0,
        }
        assert len(hass.services.calls) == 1
        args, kwargs = hass.services.calls[0]
        assert args == ("weather", "get_forecasts", {"type": "daily"})
        assert kwargs == {
            "blocking": True,
            "target": {"entity_id": "weather.local"},
            "return_response": True,
        }
        assert len(state_change_callbacks) == 2
        state_change_callbacks[-1]()
        await asyncio.gather(*hass.created_tasks)
        assert len(hass.services.calls) == 2
        assert runtime.forecast_healthy is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_stalled_forecast_cannot_block_listener_start(monkeypatch: Any) -> None:
    async def scenario() -> None:
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.FORECAST_REQUEST_TIMEOUT_SECONDS",
            0.05,
        )
        listener_started = asyncio.Event()
        forecast_started = asyncio.Event()

        @dataclass
        class FakeState:
            state: str
            attributes: dict[str, Any]
            name: str
            last_reported: datetime

        now = datetime.now(UTC)

        class FakeStates:
            def get(self, entity_id: str) -> Any:
                return FakeState(
                    state="partlycloudy",
                    attributes={
                        "temperature": 12,
                        "temperature_unit": "°C",
                        "humidity": 70,
                        "supported_features": 1,
                    },
                    name="Amherst",
                    last_reported=now,
                )

        class FakeServices:
            async def async_call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                forecast_started.set()
                assert listener_started.is_set()
                await asyncio.Event().wait()
                return {}

        class SuccessfulConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                return None

        @dataclass
        class FakeConfig:
            time_zone: str = TEST_TIME_ZONE
            country: str = "CA"

        @dataclass
        class WeatherHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: SuccessfulConfigEntries = field(default_factory=SuccessfulConfigEntries)
            states: FakeStates = field(default_factory=FakeStates)
            services: FakeServices = field(default_factory=FakeServices)
            config: FakeConfig = field(default_factory=FakeConfig)

            def async_create_task(self, coro: Any, name: str) -> asyncio.Task[Any]:
                return asyncio.create_task(coro, name=name)

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        class FakeServer:
            def __init__(self, **kwargs: Any) -> None:
                self._runtime = kwargs["runtime"]

            async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
                return None

            async def async_start(self) -> None:
                listener_started.set()

            async def async_stop(self) -> None:
                await self._runtime.async_shutdown()

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_change_event",
            lambda *args, **kwargs: lambda: None,
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_report_event",
            lambda *args, **kwargs: lambda: None,
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_time_interval",
            lambda *args, **kwargs: lambda: None,
        )
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
                "weather_entity": "weather.local",
            }
        )

        assert await async_setup_entry(WeatherHass(), entry) is True  # type: ignore[arg-type]
        assert listener_started.is_set()
        assert forecast_started.is_set()
        assert entry.runtime_data.runtime.forecast_status == "source_timeout"
        assert entry.runtime_data.runtime.forecast_healthy is False
        await entry.runtime_data.runtime.async_shutdown()

    asyncio.run(scenario())


async def _forecast_source_updates_do_not_accumulate_refresh_tasks(monkeypatch: Any) -> None:
    release = asyncio.Event()
    calls = 0

    @dataclass
    class FakeState:
        state: str
        attributes: dict[str, Any]
        name: str
        last_reported: datetime

    now = datetime.now(UTC)
    payload = {
        "weather.local": {
            "forecast": [
                {
                    "datetime": now.date().isoformat(),
                    "temperature": 24,
                    "templow": 17,
                    "humidity": 70,
                    "condition": "partlycloudy",
                }
            ]
        }
    }

    class FakeStates:
        def get(self, entity_id: str) -> Any:
            return FakeState(
                state="partlycloudy",
                attributes={
                    "temperature": 12,
                    "temperature_unit": "°C",
                    "humidity": 70,
                    "supported_features": 1,
                },
                name="Amherst",
                last_reported=now,
            )

    class FakeServices:
        async def async_call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            if calls > 1:
                await release.wait()
            return payload

    class SuccessfulConfigEntries:
        async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
            return None

        async def async_unload_platforms(self, entry: Any, platforms: list[str]) -> bool:
            return True

    @dataclass
    class FakeConfig:
        time_zone: str = TEST_TIME_ZONE
        country: str = "CA"

    @dataclass
    class WeatherHass:
        bus: FakeBus = field(default_factory=FakeBus)
        config_entries: SuccessfulConfigEntries = field(default_factory=SuccessfulConfigEntries)
        states: FakeStates = field(default_factory=FakeStates)
        services: FakeServices = field(default_factory=FakeServices)
        config: FakeConfig = field(default_factory=FakeConfig)
        created_tasks: list[asyncio.Task[Any]] = field(default_factory=list)

        def async_create_task(self, coro: Any, name: str) -> asyncio.Task[Any]:
            task = asyncio.create_task(coro, name=name)
            self.created_tasks.append(task)
            return task

    class FakeStore:
        def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
            pass

        async def async_load(self, *, serial: str) -> dict[str, Any]:
            return {}

    class FakeServer:
        def __init__(self, **kwargs: Any) -> None:
            self._runtime = kwargs["runtime"]

        async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
            return None

        async def async_start(self) -> None:
            return None

        async def async_stop(self) -> None:
            await self._runtime.async_shutdown()

    monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
    monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
    state_change_callbacks: list[Any] = []

    def track_state_change(*args: Any, **kwargs: Any) -> Any:
        state_change_callbacks.append(args[2])
        return lambda: None

    monkeypatch.setattr(
        "custom_components.nuve_local.sources.async_track_state_change_event",
        track_state_change,
    )
    monkeypatch.setattr(
        "custom_components.nuve_local.sources.async_track_state_report_event",
        lambda *args, **kwargs: lambda: None,
    )
    monkeypatch.setattr(
        "custom_components.nuve_local.sources.async_track_time_interval",
        lambda *args, **kwargs: lambda: None,
    )
    entry = FakeEntry(
        data={
            "serial": "00-000-000000",
            "thermostat_ip": "192.0.2.23",
            "listen_host": "127.0.0.1",
            "listen_port": 18443,
            "weather_entity": "weather.local",
        }
    )
    hass = WeatherHass()
    assert await async_setup_entry(hass, entry) is True  # type: ignore[arg-type]
    assert calls == 1
    for _ in range(20):
        state_change_callbacks[-1]()
    assert len(hass.created_tasks) == 1
    release.set()
    await asyncio.gather(*hass.created_tasks)
    assert calls == 2
    forecast_refresh = entry.runtime_data.forecast_refresh
    assert forecast_refresh is not None
    assert await async_unload_entry(hass, entry) is True  # type: ignore[arg-type]
    await _run_unload_callbacks(entry)
    assert forecast_refresh._closed


def test_forecast_source_updates_do_not_accumulate_refresh_tasks(monkeypatch: Any) -> None:
    asyncio.run(_forecast_source_updates_do_not_accumulate_refresh_tasks(monkeypatch))


def test_platform_setup_failure_releases_forecast_subscriptions(monkeypatch: Any) -> None:
    async def scenario() -> None:
        released: list[str] = []

        @dataclass
        class FakeState:
            state: str
            attributes: dict[str, Any]
            name: str
            last_reported: datetime

        now = datetime.now(UTC)

        class FakeStates:
            def get(self, entity_id: str) -> Any:
                return FakeState(
                    state="unavailable",
                    attributes={},
                    name="Amherst",
                    last_reported=now,
                )

        class FakeServices:
            async def async_call(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
                raise AssertionError("unavailable weather must not be fetched")

        class FailingConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                raise RuntimeError("synthetic platform failure")

        @dataclass
        class FakeConfig:
            time_zone: str = TEST_TIME_ZONE
            country: str = "CA"

        @dataclass
        class FailingHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: FailingConfigEntries = field(default_factory=FailingConfigEntries)
            states: FakeStates = field(default_factory=FakeStates)
            services: FakeServices = field(default_factory=FakeServices)
            config: FakeConfig = field(default_factory=FakeConfig)

            def async_create_task(self, coro: Any, name: str) -> asyncio.Task[Any]:
                return asyncio.create_task(coro, name=name)

        class FakeStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                pass

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        class FakeServer:
            def __init__(self, **kwargs: Any) -> None:
                self._runtime = kwargs["runtime"]

            async def async_save_candidate(self, candidate: dict[str, Any]) -> None:
                return None

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                await self._runtime.async_shutdown()

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", FakeStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", FakeServer)
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_change_event",
            lambda *args, **kwargs: lambda: released.append("state"),
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_state_report_event",
            lambda *args, **kwargs: lambda: released.append("report"),
        )
        monkeypatch.setattr(
            "custom_components.nuve_local.sources.async_track_time_interval",
            lambda *args, **kwargs: lambda: released.append("interval"),
        )
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
                "weather_entity": "weather.local",
            }
        )

        with pytest.raises(RuntimeError, match="synthetic platform failure"):
            await async_setup_entry(FailingHass(), entry)  # type: ignore[arg-type]
        assert "state" in released
        assert "interval" in released
        assert entry.runtime_data.runtime._stopped is True

    asyncio.run(scenario())


def test_unload_without_runtime_data_is_a_noop() -> None:
    async def scenario() -> None:
        entry = FakeEntry(data={})
        assert await async_unload_entry(FakeHass(), entry) is True  # type: ignore[arg-type]

    asyncio.run(scenario())


def test_contractor_partial_config_and_single_outdoor_source_and_migration_version(
    monkeypatch: Any,
) -> None:
    from custom_components.nuve_local import (
        _async_load_contractor_logo,
        async_migrate_entry,
    )
    from custom_components.nuve_local.runtime import NuveRuntime

    async def scenario() -> None:
        # Partial contractor config (non-empty brand + empty phone) must not load logo
        partial_rt = NuveRuntime(serial="00-000-000000")
        partial = await _async_load_contractor_logo(
            FakeHass(),  # type: ignore[arg-type]
            {
                "contractor_brand": "Acme",
                "contractor_phone": "",
                "contractor_logo_path": "/ssl/logo.png",
            },
            partial_rt,
        )
        assert partial is None
        assert partial_rt.contractor_info_ready is False

        # Only outdoor_temperature_entity (no weather_entity) still starts OutdoorSourceCoordinator
        started: list[str] = []

        class RecordingServer:
            def __init__(self, *, runtime: Any, **kwargs: Any) -> None:
                self._runtime = runtime

            async def async_start(self) -> None:
                return None

            async def async_stop(self) -> None:
                await self._runtime.async_shutdown()

        class RecordingStore:
            def __init__(self, hass: Any, entry_id: str, *, serial: str) -> None:
                self.recovery_from_previous = False

            async def async_load(self, *, serial: str) -> dict[str, Any]:
                return {}

        def recording_register(
            hass: Any,
            runtime: Any,
            *,
            outdoor_entity_id: str | None = None,
            weather_entity_id: str | None = None,
        ) -> list[Any]:
            started.append(f"{outdoor_entity_id}:{weather_entity_id}")
            return [lambda: None]

        class OkConfigEntries:
            async def async_forward_entry_setups(self, entry: Any, platforms: list[str]) -> None:
                return None

            async def async_unload_platforms(self, entry: Any, platforms: list[str]) -> bool:
                return True

        @dataclass
        class OkHass:
            bus: FakeBus = field(default_factory=FakeBus)
            config_entries: OkConfigEntries = field(default_factory=OkConfigEntries)

        monkeypatch.setattr("custom_components.nuve_local.NuveBaselineStore", RecordingStore)
        monkeypatch.setattr("custom_components.nuve_local.NuveApiServer", RecordingServer)
        monkeypatch.setattr(
            "custom_components.nuve_local.register_outdoor_updates", recording_register
        )
        entry = FakeEntry(
            data={
                "serial": "00-000-000000",
                "thermostat_ip": "192.0.2.23",
                "listen_host": "127.0.0.1",
                "listen_port": 18443,
                "outdoor_temperature_entity": "sensor.outside",
            }
        )
        assert await async_setup_entry(OkHass(), entry) is True  # type: ignore[arg-type]
        assert started == ["sensor.outside:None"]
        await async_unload_entry(OkHass(), entry)  # type: ignore[arg-type]

        # Migration version 3 is a no-op returning True; version 4 fails closed
        @dataclass
        class VersionEntry:
            version: int
            data: dict[str, Any] = field(default_factory=dict)

        assert await async_migrate_entry(OkHass(), VersionEntry(version=3)) is True  # type: ignore[arg-type]
        assert await async_migrate_entry(OkHass(), VersionEntry(version=4)) is False  # type: ignore[arg-type]

    asyncio.run(scenario())
