"""Tests that diagnostics cannot disclose household or protocol secrets."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from custom_components.nuve_local.data import NuveRuntimeData
from custom_components.nuve_local.diagnostics import async_get_config_entry_diagnostics
from custom_components.nuve_local.models import NuveMode, NuveState
from custom_components.nuve_local.runtime import NuveRuntime
from tests.helpers import settings_upload


class FakeServer:
    is_running = False


@dataclass
class FakeEntry:
    runtime_data: Any = None
    data: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)


def test_diagnostics_use_an_allowlist_and_drop_raw_protocol_maps() -> None:
    async def scenario() -> None:
        secrets = {
            "serial": "PRIVATE-SERIAL",
            "thermostat_ip": "192.0.2.23",
            "listen_host": "192.0.2.10",
            "token_sha256": "a" * 64,
            "certificate": "/private/certificate.pem",
            "private_key": "/private/key.pem",
            "outdoor_temperature_entity": "sensor.private_outdoor",
            "weather_entity": "weather.private_forecast",
            "contractor_brand": "Private Contractor",
            "contractor_phone": "555-0199",
            "contractor_logo_path": "/config/private-logo.png",
            "bootstrap_technician_url": "https://private.invalid/technician",
            "trusted_proxy_ip": "192.0.2.1",
        }
        runtime = NuveRuntime(
            serial=secrets["serial"],
            state=NuveState(
                available=True,
                last_seen=datetime.now(UTC),
                current_temperature=21.0,
                mode=NuveMode.HEAT,
            ),
        )
        entry = FakeEntry(
            runtime_data=NuveRuntimeData(runtime=runtime, server=FakeServer()),  # type: ignore[arg-type]
            data={
                **secrets,
                "listen_port": 18443,
                "automatic_baseline_capture": True,
                "control_enabled": False,
            },
        )

        diagnostics = await async_get_config_entry_diagnostics(None, entry)  # type: ignore[arg-type]
        rendered = repr(diagnostics)
        for value in secrets.values():
            assert value not in rendered
        assert diagnostics["config"] == {
            "listen_port": 18443,
            "thermostat_https_port": None,
            "control_enabled": False,
            "automatic_baseline_capture": True,
            "bootstrap_firmware_version": None,
            "bootstrap_metadata_confirmed": None,
            "bootstrap_no_update_confirmed": None,
            "temp_correction_version": None,
        }
        assert diagnostics["deployment"] == {
            "profile": "reverse_proxy",
            "listener_running": False,
            "listener_port": 18443,
            "thermostat_https_port": None,
            "trusted_proxy_configured": True,
            "direct_certificate_configured": True,
            "pairing_window_open": False,
            "paired": False,
            "authenticated_contact_seen": True,
            "settings_baseline_ready": False,
            "auto_baseline_ready": False,
            "monitor_fresh": False,
            "control_activation_ready": False,
        }
        assert diagnostics["protocol"]["persistence_healthy"] is True
        assert diagnostics["protocol"]["persistence_recovered_from_previous"] is False
        assert diagnostics["protocol"]["active_repair_conditions"] == []
        assert diagnostics["protocol"]["canonical_response_safe"] is False
        assert diagnostics["protocol"]["canonical_response_block_reason"] == "not_paired"
        assert diagnostics["protocol"]["canonical_live_consistency_ready"] is False
        assert diagnostics["protocol"]["authoritative_control_monitor_seen"] is False
        assert diagnostics["event_trace"] == [
            {
                "timestamp": runtime.sanitized_event_trace[0]["timestamp"],
                "event": "control_block_reason",
                "family": None,
                "result": "control_disabled",
                "duration_ms": None,
            }
        ]

    asyncio.run(scenario())


def test_diagnostics_report_alert_and_startup_evidence_without_identity() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="PRIVATE-SERIAL")
        entry = FakeEntry(
            runtime_data=NuveRuntimeData(runtime=runtime, server=FakeServer()),  # type: ignore[arg-type]
            data={"serial": "PRIVATE-SERIAL", "token_sha256": "b" * 64},
        )
        empty = (await async_get_config_entry_diagnostics(None, entry))["protocol"]  # type: ignore[arg-type]
        assert empty["last_alert_type"] is None
        assert empty["last_alert_at"] is None
        assert empty["last_alert_id"] is None
        assert empty["alert_count"] == 0
        assert empty["last_startup_report_at"] is None
        assert empty["startup_report_count"] == 0
        assert empty["recovery_resync_required"] is False

        at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
        alert_id = runtime.async_record_alert(("temp_high", "fan_malfunction"), received_at=at)
        runtime.async_record_startup_report(received_at=at)
        runtime.recovery_resync_required = True
        diagnostics = await async_get_config_entry_diagnostics(None, entry)  # type: ignore[arg-type]
        protocol = diagnostics["protocol"]
        assert protocol["last_alert_type"] == "temp_high"
        assert protocol["last_alert_at"] == at.isoformat()
        assert protocol["last_alert_id"] == alert_id
        assert protocol["alert_count"] == 1
        assert protocol["last_startup_report_at"] == at.isoformat()
        assert protocol["startup_report_count"] == 1
        assert protocol["recovery_resync_required"] is True
        rendered = repr(diagnostics)
        assert "PRIVATE-SERIAL" not in rendered
        assert "b" * 64 not in rendered
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_diagnostics_tolerate_missing_runtime_data() -> None:
    async def scenario() -> None:
        entry = FakeEntry(
            data={
                "listen_port": 18443,
                "control_enabled": False,
            }
        )
        diagnostics = await async_get_config_entry_diagnostics(None, entry)  # type: ignore[arg-type]
        assert diagnostics["runtime_available"] is False
        assert diagnostics["deployment"]["listener_running"] is False
        assert diagnostics["deployment"]["paired"] is False
        assert diagnostics["deployment"]["control_activation_ready"] is False
        assert "state" not in diagnostics
        assert "protocol" not in diagnostics

    asyncio.run(scenario())


def test_diagnostics_certificate_and_firmware_match_flags() -> None:
    async def scenario() -> None:
        base_data = {
            "api_hostname": "devapi.nuvehvac.com",
            "thermostat_ip": "192.0.2.23",
            "serial": "00-000-000000",
            "listen_host": "192.0.2.10",
            "listen_port": 18443,
        }
        # Only cert (no private key) and only key (no cert) must both be False
        for partial in (
            {"certificate": "/config/nuve/fullchain.pem"},
            {"private_key": "/config/nuve/privkey.pem"},
        ):
            entry = FakeEntry(data={**base_data, **partial})
            diag = await async_get_config_entry_diagnostics(None, entry)  # type: ignore[arg-type]
            assert diag["deployment"]["direct_certificate_configured"] is False

        both = FakeEntry(
            data={
                **base_data,
                "certificate": "/config/nuve/fullchain.pem",
                "private_key": "/config/nuve/privkey.pem",
            }
        )
        diag_both = await async_get_config_entry_diagnostics(None, both)  # type: ignore[arg-type]
        assert diag_both["deployment"]["direct_certificate_configured"] is True

        # configured_firmware_matches_baseline distinguishes match vs mismatch
        rt = NuveRuntime(serial="00-000-000000", bootstrap_firmware_version="1.5.8")
        upload = settings_upload("00-000-000000")
        upload["firmware"]["firmware-version"] = "1.5.8"
        rt.settings_snapshot = upload
        matched_entry = FakeEntry(
            data=base_data,
            runtime_data=NuveRuntimeData(runtime=rt, server=FakeServer()),  # type: ignore[arg-type]
        )
        diag_match = await async_get_config_entry_diagnostics(None, matched_entry)  # type: ignore[arg-type]
        assert diag_match["protocol"]["configured_firmware_matches_baseline"] is True

        rt.bootstrap_firmware_version = "1.5.7.4"
        diag_mismatch = await async_get_config_entry_diagnostics(None, matched_entry)  # type: ignore[arg-type]
        assert diag_mismatch["protocol"]["configured_firmware_matches_baseline"] is False

    asyncio.run(scenario())


def test_diagnostics_report_forecast_source_and_per_date_provenance() -> None:
    async def scenario() -> None:
        runtime = NuveRuntime(serial="PRIVATE-SERIAL")
        entry = FakeEntry(
            runtime_data=NuveRuntimeData(runtime=runtime, server=FakeServer()),  # type: ignore[arg-type]
            data={"serial": "PRIVATE-SERIAL", "token_sha256": "c" * 64},
        )
        before = (await async_get_config_entry_diagnostics(None, entry))["protocol"]  # type: ignore[arg-type]
        assert before["forecast_source_type"] is None
        assert before["forecast_row_count"] == 0
        assert before["forecast_rows"] == []

        provenance = [
            {
                "date": "2026-12-14",
                "low_source": "forecast_day",
                "high_source": "forecast_night",
                "single_bound": False,
            }
        ]
        runtime.async_set_forecast(
            {
                "city": {"name": "Private Town", "country": "CA", "timezone": -14400},
                "list": [{"dt": 1, "temp": {"day": 11.0, "min": 10.0, "max": 11.0}}],
            },
            status="ok",
            source_type="daily",
            provenance=provenance,
        )
        diagnostics = await async_get_config_entry_diagnostics(None, entry)  # type: ignore[arg-type]
        protocol = diagnostics["protocol"]
        assert protocol["forecast_source_type"] == "daily"
        assert protocol["forecast_row_count"] == 1
        assert protocol["forecast_rows"] == provenance
        # The forecast's location is not part of diagnostics.
        assert "Private Town" not in repr(diagnostics)
        protocol["forecast_rows"][0]["date"] = "changed"
        assert runtime.forecast_provenance == provenance

    asyncio.run(scenario())
