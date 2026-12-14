"""End-to-end request-gate tests for the local Nuve HTTP application."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import struct
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import custom_components.nuve_local.server as server_module
from custom_components.nuve_local.auth import token_sha256
from custom_components.nuve_local.commissioning import new_pairing_deadline
from custom_components.nuve_local.const import (
    CONF_API_HOSTNAME,
    CONF_DEPLOYMENT_PROFILE,
    CONF_LISTEN_HOST,
    CONF_LISTEN_PORT,
    CONF_PAIRING_DEADLINE,
    CONF_SERIAL,
    CONF_THERMOSTAT_HTTPS_PORT,
    CONF_THERMOSTAT_IP,
    CONF_TOKEN_SHA256,
    CONF_TRUSTED_PROXY_IP,
    DEPLOYMENT_PROFILE_DIRECT_TLS,
    DEPLOYMENT_PROFILE_REVERSE_PROXY,
    MAX_ALERT_TYPE_LENGTH,
    MAX_ALERTS_PER_PUSH,
    MAX_REQUEST_SIZE,
    MAX_UNKNOWN_ENDPOINT_KEYS,
    UNKNOWN_ENDPOINT_OVERFLOW_PATH,
)
from custom_components.nuve_local.contractor import contractor_logo_signature
from custom_components.nuve_local.errors import (
    CommandOutcomeUncertainError,
    ControlNotReadyError,
    RuntimeStoppedError,
)
from custom_components.nuve_local.models import NuveMode, NuveState, NuveSystemType
from custom_components.nuve_local.runtime import NuveRuntime
from custom_components.nuve_local.server import NuveApiServer
from custom_components.nuve_local.storage import _build_storage_envelope, validate_stored_baselines
from tests.helpers import (
    accept_auto_mode_snapshot,
    accept_settings_snapshot,
    settings_upload,
    system_settings,
)

# America/Puerto_Rico keeps UTC-4 all year, so the expected offset is a constant
# and these tests do not depend on the date they run (Halifax failed every winter).
TEST_TIME_ZONE = "America/Puerto_Rico"
TEST_UTC_OFFSET = -4 * 3600

SERIAL = "00-000-000000"
TOKEN = "a" * 64
HEADERS = {"Host": "devapi.nuvehvac.com", "Authorization": f"Bearer {TOKEN}"}


def _varint(value: int) -> bytes:
    encoded = bytearray()
    while value >= 0x80:
        encoded.append((value & 0x7F) | 0x80)
        value >>= 7
    encoded.append(value)
    return bytes(encoded)


def _bytes_field(number: int, value: bytes) -> bytes:
    return _varint((number << 3) | 2) + _varint(len(value)) + value


def _fixed32_field(number: int, value: float) -> bytes:
    return _varint((number << 3) | 5) + struct.pack("<f", value)


def _varint_field(number: int, value: int) -> bytes:
    return _varint(number << 3) + _varint(value)


def _monitor_payload(*, timestamp: datetime | None = None, full: bool = False) -> bytes:
    timestamp = timestamp or datetime.now(UTC)
    timestamp = _bytes_field(1, _varint(1 << 3) + _varint(int(timestamp.timestamp())))
    record = timestamp + _fixed32_field(4, 21.0)
    if full:
        record += b"".join(
            (
                _fixed32_field(2, 21.5),
                _fixed32_field(3, 40.0),
                _fixed32_field(5, 42.5),
                _varint_field(13, 1),
                _varint_field(14, 2),
                _varint_field(15, 2),
                _fixed32_field(17, 19.0),
                _fixed32_field(18, 23.0),
                _varint_field(19, 9),
            )
        )
    return _bytes_field(1, record)


def _event_payload(*, target: bytes = b"home") -> bytes:
    timestamp = _bytes_field(1, _varint_field(1, int(datetime.now(UTC).timestamp())))
    event = timestamp + _varint_field(2, 1) + _bytes_field(3, target)
    return _bytes_field(1, event)


def _settings_upload() -> dict[str, object]:
    return settings_upload(SERIAL)


class FakeConfigEntries:
    """Only the config-entry mutation used for token pairing."""

    def async_update_entry(
        self,
        entry: FakeEntry,
        *,
        data: dict[str, Any],
        options: dict[str, Any] | None = None,
    ) -> None:
        entry.data = data
        if options is not None:
            entry.options = options


@dataclass
class FakeConfig:
    time_zone: str = TEST_TIME_ZONE


@dataclass
class FakeBus:
    """Record fired Home Assistant bus events."""

    events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def async_fire(self, event_type: str, event_data: dict[str, Any] | None = None) -> None:
        self.events.append((event_type, dict(event_data or {})))


@dataclass
class FakeHass:
    config_entries: FakeConfigEntries = field(default_factory=FakeConfigEntries)
    config: FakeConfig = field(default_factory=FakeConfig)
    bus: FakeBus = field(default_factory=FakeBus)
    executor_jobs: int = 0

    async def async_add_executor_job(self, target: Any, *args: Any) -> Any:
        self.executor_jobs += 1
        return target(*args)


@dataclass
class FakeEntry:
    data: dict[str, Any] = field(default_factory=dict)
    options: dict[str, Any] = field(default_factory=dict)
    entry_id: str = "test-entry"


@dataclass
class FakeBaselineStore:
    saved: list[dict[str, Any]] = field(default_factory=list)

    async def async_save(self, data: dict[str, Any]) -> None:
        self.saved.append(data)


@dataclass
class FailingBaselineStore:
    """A persistence boundary that never acknowledges a write."""

    async def async_save(self, data: dict[str, Any]) -> None:
        raise OSError("synthetic persistence failure")


@dataclass
class CancelledBaselineStore:
    """A persistence task that is cancelled internally before durable commit."""

    async def async_save(self, data: dict[str, Any]) -> None:
        raise asyncio.CancelledError


@dataclass
class FinalBoundaryFailingStore:
    """Persist write-ahead state but fail the post-send delivery boundary."""

    saved: list[dict[str, Any]] = field(default_factory=list)

    async def async_save(self, data: dict[str, Any]) -> None:
        uncertainty = data.get("uncertain_command")
        if isinstance(uncertainty, dict) and uncertainty.get("delivered_at") is not None:
            raise OSError("synthetic final-boundary persistence failure")
        self.saved.append(data)


@dataclass
class StalledFinalBoundaryStore:
    """Persist write-ahead state, then stall the post-send delivery boundary."""

    saved: list[dict[str, Any]] = field(default_factory=list)
    release: asyncio.Event | None = None
    stalled: bool = False

    async def async_save(self, data: dict[str, Any]) -> None:
        uncertainty = data.get("uncertain_command")
        if (
            self.release is not None
            and isinstance(uncertainty, dict)
            and uncertainty.get("delivered_at") is not None
        ):
            self.stalled = True
            await self.release.wait()
        self.saved.append(data)


@dataclass
class ValidatingBaselineStore:
    """Exercise the same envelope and validation boundary as the HA Store."""

    saved: list[dict[str, Any]] = field(default_factory=list)
    previous: dict[str, Any] | None = None

    async def async_save(self, data: dict[str, Any]) -> None:
        envelope = _build_storage_envelope(
            data,
            serial=SERIAL,
            previous=self.previous,
            saved_at=datetime.now(UTC),
        )
        validate_stored_baselines(envelope, serial=SERIAL)
        self.saved.append(data)
        self.previous = envelope


def _server(
    *,
    thermostat_ip: str = "127.0.0.1",
    trusted_proxy_ip: str | None = None,
    api_hostname: str = "devapi.nuvehvac.com",
    baseline_store: Any = None,
    contractor_logo_bytes: bytes | None = None,
    contractor_url: str | None = None,
    listen_port: int = 18443,
    thermostat_https_port: int | None = 18443,
    deployment_profile: str | None = None,
) -> tuple[NuveApiServer, NuveRuntime, FakeEntry]:
    entry = FakeEntry()
    runtime = NuveRuntime(
        serial=SERIAL,
        bootstrap_firmware_version="1.5.7.4",
        bootstrap_technician_url="https://contractor.invalid/preserved",
        bootstrap_metadata_confirmed=True,
        bootstrap_no_update_confirmed=True,
        temp_correction_version=1,
        contractor_url=contractor_url,
    )
    if baseline_store is None:
        baseline_store = FakeBaselineStore()
    config = {
        CONF_API_HOSTNAME: api_hostname,
        CONF_THERMOSTAT_IP: thermostat_ip,
        CONF_SERIAL: SERIAL,
        CONF_LISTEN_HOST: "127.0.0.1",
        CONF_LISTEN_PORT: listen_port,
        CONF_PAIRING_DEADLINE: new_pairing_deadline(),
    }
    if thermostat_https_port is not None:
        config[CONF_THERMOSTAT_HTTPS_PORT] = thermostat_https_port
    if deployment_profile is not None:
        config[CONF_DEPLOYMENT_PROFILE] = deployment_profile
    if trusted_proxy_ip is not None:
        config[CONF_TRUSTED_PROXY_IP] = trusted_proxy_ip
    if contractor_logo_bytes is not None:
        config["contractor_brand"] = "Synthetic HVAC"
        config["contractor_phone"] = "555-0100"
        runtime.contractor_info_ready = True
    server = NuveApiServer(
        hass=FakeHass(),
        entry=entry,
        runtime=runtime,
        config=config,  # type: ignore[arg-type]
        baseline_store=baseline_store,  # type: ignore[arg-type]
        contractor_logo_bytes=contractor_logo_bytes,
    )
    return server, runtime, entry


def test_configured_api_hostname_is_exactly_allowlisted() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server(api_hostname="nuve-local.example.net")
        async with TestClient(TestServer(server._create_app())) as client:
            accepted = await client.get("/", headers={"Host": "NUVE-LOCAL.EXAMPLE.NET"})
            assert accepted.status == 200

            unconfigured = await client.get("/", headers={"Host": "other.example.net"})
            assert unconfigured.status == 400

            vendor_host = await client.get("/", headers={"Host": "devapi.nuvehvac.com"})
            assert vendor_host.status == 400

            suffix_attack = await client.get(
                "/", headers={"Host": "nuve-local.example.net.attacker.invalid"}
            )
            assert suffix_attack.status == 400
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_contractor_metadata_uses_stock_download_contract() -> None:
    async def scenario() -> None:
        logo = b"synthetic validated png bytes"
        server, runtime, entry = _server(
            api_hostname="nuve-local.example.net",
            contractor_logo_bytes=logo,
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        signature = contractor_logo_signature(
            token_fingerprint=entry.data[CONF_TOKEN_SHA256], serial=SERIAL
        )

        async with TestClient(TestServer(server._create_app())) as client:
            metadata = await client.get(
                f"/api/sync/getContractorInfo?sn={SERIAL}",
                headers={**HEADERS, "Host": "nuve-local.example.net"},
            )
            assert metadata.status == 200
            assert await metadata.json() == {
                "success": True,
                "status": "ok",
                "data": {
                    "brand": "Synthetic HVAC",
                    "phone": "555-0100",
                    "logo": (
                        f"https://nuve-local.example.net:18443/api/contractor-logo?"
                        f"sn={SERIAL}&sig={signature}"
                    ),
                },
            }

            image = await client.get(
                f"/api/contractor-logo?sn={SERIAL}&sig={signature}",
                headers={"Host": "nuve-local.example.net"},
            )
            assert image.status == 200
            assert image.content_type == "image/png"
            assert image.headers["Cache-Control"] == "no-store"
            assert await image.read() == logo

            missing_signature = await client.get(
                f"/api/contractor-logo?sn={SERIAL}",
                headers={"Host": "nuve-local.example.net"},
            )
            assert missing_signature.status == 401

            wrong_signature = await client.get(
                f"/api/contractor-logo?sn={SERIAL}&sig={'0' * 64}",
                headers={"Host": "nuve-local.example.net"},
            )
            assert wrong_signature.status == 401
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_contractor_logo_url_uses_thermostat_facing_port() -> None:
    async def scenario() -> None:
        logo = b"synthetic validated png bytes"
        proxy, runtime, entry = _server(
            api_hostname="nuve-local.example.net",
            contractor_logo_bytes=logo,
            listen_port=8080,
            thermostat_https_port=443,
            deployment_profile=DEPLOYMENT_PROFILE_REVERSE_PROXY,
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        signature = contractor_logo_signature(
            token_fingerprint=entry.data[CONF_TOKEN_SHA256], serial=SERIAL
        )
        async with TestClient(TestServer(proxy._create_app())) as client:
            metadata = await client.get(
                f"/api/sync/getContractorInfo?sn={SERIAL}",
                headers={**HEADERS, "Host": "nuve-local.example.net"},
            )
            assert (await metadata.json())["data"]["logo"] == (
                f"https://nuve-local.example.net/api/contractor-logo?sn={SERIAL}&sig={signature}"
            )
        await runtime.async_shutdown()

        direct, runtime, entry = _server(
            api_hostname="nuve-local.example.net",
            contractor_logo_bytes=logo,
            listen_port=18443,
            thermostat_https_port=None,
            deployment_profile=DEPLOYMENT_PROFILE_DIRECT_TLS,
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        signature = contractor_logo_signature(
            token_fingerprint=entry.data[CONF_TOKEN_SHA256], serial=SERIAL
        )
        async with TestClient(TestServer(direct._create_app())) as client:
            metadata = await client.get(
                f"/api/sync/getContractorInfo?sn={SERIAL}",
                headers={**HEADERS, "Host": "nuve-local.example.net"},
            )
            assert (await metadata.json())["data"]["logo"] == (
                f"https://nuve-local.example.net:18443/api/contractor-logo?"
                f"sn={SERIAL}&sig={signature}"
            )
        await runtime.async_shutdown()

        guessing, runtime, entry = _server(
            api_hostname="nuve-local.example.net",
            contractor_logo_bytes=logo,
            listen_port=8080,
            thermostat_https_port=None,
            deployment_profile=DEPLOYMENT_PROFILE_REVERSE_PROXY,
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        async with TestClient(TestServer(guessing._create_app())) as client:
            metadata = await client.get(
                f"/api/sync/getContractorInfo?sn={SERIAL}",
                headers={**HEADERS, "Host": "nuve-local.example.net"},
            )
            assert metadata.status == 404
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_request_gate_and_monitor_upload() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            wrong_host = await client.get("/", headers={"Host": "example.invalid"})
            assert wrong_host.status == 400

            wrong_serial = await client.get("/api/sync/getSettings?sn=wrong", headers=HEADERS)
            assert wrong_serial.status == 404

            invalid_token = await client.get(
                f"/api/sync/getSettings?sn={SERIAL}",
                headers={"Host": "devapi.nuvehvac.com", "Authorization": "Bearer bad"},
            )
            assert invalid_token.status == 401

            unsupported = await client.get(
                f"/api/not-real?sn={SERIAL}",
                headers=HEADERS,
            )
            assert unsupported.status == 404
            assert CONF_TOKEN_SHA256 not in entry.data
            assert runtime.state.available is False

            malformed = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=b"not protobuf",
            )
            assert malformed.status == 400
            assert CONF_TOKEN_SHA256 not in entry.data
            assert runtime.state.available is False

            accepted = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(),
            )
            assert accepted.status == 200
            assert runtime.state.current_temperature == 21.0
            assert runtime.state.available is True
            assert CONF_TOKEN_SHA256 in entry.data
            assert TOKEN not in repr(entry.data)

            wrong_paired_token = await client.get(
                f"/api/sync/getSettings?sn={SERIAL}",
                headers={
                    "Host": "devapi.nuvehvac.com",
                    "Authorization": f"Bearer {'b' * 64}",
                },
            )
            assert wrong_paired_token.status == 401
            await runtime.async_shutdown()

        wrong_source_server, _, _ = _server(thermostat_ip="192.0.2.23")
        async with TestClient(TestServer(wrong_source_server._create_app())) as client:
            wrong_source = await client.get("/", headers={"Host": "devapi.nuvehvac.com"})
            assert wrong_source.status == 403

    asyncio.run(scenario())


def test_closed_pairing_window_rejects_unknown_token_without_mutation() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        server._config.pop(CONF_PAIRING_DEADLINE)

        async with TestClient(TestServer(server._create_app())) as client:
            rejected = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(),
            )
            rejected_text = await rejected.text()

        assert rejected.status == 401
        assert rejected_text == "pairing window is closed"
        assert CONF_TOKEN_SHA256 not in entry.data
        assert runtime.paired is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_authenticated_http_error_paths_fail_without_pairing_or_mutation() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        async with TestClient(TestServer(server._create_app())) as client:
            invalid_json = await client.post(
                f"/api/device/current-sensors?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/json"},
                data=b"{",
            )
            assert invalid_json.status == 400
            assert await invalid_json.text() == "invalid JSON"

            non_object = await client.post(
                f"/api/device/current-sensors?sn={SERIAL}",
                headers=HEADERS,
                json=[],
            )
            assert non_object.status == 400
            assert await non_object.text() == "JSON body must be an object"

            for invalid in ({"manual_off": 1}, {"manual_off": 0}, {}, {"manual_off": True, "x": 1}):
                wifi_off = await client.post(
                    f"/api/device/wifi-off?sn={SERIAL}",
                    headers=HEADERS,
                    json=invalid,
                )
                assert wifi_off.status == 400

            report = await client.post(
                f"/api/monitor/report?sn={SERIAL}",
                headers=HEADERS,
                json={},
            )
            assert report.status == 400

            partial_without_baseline = await client.post(
                f"/api/device/settings?sn={SERIAL}",
                headers=HEADERS,
                json=_settings_upload()["settings"],
            )
            assert partial_without_baseline.status == 409

        assert runtime.has_settings_baseline is False
        assert runtime.state.current_temperature is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_private_client_identity_endpoint_remains_quietly_unsupported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server, runtime, _entry = _server()
        caplog.set_level(logging.DEBUG, logger="custom_components.nuve_local.server")
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.get(f"/api/sync/client?sn={SERIAL}", headers=HEADERS)
            assert response.status == 404
        await runtime.async_shutdown()

    asyncio.run(scenario())

    matching = [
        record for record in caplog.records if "client-identity endpoint" in record.getMessage()
    ]
    assert len(matching) == 1
    assert matching[0].levelno == logging.DEBUG


def test_perftest_schedule_endpoint_remains_quietly_unsupported(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server, runtime, _entry = _server()
        caplog.set_level(logging.DEBUG, logger="custom_components.nuve_local.server")
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.get(
                f"/api/sync/perftest/schedule?sn={SERIAL}",
                headers=HEADERS,
            )
            assert response.status == 404
        await runtime.async_shutdown()

    asyncio.run(scenario())

    server_records = [
        record for record in caplog.records if record.name == "custom_components.nuve_local.server"
    ]
    assert not [record for record in server_records if record.levelno >= logging.WARNING]
    matching = [
        record
        for record in server_records
        if "performance-test schedule endpoint" in record.getMessage()
    ]
    assert len(matching) == 1
    assert matching[0].levelno == logging.DEBUG


def test_first_full_settings_upload_logs_at_info(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server, runtime, _entry = _server()
        caplog.set_level(logging.INFO, logger="custom_components.nuve_local.server")
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=_settings_upload(),
            )
            assert response.status == 200
        await runtime.async_shutdown()

    asyncio.run(scenario())

    server_records = [
        record for record in caplog.records if record.name == "custom_components.nuve_local.server"
    ]
    assert not [record for record in server_records if record.levelno >= logging.WARNING]
    matching = [
        record
        for record in server_records
        if "Received authenticated Nuve full settings upload" in record.getMessage()
    ]
    assert len(matching) == 1
    assert matching[0].levelno == logging.INFO


def test_monitor_event_upload_is_validated_and_discarded() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            malformed = await client.post(
                f"/api/monitor/event?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_event_payload(target=b"\xff"),
            )
            assert malformed.status == 400
            assert CONF_TOKEN_SHA256 not in entry.data

            accepted = await client.post(
                f"/api/monitor/event?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_event_payload(target=b"private-ui-target"),
            )
            assert accepted.status == 200
            assert await accepted.json() == {
                "success": True,
                "status": "ok",
                "data": {},
            }
            assert CONF_TOKEN_SHA256 in entry.data
            assert runtime.state.records_received == 0
            assert runtime.state.current_temperature is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_recovery_image_report_acknowledges_any_body_and_discards_it(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        hass = cast(FakeHass, server._hass)
        caplog.set_level(logging.DEBUG, logger="custom_components.nuve_local.server")
        payload = {
            "files": [
                {
                    "Name": "boot.gz",
                    "CheckSum": "deadbeef" * 4,
                    "CurrentFileSize": 10800310,
                }
            ]
        }
        async with TestClient(TestServer(server._create_app())) as client:
            missing_sn = await client.post(
                "/api/device/recovery-image",
                headers=HEADERS,
                json=payload,
            )
            assert missing_sn.status == 404
            no_token = await client.post(
                f"/api/device/recovery-image?sn={SERIAL}",
                headers={"Host": "devapi.nuvehvac.com"},
                data=b"\x00corrupt",
            )
            assert no_token.status == 401
            assert CONF_TOKEN_SHA256 not in entry.data
            assert runtime.startup_report_count == 0
            assert hass.bus.events == []

            # A corrupt /mnt/recovery/filesInfo.json is sent as-is. Rejecting any
            # body would restart the firmware's uncapped 10 s retry loop.
            bodies: list[bytes] = [
                b"\x00\xff{corrupt recovery\nfile",
                b"",
                b"[1, 2]",
                b'{"files": "boot.gz"}',
                json.dumps(payload).encode(),
            ]
            for body in bodies:
                acknowledged = await client.post(
                    f"/api/device/recovery-image?sn={SERIAL}",
                    headers={**HEADERS, "Content-Type": "application/json"},
                    data=body,
                )
                assert acknowledged.status == 200
                assert await acknowledged.json() == {
                    "success": True,
                    "status": "ok",
                    "data": {},
                }
            assert CONF_TOKEN_SHA256 in entry.data
            assert runtime.has_settings_baseline is False
            assert runtime.state.records_received == 0
            assert runtime.state.current_temperature is None
            assert runtime.endpoint_counts["POST /api/device/recovery-image"] == 7
            assert runtime.startup_report_count == len(bodies)
            assert runtime.last_startup_report_at is not None
            events = hass.bus.events
            assert [kind for kind, _ in events] == ["nuve_local_thermostat_startup"] * len(bodies)
            assert [data["count"] for _, data in events] == list(range(1, len(bodies) + 1))
            assert set(events[-1][1]) == {"entry_id", "received_at", "count"}
            assert events[-1][1]["entry_id"] == entry.entry_id
            assert datetime.fromisoformat(events[-1][1]["received_at"]) == (
                runtime.last_startup_report_at
            )
            assert SERIAL not in repr(events)
            assert TOKEN not in repr(events)
            assert "boot.gz" not in repr(events)
        await runtime.async_shutdown()

    asyncio.run(scenario())

    server_records = [
        record for record in caplog.records if record.name == "custom_components.nuve_local.server"
    ]
    assert not [record for record in server_records if record.levelno >= logging.WARNING]
    matching = [
        record for record in server_records if "recovery-image report" in record.getMessage()
    ]
    assert len(matching) == 5
    assert all(record.levelno == logging.DEBUG for record in matching)
    assert "boot.gz" not in caplog.text
    assert "deadbeef" not in caplog.text
    assert "10800310" not in caplog.text
    assert "corrupt" not in caplog.text


def test_recovery_image_rejects_an_oversized_body_without_recording_it() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        async with TestClient(TestServer(server._create_app())) as client:
            oversized = await client.post(
                f"/api/device/recovery-image?sn={SERIAL}",
                headers=HEADERS,
                data=b"x" * (MAX_REQUEST_SIZE + 1),
            )
            assert oversized.status == 413
        assert runtime.startup_report_count == 0
        assert cast(FakeHass, server._hass).bus.events == []
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_forwarded_source_is_trusted_only_from_one_exact_proxy() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server(thermostat_ip="192.0.2.23", trusted_proxy_ip="127.0.0.1")
        async with TestClient(TestServer(server._create_app())) as client:
            accepted = await client.get(
                "/",
                headers={**HEADERS, "X-Forwarded-For": "192.0.2.23"},
            )
            assert accepted.status == 200

            for forwarded in (None, "192.0.2.24", "192.0.2.23, 198.51.100.1"):
                headers = dict(HEADERS)
                if forwarded is not None:
                    headers["X-Forwarded-For"] = forwarded
                rejected = await client.get("/", headers=headers)
                assert rejected.status == 403
        await runtime.async_shutdown()

        untrusted, untrusted_runtime, _ = _server(
            thermostat_ip="192.0.2.23", trusted_proxy_ip="192.0.2.10"
        )
        async with TestClient(TestServer(untrusted._create_app())) as client:
            spoofed = await client.get(
                "/",
                headers={**HEADERS, "X-Forwarded-For": "192.0.2.23"},
            )
            assert spoofed.status == 403
        await untrusted_runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_settings_upload_pairs_without_query_and_drives_exact_echo() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server(contractor_url="https://contractor.example")
        async with TestClient(TestServer(server._create_app())) as client:
            wrong_body = _settings_upload()
            wrong_body["sn"] = "wrong"
            rejected = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=wrong_body,
            )
            assert rejected.status == 400
            assert CONF_TOKEN_SHA256 not in entry.data

            accepted = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=_settings_upload(),
            )
            assert accepted.status == 200
            ack = await accepted.json()
            assert ack["success"] is True
            assert ack["status"] == "ok"
            revision = ack["data"]["setting"]["last_update"]
            assert CONF_TOKEN_SHA256 in entry.data
            assert runtime.has_settings_baseline

            monitor = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(
                    timestamp=datetime.now(UTC) + timedelta(seconds=1), full=True
                ),
            )
            assert monitor.status == 200

            polled = await client.get(
                f"/api/sync/getSettings?sn={SERIAL}",
                headers=HEADERS,
            )
            body = await polled.json()
            assert body["success"] is True
            body = body["data"]
            assert body["sn"] == SERIAL
            assert body["setting"]["last_update"] == revision
            assert body["temp"] == 21.5
            assert body["qr_url"] == "https://contractor.example"
            assert "zip" not in body["setting"]
            assert body["setting"]["command"] == "push_live_data"
            await runtime.async_shutdown()

    asyncio.run(scenario())


def test_restored_baseline_uses_two_http_polls_to_force_fresh_full_monitor() -> None:
    async def scenario() -> None:
        source = NuveRuntime(serial=SERIAL)
        now = datetime.now(UTC)
        accept_settings_snapshot(source, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            source,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        persisted = source.persistent_baselines()
        await source.async_shutdown()

        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        runtime.async_restore_persistent_baselines(persisted)

        async with TestClient(TestServer(server._create_app())) as client:
            reset_response = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            reset = (await reset_response.json())["data"]
            assert reset_response.status == 200
            assert reset["hold_period"] == {}
            assert set(reset["setting"]) == {"last_update"}

            reset_auto_response = await client.get(
                f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS
            )
            reset_auto = (await reset_auto_response.json())["data"]
            assert reset_auto_response.status == 200
            assert reset_auto == {
                "last_update": runtime.auto_mode_revision,
                "auto_temp_low": {},
                "auto_temp_high": {},
            }

            wake_response = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            wake = (await wake_response.json())["data"]
            assert wake_response.status == 200
            assert wake["hold_period"] == {}
            assert wake["setting"]["command"] == "push_live_data"
            assert wake["setting"]["command_time"] > wake["setting"]["last_update"]

            wake_auto_response = await client.get(
                f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS
            )
            wake_auto = (await wake_auto_response.json())["data"]
            assert wake_auto_response.status == 200
            assert wake_auto == reset_auto

            forbidden = {"temp", "mode_id", "fan", "system", "schedule", "schedule2"}
            assert not forbidden.intersection(reset)
            assert not forbidden.intersection(wake)
            assert runtime.authoritative_control_monitor_seen is False

            full = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(
                    timestamp=datetime.now(UTC) + timedelta(seconds=1), full=True
                ),
            )
            assert full.status == 200
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.canonical_live_consistency_ready is True

            canonical = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            assert (await canonical.json())["data"]["temp"] == 21.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_current_sensor_ack_uses_firmware_reply_types() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(
                f"/api/device/current-sensors?sn={SERIAL}",
                headers=HEADERS,
                json={
                    "current_humidity": "61.9688",
                    "current_temp": 23,
                    "co2_id": 1,
                },
            )
            assert response.status == 200
            assert (await response.json())["data"] == {
                "current_humidity": "61.9688",
                "current_temp": "23",
                "co2_id": 1,
            }
            assert runtime.state.current_temperature == 23.0
            assert runtime.current_temperature_source == "current_sensors"
            assert runtime.current_temperature_observed_at is not None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_command_delivery_journals_then_confirms() -> None:
    async def scenario() -> None:
        store = FakeBaselineStore()
        server, runtime, entry = _server(baseline_store=store)
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            baseline = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            assert baseline.status == 200
            assert (await baseline.json())["data"]["temp"] == 21.5

            command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
            await asyncio.sleep(0)
            delivered = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            body = await delivered.json()
            assert delivered.status == 200
            assert body["success"] is True
            body = body["data"]
            assert body["temp"] == 22.0
            assert store.saved[-1]["uncertain_command"]["delivered_at"] is not None
            assert runtime.uncertain_command is not None
            assert runtime.uncertain_command.revision == body["setting"]["last_update"]

            # Production 30 s skew: the delivery-second monitor record arrives
            # first and the firmware's coherent full upload completes the proof.
            await asyncio.sleep(0.002)
            confirmed_at = datetime.now(UTC)
            await runtime.async_process_monitor_state(
                NuveState(
                    available=True,
                    last_seen=confirmed_at,
                    sample_time=confirmed_at,
                    target_temperature=22.0,
                    records_received=1,
                )
            )
            assert not command.done()
            echo = _settings_upload()
            echo["temp"] = 22.0
            uploaded = await client.post("/api/sync/update", headers=HEADERS, json=echo)
            assert uploaded.status == 200
            await command
            assert runtime.uncertain_command is None
            assert "uncertain_command" not in store.saved[-1]
            assert runtime.live_data_command_time == body["setting"]["last_update"]
            assert store.saved[-1]["live_data_command_time"] == body["setting"]["last_update"]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_fan_command_confirms_only_after_persisted_full_upload() -> None:
    async def scenario() -> None:
        store = ValidatingBaselineStore()
        server, runtime, entry = _server(baseline_store=store)
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True
        desired_fan = {"mode": 1, "workingPerHour": 40}

        async with TestClient(TestServer(server._create_app())) as client:
            await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            command = asyncio.create_task(
                runtime.async_request_settings_change({"fan": desired_fan})
            )
            await asyncio.sleep(0)
            delivered = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            body = (await delivered.json())["data"]
            assert body["fan"] == desired_fan
            assert body["hold_period"] == ""
            assert runtime.uncertain_command is not None
            assert not command.done()

            await asyncio.sleep(0.002)
            upload = _settings_upload()
            upload["fan"] = desired_fan
            confirmed = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=upload,
            )
            assert confirmed.status == 200
            await command
            assert runtime.uncertain_command is None
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.can_enable_control is True
            assert "uncertain_command" not in store.saved[-1]
            assert store.saved[-1]["settings"]["fan"] == desired_fan
            assert store.saved[-1]["settings"]["hold_period"] == ""
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_active_schedule_poll_is_nonapplying_and_blocks_settings() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=2,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            first_poll = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            second_poll = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            first_body = (await first_poll.json())["data"]
            second_body = (await second_poll.json())["data"]
            assert first_body == second_body
            assert first_body["hold"] is False
            assert first_body["hold_period"] == {}
            assert first_body["setting"]["command"] == "push_live_data"
            assert not {
                "temp",
                "mode_id",
                "fan",
                "system",
                "schedule",
                "schedule2",
            }.intersection(first_body)

            with pytest.raises(ControlNotReadyError):
                await runtime.async_request_settings_change(
                    {"fan": {"mode": 1, "workingPerHour": 40}}
                )
            assert runtime._pending_command is None
            assert runtime.uncertain_command is None

            with pytest.raises(ControlNotReadyError):
                await runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
            auto_poll = await client.get(f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS)
            auto_body = (await auto_poll.json())["data"]
            assert auto_body["auto_temp_low"] == 19.0
            assert auto_body["auto_temp_high"] == 23.0
            assert runtime.control_ready is False
            assert runtime.control_block_reason == "schedule_active"
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_auto_command_is_withdrawn_if_schedule_activates_before_fetch() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            command = asyncio.create_task(
                runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
            )
            await asyncio.sleep(0)
            runtime.state = replace(runtime.state, schedule_type=2)
            polled = await client.get(f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS)
            body = (await polled.json())["data"]
            assert body["auto_temp_low"] == 19.0
            assert body["auto_temp_high"] == 23.0
            with pytest.raises(ControlNotReadyError):
                await command
            assert runtime._pending_command is None
            assert runtime.uncertain_command is None
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_auto_command_delivers_under_confirmed_noschedule() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            command = asyncio.create_task(
                runtime.async_request_auto_mode_change({"auto_temp_low": 20.0})
            )
            await asyncio.sleep(0)
            delivered = await client.get(f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS)
            body = (await delivered.json())["data"]
            assert body["auto_temp_low"] == 20.0
            assert body["auto_temp_high"] == 23.0
            assert runtime.uncertain_command is not None
            assert not command.done()
            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_backlight_command_preserves_hvac_and_confirms_after_persistence() -> None:
    async def scenario() -> None:
        store = ValidatingBaselineStore()
        server, runtime, entry = _server(baseline_store=store)
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        now = datetime.now(UTC)
        baseline = _settings_upload()
        accept_settings_snapshot(runtime, baseline, received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True
        desired = {"on": False, "hue": 0.5, "value": 0.5, "shadeIndex": 5}

        async with TestClient(TestServer(server._create_app())) as client:
            await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            command = asyncio.create_task(
                runtime.async_request_settings_change({"backlight": desired})
            )
            await asyncio.sleep(0)
            delivered = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            body = (await delivered.json())["data"]
            assert body["setting"]["backlight"] == desired
            assert body["temp"] == baseline["temp"]
            assert body["mode_id"] == baseline["mode_id"]
            assert body["fan"] == baseline["fan"]
            assert body["system"] == baseline["system"]
            assert runtime.uncertain_command is not None
            assert not command.done()

            await asyncio.sleep(0.002)
            upload = _settings_upload()
            upload["backlight"] = desired
            confirmed = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=upload,
            )
            assert confirmed.status == 200
            await command
            assert runtime.uncertain_command is None
            assert runtime.authoritative_control_monitor_seen is True
            assert runtime.can_enable_control is True
            assert "uncertain_command" not in store.saved[-1]
            assert store.saved[-1]["settings"]["backlight"] == desired
            assert store.saved[-1]["settings"]["temp"] == baseline["temp"]
            assert store.saved[-1]["settings"]["system"] == baseline["system"]
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_http_final_boundary_failure_returns_sent_body_and_latches_control() -> None:
    async def scenario() -> None:
        store = FinalBoundaryFailingStore()
        server, runtime, entry = _server(baseline_store=store)
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        runtime.command_timeout_seconds = 0.05
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
                "is_active": False,
                "mode": "heating",
            },
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
            await asyncio.sleep(0)
            delivered = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            body = await delivered.json()
            assert delivered.status == 200
            assert body["success"] is True
            body = body["data"]
            assert body["temp"] == 22.0
            for _ in range(20):
                if runtime.persistence_fault_latched:
                    break
                await asyncio.sleep(0.005)
            assert runtime.persistence_fault_latched is True
            assert runtime.persistence_healthy is False
            assert runtime.uncertain_command is not None
            assert runtime.uncertain_command.delivered_at is None
            assert store.saved[-1]["uncertain_command"]["delivered_at"] is None
            with pytest.raises(CommandOutcomeUncertainError):
                await command
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_explicit_bootstrap_fetch_is_replaced_by_persisted_device_upload() -> None:
    async def scenario() -> None:
        store = FakeBaselineStore()
        server, runtime, entry = _server(baseline_store=store)
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        runtime.bootstrap_firmware_version = "1.5.7.4"
        runtime.bootstrap_technician_url = "https://contractor.invalid/preserved"
        runtime.bootstrap_metadata_confirmed = True
        now = datetime.now(UTC)
        runtime.async_note_authenticated_contact(now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                records_received=1,
            )
        )

        async with TestClient(TestServer(server._create_app())) as client:
            await runtime.async_arm_baseline_bootstrap(armed_at=datetime.now(UTC))
            settings_response = await client.get(
                f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS
            )
            auto_response = await client.get(f"/api/sync/autoMode?sn={SERIAL}", headers=HEADERS)
            settings_body = await settings_response.json()
            assert settings_body["data"]["hold"] is False
            assert settings_body["data"]["hold_period"] == {}
            assert set(settings_body["data"]["setting"]) == {"last_update"}
            assert (await auto_response.json())["data"]["auto_temp_low"] == {}

            uploaded = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=_settings_upload(),
            )
            assert uploaded.status == 200
            assert runtime.bootstrap_status == "complete"
            assert store.saved[-1]["settings"]["temp"] == 21.5

            monitor = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(
                    timestamp=datetime.now(UTC) + timedelta(seconds=1), full=True
                ),
            )
            assert monitor.status == 200

            canonical = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            assert (await canonical.json())["data"]["temp"] == 21.5
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_upload_is_not_committed_or_acknowledged_when_persistence_fails() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server(
            baseline_store=FailingBaselineStore()  # type: ignore[arg-type]
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        runtime.bootstrap_firmware_version = "1.5.7.4"
        runtime.bootstrap_metadata_confirmed = True
        now = datetime.now(UTC)
        runtime.async_note_authenticated_contact(now)

        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=_settings_upload(),
            )
            assert response.status == 503
            assert runtime.has_settings_baseline is False
            assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_full_upload_internal_persistence_cancellation_fails_closed() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server(
            baseline_store=CancelledBaselineStore()  # type: ignore[arg-type]
        )
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        runtime.bootstrap_firmware_version = "1.5.7.4"
        runtime.bootstrap_metadata_confirmed = True

        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(
                "/api/sync/update",
                headers=HEADERS,
                json=_settings_upload(),
            )
            assert response.status == 503
            assert runtime.has_settings_baseline is False
            assert runtime.persistence_healthy is False
            assert runtime.persistence_fault_latched is True
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_real_auto_upload_is_projected_and_persists_before_ack() -> None:
    async def scenario() -> None:
        store = ValidatingBaselineStore()
        server, runtime, entry = _server(baseline_store=store)  # type: ignore[arg-type]
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True

        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(
                f"/api/sync/autoMode?sn={SERIAL}",
                headers=HEADERS,
                json={
                    "auto_temp_low": 19.0,
                    "auto_temp_high": 23.0,
                    "is_active": True,
                    "mode": "auto",
                },
            )
            assert response.status == 200
            assert runtime.auto_mode_snapshot == {
                "auto_temp_low": 19.0,
                "auto_temp_high": 23.0,
            }
            assert store.saved[-1]["auto_mode"] == runtime.auto_mode_snapshot
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_weather_current_returns_only_observed_state_and_fails_stale() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True
        observed_at = datetime.now(UTC)
        runtime.async_set_outdoor_temperature(
            7.25,
            "Back garden",
            humidity_percent=82.0,
            weather={"icon": "02d", "description": "partly cloudy"},
            observed_at=observed_at,
        )
        runtime.async_set_forecast(
            {
                "city": {"name": "Amherst", "country": "CA", "timezone": TEST_UTC_OFFSET},
                "list": [
                    {
                        "dt": int(observed_at.timestamp()),
                        "temp": {"day": 11.0, "min": 2.0, "max": 11.0},
                        "weather": [{"icon": "02d", "description": "partly cloudy"}],
                    }
                ],
            },
            status="ok",
        )
        server._hass.config.country = "CA"

        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.get(
                f"/api/weather-current?sn={SERIAL}&units=metric",
                headers=HEADERS,
            )
            assert response.status == 200
            body = await response.json()
            assert body == {
                "success": True,
                "status": "ok",
                "data": {
                    "dt": int(observed_at.timestamp()),
                    "name": "Back garden",
                    "main": {
                        "temp": 7.25,
                        "temp_min": 2.0,
                        "temp_max": 11.0,
                        "humidity": 82.0,
                    },
                    "timezone": TEST_UTC_OFFSET,
                    "sys": {"country": "CA"},
                    "weather": [{"icon": "02d", "description": "partly cloudy"}],
                },
            }

            runtime.async_set_outdoor_temperature(
                7.25,
                "Back garden",
                observed_at=observed_at - timedelta(hours=3),
            )
            stale = await client.get(
                f"/api/weather-current?sn={SERIAL}&units=metric",
                headers=HEADERS,
            )
            assert stale.status == 503
        await runtime.async_shutdown()

    asyncio.run(scenario())


# The device-confirmed (2026-12-13) row that returns one forecast slot to its
# unset card: no weekday, the clear-sky fallback icon and 0 / 0.
RESET_ROW = {
    "dt": 10_000_000_000_000_000,
    "temp": {"day": 0, "min": 0, "max": 0},
    "humidity": 0,
    "weather": [{"icon": "", "description": ""}],
}


def test_forecast_projection_and_design_temperature_safe_noop() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
        runtime.paired = True

        async with TestClient(TestServer(server._create_app())) as client:
            forecast = await client.get(
                f"/api/weather-forecast?sn={SERIAL}&units=metric",
                headers=HEADERS,
            )
            assert forecast.status == 200
            # Without a forecast every slot is reset rather than left stale.
            assert await forecast.json() == {
                "success": True,
                "status": "ok",
                "data": {"list": [RESET_ROW] * 8},
            }

            runtime.async_set_forecast(
                {
                    "city": {"name": "Amherst", "country": "CA", "timezone": TEST_UTC_OFFSET},
                    "list": [
                        {
                            "dt": 1786291200,
                            "temp": {"day": 24.0, "min": 17.0, "max": 24.0},
                            "humidity": 70.0,
                            "weather": [{"icon": "02d", "description": "partly cloudy"}],
                        }
                    ],
                },
                status="ok",
            )
            populated = await client.get(
                f"/api/weather-forecast?sn={SERIAL}&units=metric",
                headers=HEADERS,
            )
            assert populated.status == 200
            assert await populated.json() == {
                "success": True,
                "status": "ok",
                "data": {
                    "city": {"name": "Amherst", "country": "CA", "timezone": TEST_UTC_OFFSET},
                    "list": [
                        {
                            "dt": 1786291200,
                            "temp": {"day": 24.0, "min": 24.0, "max": 17.0},
                            "humidity": 70.0,
                            "weather": [{"icon": "02d", "description": "partly cloudy"}],
                        },
                        # One extra row covers slot seven when the firmware drops
                        # a past-dated first row.
                        *[RESET_ROW] * 7,
                    ],
                },
            }

            design = await client.get(
                f"/api/designTemperature?sn={SERIAL}",
                headers=HEADERS,
            )
            assert design.status == 200
            assert await design.json() == {
                "success": True,
                "status": "ok",
                "data": {},
            }
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_unsupported_paths_cannot_grow_the_endpoint_counter_without_bound() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            assert (await client.get("/", headers=HEADERS)).status == 200
            for index in range(MAX_UNKNOWN_ENDPOINT_KEYS + 8):
                await client.get(f"/probe/{index}", headers=HEADERS)
            # A path already counted keeps its own key after the cap is reached.
            await client.get("/probe/0", headers=HEADERS)

        unknown = {key for key in runtime.endpoint_counts if key.startswith("GET /probe/")}
        assert len(unknown) == MAX_UNKNOWN_ENDPOINT_KEYS
        assert runtime.endpoint_counts["GET /probe/0"] == 2
        assert runtime.endpoint_counts[f"GET {UNKNOWN_ENDPOINT_OVERFLOW_PATH}"] == 8
        assert runtime.endpoint_counts["GET /"] == 1

    asyncio.run(scenario())


def _paired(server: NuveApiServer, runtime: NuveRuntime, entry: FakeEntry) -> None:
    entry.data[CONF_TOKEN_SHA256] = token_sha256(TOKEN)
    runtime.paired = True


def _preferences() -> dict[str, Any]:
    return copy.deepcopy(cast(dict[str, Any], _settings_upload()["settings"]))


def test_only_get_root_bypasses_the_serial_and_token_gates() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            probe = await client.get("/", headers={"Host": "devapi.nuvehvac.com"})
            assert probe.status == 200

            no_serial = await client.post("/", headers=HEADERS, json={})
            assert no_serial.status == 404

            no_token = await client.post(
                f"/?sn={SERIAL}", headers={"Host": "devapi.nuvehvac.com"}, json={}
            )
            assert no_token.status == 401
        assert runtime.paired is False
        await runtime.async_shutdown()

    asyncio.run(scenario())


FIRMWARE_158_ALERT_TYPES = (
    "temp_high",
    "temp_low",
    "tvoc_high",
    "etoh_high",
    "air_quality_malfunction",
    "humidity_high",
    "humidity_low",
    "pressure_high",
    "fan_malfunction",
    "wiring_not_connected",
    "temperature_not_reach",
    "temperature_humidity_malfunction",
    "light_High",
    "light_Low",
    "efficiency_issue",
    "no_data_received",
    "air_quality",
    "too_long_aux",
    "Unknown",
)


def _alert_reply_id(reply: dict[str, Any]) -> int:
    """Return the alert ID after checking the exact RestApi success shape."""

    assert set(reply) == {"success", "status", "data"}  # never an "errors" member
    assert reply["success"] is True and reply["status"] == "ok"
    data = reply["data"]
    assert isinstance(data, list) and len(data) == 1 and isinstance(data[0], dict)
    assert set(data[0]) == {"alert_id"}
    alert_id = data[0]["alert_id"]
    assert type(alert_id) is int and 1 <= alert_id <= 2**31 - 1
    return alert_id


def test_sync_alerts_pairs_and_acknowledges_with_the_exact_restapi_reply(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        hass = cast(FakeHass, server._hass)
        caplog.set_level(logging.DEBUG, logger="custom_components.nuve_local.server")
        async with TestClient(TestServer(server._create_app())) as client:
            # The firmware route has no ?sn= query; the body carries the serial.
            first = await client.post(
                "/api/sync/alerts",
                headers=HEADERS,
                json={"alerts": [{"type": "temp_high"}], "sn": SERIAL},
            )
            assert first.status == 200
            first_id = _alert_reply_id(await first.json())
            assert CONF_TOKEN_SHA256 in entry.data
            assert runtime.paired is True
            assert runtime.last_alert_type == "temp_high"
            assert runtime.last_alert_types == ("temp_high",)
            assert runtime.last_alert_id == first_id
            assert runtime.alert_count == 1
            assert runtime.last_alert_at is not None

            # A matching query serial is accepted, and every 1.5.8 type plus an
            # unknown future one is acknowledged with a strictly larger ID.
            previous = first_id
            for alert_type in (*FIRMWARE_158_ALERT_TYPES, "some future alert"):
                reply = await client.post(
                    f"/api/sync/alerts?sn={SERIAL}",
                    headers=HEADERS,
                    json={"alerts": [{"type": alert_type, "extra": 1}], "sn": SERIAL},
                )
                assert reply.status == 200
                alert_id = _alert_reply_id(await reply.json())
                assert alert_id > previous
                previous = alert_id
            assert runtime.last_alert_type == "some future alert"
            assert runtime.alert_count == len(FIRMWARE_158_ALERT_TYPES) + 2

            several = await client.post(
                "/api/sync/alerts",
                headers=HEADERS,
                json={"alerts": [{"type": "fan_malfunction"}, {"type": "temp_low"}], "sn": SERIAL},
            )
            assert several.status == 200
            several_id = _alert_reply_id(await several.json())
            assert runtime.last_alert_type == "fan_malfunction"
            assert runtime.last_alert_types == ("fan_malfunction", "temp_low")

        events = hass.bus.events
        assert len(events) == runtime.alert_count
        assert {kind for kind, _ in events} == {"nuve_local_device_alert"}
        assert events[0][1]["alert_id"] == first_id
        assert events[-1][1] == {
            "entry_id": entry.entry_id,
            "alert_type": "fan_malfunction",
            "alert_types": ["fan_malfunction", "temp_low"],
            "alert_id": several_id,
            "received_at": events[-1][1]["received_at"],
        }
        assert datetime.fromisoformat(events[-1][1]["received_at"]) == runtime.last_alert_at
        assert SERIAL not in repr(events)
        assert TOKEN not in repr(events)
        await runtime.async_shutdown()

    asyncio.run(scenario())
    assert SERIAL not in caplog.text
    assert TOKEN not in caplog.text
    assert "temp_high" not in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING]


def test_sync_alerts_rejects_malformed_or_foreign_pushes_without_pairing() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        hass = cast(FakeHass, server._hass)
        good = {"type": "temp_high"}
        malformed: list[Any] = [
            [],
            {"sn": SERIAL},
            {"alerts": [], "sn": SERIAL},
            {"alerts": {"type": "temp_high"}, "sn": SERIAL},
            {"alerts": ["temp_high"], "sn": SERIAL},
            {"alerts": [{}], "sn": SERIAL},
            {"alerts": [{"type": ""}], "sn": SERIAL},
            {"alerts": [{"type": 7}], "sn": SERIAL},
            {"alerts": [{"type": None}], "sn": SERIAL},
            {"alerts": [{"type": "x" * (MAX_ALERT_TYPE_LENGTH + 1)}], "sn": SERIAL},
            {"alerts": [{"type": "temp\nhigh"}], "sn": SERIAL},
            {"alerts": [{"type": "temp\x00high"}], "sn": SERIAL},
            {"alerts": [good, {"type": "\x1b[31m"}], "sn": SERIAL},
            {"alerts": [good] * (MAX_ALERTS_PER_PUSH + 1), "sn": SERIAL},
        ]
        async with TestClient(TestServer(server._create_app())) as client:
            invalid_json = await client.post(
                "/api/sync/alerts",
                headers={**HEADERS, "Content-Type": "application/json"},
                data=b"{not json",
            )
            assert invalid_json.status == 400
            for body in malformed:
                rejected = await client.post("/api/sync/alerts", headers=HEADERS, json=body)
                assert rejected.status == 400, body

            foreign = [
                ("/api/sync/alerts", {"alerts": [good]}),
                ("/api/sync/alerts", {"alerts": [good], "sn": "11-111-111111"}),
                ("/api/sync/alerts", {"alerts": [good], "sn": 0}),
                ("/api/sync/alerts?sn=11-111-111111", {"alerts": [good], "sn": SERIAL}),
            ]
            for path, body in foreign:
                rejected = await client.post(path, headers=HEADERS, json=body)
                assert rejected.status == 404, (path, body)

            # The largest valid push is still acknowledged.
            largest = await client.post(
                "/api/sync/alerts",
                headers=HEADERS,
                json={
                    "alerts": [{"type": "x" * MAX_ALERT_TYPE_LENGTH}] * MAX_ALERTS_PER_PUSH,
                    "sn": SERIAL,
                },
            )
            assert largest.status == 200
            assert runtime.alert_count == 1
            assert CONF_TOKEN_SHA256 in entry.data
        assert len(hass.bus.events) == 1
        await runtime.async_shutdown()

    asyncio.run(scenario())

    async def unpaired() -> None:
        server, runtime, entry = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            rejected = await client.post(
                "/api/sync/alerts",
                headers=HEADERS,
                json={"alerts": [{"type": ""}], "sn": SERIAL},
            )
            assert rejected.status == 400
            foreign = await client.post(
                "/api/sync/alerts",
                headers=HEADERS,
                json={"alerts": [{"type": "temp_high"}], "sn": "11-111-111111"},
            )
            assert foreign.status == 404
        # Garbage can neither pair an unpaired entry nor be recorded.
        assert CONF_TOKEN_SHA256 not in entry.data
        assert runtime.paired is False
        assert runtime.alert_count == 0
        assert runtime.last_alert_type is None
        assert cast(FakeHass, server._hass).bus.events == []
        await runtime.async_shutdown()

    asyncio.run(unpaired())


def test_handler_timeout_returns_service_unavailable(monkeypatch: Any) -> None:
    monkeypatch.setattr(server_module, "REQUEST_TIMEOUT_SECONDS", 0.05)

    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        async with TestClient(TestServer(server._create_app())) as client:
            # Hold the coordinator lock so the handler cannot finish in time.
            async with runtime.persistence_lock:
                timed_out = await client.post(
                    f"/api/device/current-sensors?sn={SERIAL}",
                    headers=HEADERS,
                    json={"current_temp": "21", "current_humidity": "40", "co2_id": 1},
                )
            assert timed_out.status == 503
            assert await timed_out.json() == {"success": False, "status": "unavailable"}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_handler_timeout_after_a_sent_command_body_keeps_that_response(
    monkeypatch: Any, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(server_module, "REQUEST_TIMEOUT_SECONDS", 0.05)

    async def scenario() -> None:
        store = StalledFinalBoundaryStore()
        server, runtime, entry = _server(baseline_store=store)
        _paired(server, runtime, entry)
        now = datetime.now(UTC)
        accept_settings_snapshot(runtime, _settings_upload(), received_at=now)
        accept_auto_mode_snapshot(
            runtime,
            {"auto_temp_low": 19.0, "auto_temp_high": 23.0, "is_active": False, "mode": "heating"},
            received_at=now,
        )
        runtime.async_set_outdoor_temperature(10.0, "Test outdoor", observed_at=now)
        await runtime.async_process_monitor_state(
            NuveState(
                available=True,
                last_seen=now,
                sample_time=now,
                monitor_is_sync=True,
                current_temperature=21.0,
                target_temperature=21.5,
                target_humidity=40.0,
                auto_temperature_low=19.0,
                auto_temperature_high=23.0,
                system_type=NuveSystemType.HEAT_PUMP,
                mode=NuveMode.HEAT,
                schedule_type=9,
                records_received=1,
            )
        )
        runtime.control_enabled = True

        async with TestClient(TestServer(server._create_app())) as client:
            await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            store.release = asyncio.Event()
            command = asyncio.create_task(runtime.async_request_settings_change({"temp": 22.0}))
            await asyncio.sleep(0)
            # The body is written before the final boundary write stalls past
            # the request timeout: the client receives the command, not a 503.
            delivered = await client.get(f"/api/sync/getSettings?sn={SERIAL}", headers=HEADERS)
            assert delivered.status == 200
            assert (await delivered.json())["data"]["temp"] == 22.0
            assert store.stalled is True
            await asyncio.sleep(0.1)
            store.release.set()
            for _ in range(40):
                if store.saved and store.saved[-1]["uncertain_command"]["delivered_at"]:
                    break
                await asyncio.sleep(0.005)
            # The runtime's own cancellation handling still made the boundary durable.
            assert store.saved[-1]["uncertain_command"]["delivered_at"] is not None
            assert not command.done()
        await runtime.async_shutdown()
        with pytest.raises(RuntimeStoppedError):
            await command

    with caplog.at_level(logging.WARNING, logger="custom_components.nuve_local.server"):
        asyncio.run(scenario())
    assert "timed out" not in caplog.text


def test_pairing_log_does_not_contain_the_serial(caplog: pytest.LogCaptureFixture) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            accepted = await client.post(
                f"/api/monitor/data?sn={SERIAL}",
                headers={**HEADERS, "Content-Type": "application/x-protobuf"},
                data=_monitor_payload(),
            )
            assert accepted.status == 200
        assert CONF_TOKEN_SHA256 in entry.data
        await runtime.async_shutdown()

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())
    pairing = [
        record.getMessage()
        for record in caplog.records
        if "bearer-token fingerprint" in record.getMessage()
    ]
    assert len(pairing) == 1
    assert SERIAL not in pairing[0]
    assert TOKEN not in caplog.text


def test_wifi_off_accepts_both_json_booleans() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        async with TestClient(TestServer(server._create_app())) as client:
            for manual_off in (True, False):
                response = await client.post(
                    f"/api/device/wifi-off?sn={SERIAL}",
                    headers=HEADERS,
                    json={"manual_off": manual_off},
                )
                assert response.status == 200
                assert await response.json() == {"success": True, "status": "ok", "data": {}}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_device_settings_endpoint_exact_contract() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            baseline = await client.post(
                "/api/sync/update", headers=HEADERS, json=_settings_upload()
            )
            assert baseline.status == 200

            query_serial = await client.post(
                f"/api/device/settings?sn={SERIAL}",
                headers=HEADERS,
                json={**_preferences(), "speaker": 40},
            )
            assert query_serial.status == 200
            ack = (await query_serial.json())["data"]
            assert ack == {
                "last_update": runtime.settings_revision,
                "setting": {"last_update": runtime.settings_revision},
            }
            assert runtime.settings_snapshot is not None
            assert runtime.settings_snapshot["settings"]["speaker"] == 40

            # The route literal has no ?sn= template: the body serial identifies it.
            body_serial = await client.post(
                "/api/device/settings",
                headers=HEADERS,
                json={
                    **_preferences(),
                    "sn": SERIAL,
                    "backlight": {"on": False, "hue": 0.0, "value": 1.0, "shadeIndex": 0},
                },
            )
            assert body_serial.status == 200
            snapshot = runtime.settings_snapshot
            assert snapshot["backlight"]["on"] is False
            assert "sn" not in snapshot["settings"]
            assert "backlight" not in snapshot["settings"]
            assert snapshot["settings"]["speaker"] == 50

            revision = runtime.settings_revision
            anonymous = await client.post(
                "/api/device/settings", headers=HEADERS, json=_preferences()
            )
            assert anonymous.status == 404
            wrong_body = await client.post(
                f"/api/device/settings?sn={SERIAL}",
                headers=HEADERS,
                json={**_preferences(), "sn": "wrong"},
            )
            assert wrong_body.status == 400
            wrong_query = await client.post(
                "/api/device/settings?sn=wrong",
                headers=HEADERS,
                json={**_preferences(), "sn": SERIAL},
            )
            assert wrong_query.status == 404
            assert runtime.settings_revision == revision
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_device_system_endpoint_exact_contract() -> None:
    async def scenario() -> None:
        server, runtime, _ = _server()
        async with TestClient(TestServer(server._create_app())) as client:
            baseline = await client.post(
                "/api/sync/update", headers=HEADERS, json=_settings_upload()
            )
            assert baseline.status == 200

            system = system_settings(SERIAL)
            system["coolStage"] = 1
            accepted = await client.post("/api/device/system", headers=HEADERS, json=system)
            assert accepted.status == 200
            assert (await accepted.json())["data"] == {"last_update": runtime.settings_revision}
            assert runtime.settings_snapshot is not None
            assert runtime.settings_snapshot["system"]["coolStage"] == 1
            # A changed local HVAC edit revokes full-monitor authority.
            assert runtime.authoritative_control_monitor_seen is False

            revision = runtime.settings_revision
            wrong = await client.post(
                "/api/device/system", headers=HEADERS, json={**system, "sn": "wrong"}
            )
            assert wrong.status == 400
            assert runtime.settings_revision == revision
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_forecast_waits_for_the_first_refresh_and_survives_a_brief_outage() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        url = f"/api/weather-forecast?sn={SERIAL}&units=metric"
        row = {
            "dt": 1786291200,
            "temp": {"day": 24.0, "min": 17.0, "max": 24.0},
            "weather": [{"icon": "02d", "description": "partly cloudy"}],
        }

        async with TestClient(TestServer(server._create_app())) as client:
            # Before the first refresh the slots are left untouched.
            runtime.async_set_forecast(None, status="pending")
            assert (await (await client.get(url, headers=HEADERS)).json())["data"] == {"list": []}

            runtime.async_set_forecast({"list": [row]}, status="ok")
            runtime.async_set_forecast(None, status="source_timeout")
            rows = (await (await client.get(url, headers=HEADERS)).json())["data"]["list"]
            assert rows[0]["temp"] == {"day": 24.0, "min": 24.0, "max": 17.0}
            assert rows[1:] == [RESET_ROW] * 7

            # Today's bounds on the current-weather screen survive the outage too.
            runtime.async_set_outdoor_temperature(20.0, "Garden", observed_at=datetime.now(UTC))
            today = {**row, "dt": int(datetime.now(UTC).timestamp())}
            runtime.async_set_forecast({"list": [today]}, status="ok")
            runtime.async_set_forecast(None, status="source_error")
            current = await client.get(f"/api/weather-current?sn={SERIAL}", headers=HEADERS)
            main = (await current.json())["data"]["main"]
            assert (main["temp_min"], main["temp_max"]) == (17.0, 24.0)

            runtime._forecast.fetched_at = datetime.now(UTC) - timedelta(hours=7)
            data = (await (await client.get(url, headers=HEADERS)).json())["data"]
            assert data == {"list": [RESET_ROW] * 8}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_weather_current_widens_todays_forecast_bounds_to_the_live_value() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        observed_at = datetime.now(UTC)
        runtime.async_set_forecast(
            {
                "city": {"name": "Amherst", "country": "CA", "timezone": TEST_UTC_OFFSET},
                "list": [
                    {
                        "dt": int(observed_at.timestamp()),
                        "temp": {"day": 11.0, "min": 2.0, "max": 11.0},
                        "weather": [{"icon": "02d", "description": "partly cloudy"}],
                    }
                ],
            },
            status="ok",
        )

        async with TestClient(TestServer(server._create_app())) as client:
            for live, expected in ((15.0, (2.0, 15.0)), (-3.5, (-3.5, 11.0)), (7.0, (2.0, 11.0))):
                runtime.async_set_outdoor_temperature(live, "Garden", observed_at=observed_at)
                current = await client.get(f"/api/weather-current?sn={SERIAL}", headers=HEADERS)
                main = (await current.json())["data"]["main"]
                assert (main["temp_min"], main["temp_max"]) == expected
        # The cached forecast row itself is never widened.
        payload = runtime.forecast_payload
        assert payload is not None
        assert payload["list"][0]["temp"] == {"day": 11.0, "min": 2.0, "max": 11.0}
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_weather_units_fail_closed_and_bounds_require_a_healthy_forecast() -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        observed_at = datetime.now(UTC)
        runtime.async_set_outdoor_temperature(7.25, "Back garden", observed_at=observed_at)
        forecast = {
            "city": {"name": "Amherst", "country": "CA", "timezone": TEST_UTC_OFFSET},
            "list": [
                {
                    "dt": int(observed_at.timestamp()),
                    "temp": {"day": 11.0, "min": 2.0, "max": 11.0},
                    "weather": [{"icon": "02d", "description": "partly cloudy"}],
                }
            ],
        }
        runtime.async_set_forecast(forecast, status="error")
        hass = cast(FakeHass, server._hass)

        async with TestClient(TestServer(server._create_app())) as client:
            for query in ("&units=imperial", "&units=metric&units=metric", "&units="):
                rejected = await client.get(
                    f"/api/weather-current?sn={SERIAL}{query}", headers=HEADERS
                )
                assert rejected.status == 503

            for _ in range(2):
                current = await client.get(f"/api/weather-current?sn={SERIAL}", headers=HEADERS)
                assert current.status == 200
                main = (await current.json())["data"]["main"]
                # An unhealthy cached forecast never supplies today's bounds.
                assert main["temp_min"] == main["temp_max"] == 7.25
            assert hass.executor_jobs == 1

            runtime.async_set_forecast(forecast, status="ok")
            imperial = await client.get(
                f"/api/weather-forecast?sn={SERIAL}&units=imperial", headers=HEADERS
            )
            assert (await imperial.json())["data"] == {"list": [RESET_ROW] * 8}
            metric = await client.get(
                f"/api/weather-forecast?sn={SERIAL}&units=metric", headers=HEADERS
            )
            rows = (await metric.json())["data"]["list"]
            assert len(rows) == 8
            assert rows[0]["temp"] == {"day": 11.0, "min": 11.0, "max": 2.0}
            assert rows[1:] == [RESET_ROW] * 7
        await runtime.async_shutdown()

    asyncio.run(scenario())


def test_proxy_mode_rejects_direct_peers_and_direct_tls_ignores_stale_proxy() -> None:
    async def scenario() -> None:
        proxied, proxied_runtime, _ = _server(
            thermostat_ip="127.0.0.1", trusted_proxy_ip="192.0.2.10"
        )
        async with TestClient(TestServer(proxied._create_app())) as client:
            direct = await client.get("/", headers=HEADERS)
            assert direct.status == 403
        await proxied_runtime.async_shutdown()

        direct_tls, direct_runtime, _ = _server(
            thermostat_ip="127.0.0.1",
            trusted_proxy_ip="192.0.2.10",
            deployment_profile=DEPLOYMENT_PROFILE_DIRECT_TLS,
        )
        async with TestClient(TestServer(direct_tls._create_app())) as client:
            accepted = await client.get("/", headers=HEADERS)
            assert accepted.status == 200
            spoofed = await client.get("/", headers={**HEADERS, "X-Forwarded-For": "192.0.2.99"})
            assert spoofed.status == 200
        await direct_runtime.async_shutdown()

    asyncio.run(scenario())


def test_only_the_direct_tls_profile_loads_a_listener_certificate() -> None:
    async def scenario() -> None:
        # Neither profile has certificate files configured: the reverse proxy
        # terminates TLS, so its plain listener must start without them.
        proxied, _, _ = _server(listen_port=0, deployment_profile=DEPLOYMENT_PROFILE_REVERSE_PROXY)
        await proxied.async_start()
        try:
            assert proxied.is_running
            assert proxied._certificate is None
        finally:
            await proxied.async_stop()

        direct, direct_runtime, _ = _server(
            listen_port=0, deployment_profile=DEPLOYMENT_PROFILE_DIRECT_TLS
        )
        with pytest.raises(ValueError, match="direct TLS requires"):
            await direct.async_start()
        assert not direct.is_running
        await direct_runtime.async_shutdown()

    asyncio.run(scenario())


# America/Puerto_Rico is a constant UTC-4, so local 2026-08-09 spans
# 04:00:00Z on the 9th up to (not including) 04:00:00Z on the 10th.
_FORECAST_ZONE = ZoneInfo(TEST_TIME_ZONE)
_FORECAST_NOW = datetime(2026, 8, 9, 16, 0, tzinfo=UTC)
_LOCAL_MIDNIGHT = datetime(2026, 8, 9, 4, 0, tzinfo=UTC)


def _forecast_row(*, dt: Any = None, temp: Any = None) -> dict[str, Any]:
    return {
        "dt": int(_FORECAST_NOW.timestamp()) if dt is None else dt,
        "temp": {"day": 11.0, "min": 2.0, "max": 11.0} if temp is None else temp,
    }


def _today_bounds(forecast: Any, *, zone: ZoneInfo | None = _FORECAST_ZONE) -> Any:
    return server_module._forecast_today_bounds(forecast, zone=zone, now=_FORECAST_NOW)


@pytest.mark.parametrize(
    "dt",
    [
        int(_LOCAL_MIDNIGHT.timestamp()),
        int((_LOCAL_MIDNIGHT + timedelta(days=1, seconds=-1)).timestamp()),
    ],
    ids=["first-local-second", "last-local-second"],
)
def test_forecast_bounds_accept_a_first_row_dated_local_today(dt: int) -> None:
    bounds = _today_bounds({"list": [_forecast_row(dt=dt, temp={"min": 2, "max": 11})]})

    assert bounds == (2.0, 11.0)
    assert all(type(value) is float for value in bounds)


@pytest.mark.parametrize(
    "dt",
    [
        int((_LOCAL_MIDNIGHT - timedelta(seconds=1)).timestamp()),
        int((_LOCAL_MIDNIGHT + timedelta(days=1)).timestamp()),
    ],
    ids=["local-yesterday", "local-tomorrow"],
)
def test_forecast_bounds_ignore_a_first_row_not_dated_local_today(dt: int) -> None:
    assert _today_bounds({"list": [_forecast_row(dt=dt)]}) is None


def test_forecast_bounds_need_a_local_zone() -> None:
    assert _today_bounds({"list": [_forecast_row()]}, zone=None) is None


@pytest.mark.parametrize(
    "forecast",
    [
        None,
        [_forecast_row()],
        {"list": []},
        {"list": "not rows"},
        {"list": ["not a row"]},
        {"list": [_forecast_row(temp=[2.0, 11.0])]},
        {"list": [_forecast_row(dt=True)]},
        {"list": [_forecast_row(dt=float("nan"))]},
        {"list": [_forecast_row(dt=1e20)]},
    ],
    ids=[
        "not-an-object",
        "bare-list",
        "empty-list",
        "list-not-a-list",
        "row-not-an-object",
        "temp-not-an-object",
        "boolean-timestamp",
        "nan-timestamp",
        "overflowing-timestamp",
    ],
)
def test_forecast_bounds_reject_malformed_forecasts(forecast: Any) -> None:
    assert _today_bounds(forecast) is None


@pytest.mark.parametrize(
    ("low", "high"),
    [
        (float("nan"), 11.0),
        (2.0, float("inf")),
        (True, 11.0),
        (2.0, False),
        ("2", 11.0),
        (2.0, None),
    ],
    ids=["nan-low", "infinite-high", "boolean-low", "boolean-high", "text-low", "missing-high"],
)
def test_forecast_bounds_require_both_finite_numeric_bounds(low: Any, high: Any) -> None:
    row = _forecast_row(temp={"min": low, "max": high})

    assert _today_bounds({"list": [row]}) is None


@pytest.mark.parametrize(("status", "pairs"), [(399, True), (400, False)])
def test_only_a_sub_400_reply_pairs_the_presented_token(
    monkeypatch: pytest.MonkeyPatch, status: int, pairs: bool
) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()

        async def reply(request: web.Request) -> web.Response:
            return web.json_response({"success": status < 400}, status=status)

        # No current route returns (rather than raises) a client error, so a
        # stand-in route pins the boundary for any future one: it must not
        # teach the listener the presented token.
        monkeypatch.setattr(server, "_monitor_report", reply)
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(f"/api/monitor/report?sn={SERIAL}", headers=HEADERS)
            assert response.status == status

        assert (CONF_TOKEN_SHA256 in entry.data) is pairs
        assert runtime.paired is pairs
        assert (CONF_PAIRING_DEADLINE in server._config) is not pairs
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("info_ready", "logo"),
    [(True, None), (False, b"synthetic validated png bytes")],
    ids=["ready-without-logo", "logo-without-ready"],
)
def test_contractor_logo_needs_both_readiness_and_validated_bytes(
    info_ready: bool, logo: bytes | None
) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server(contractor_logo_bytes=logo)
        runtime.contractor_info_ready = info_ready
        _paired(server, runtime, entry)
        signature = contractor_logo_signature(
            token_fingerprint=entry.data[CONF_TOKEN_SHA256], serial=SERIAL
        )
        async with TestClient(TestServer(server._create_app())) as client:
            image = await client.get(
                f"/api/contractor-logo?sn={SERIAL}&sig={signature}",
                headers={"Host": "devapi.nuvehvac.com"},
            )
            assert image.status == 404
            assert await image.text() == "contractor logo is not configured"
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("country", ["", None])
def test_weather_current_omits_an_unknown_country(country: str | None) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        runtime.async_set_outdoor_temperature(7.25, "Back garden", observed_at=datetime.now(UTC))
        cast(Any, server._hass.config).country = country

        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.get(
                f"/api/weather-current?sn={SERIAL}&units=metric", headers=HEADERS
            )
            assert response.status == 200
            data = (await response.json())["data"]
        assert "sys" not in data
        assert data["main"]["temp"] == 7.25
        await runtime.async_shutdown()

    asyncio.run(scenario())


@pytest.mark.parametrize("path", ["/api/sync/perftest/schedule", "/api/sync/client"])
def test_quiet_unsupported_endpoints_are_get_only(
    caplog: pytest.LogCaptureFixture, path: str
) -> None:
    async def scenario() -> None:
        server, runtime, entry = _server()
        _paired(server, runtime, entry)
        caplog.set_level(logging.DEBUG, logger="custom_components.nuve_local.server")
        async with TestClient(TestServer(server._create_app())) as client:
            response = await client.post(f"{path}?sn={SERIAL}", headers=HEADERS, json={})
            assert response.status == 404
            assert await response.json() == {"success": False, "status": "unsupported"}
        await runtime.async_shutdown()

    asyncio.run(scenario())

    server_records = [
        record for record in caplog.records if record.name == "custom_components.nuve_local.server"
    ]
    assert [(record.levelno, record.getMessage()) for record in server_records] == [
        (logging.WARNING, f"Nuve thermostat requested unsupported endpoint POST {path}")
    ]


def test_forecast_bounds_find_today_after_midnight_and_order_the_pair() -> None:
    yesterday = _forecast_row(dt=int(_LOCAL_MIDNIGHT.timestamp()) - 3600, temp={"min": 0, "max": 1})
    today = _forecast_row(temp={"min": 9.0, "max": 3.0})

    # Between midnight and the next refresh, today is the second row.
    assert _today_bounds({"list": ["junk", {"dt": 1e20}, yesterday, today]}) == (3.0, 9.0)
    # A today row with unusable bounds supplies none, even if a later row would.
    broken = _forecast_row(temp={"min": None, "max": 3.0})
    assert _today_bounds({"list": [yesterday, broken, today]}) is None
