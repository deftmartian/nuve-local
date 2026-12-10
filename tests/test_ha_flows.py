"""Config/options flows through Home Assistant's real flow managers, and entry lifecycle."""

from __future__ import annotations

import asyncio
import logging
import socket
from pathlib import Path
from typing import Any

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.storage import Store
from PIL import Image

import custom_components.nuve_local as integration
from custom_components.nuve_local import config_flow
from custom_components.nuve_local.const import (
    CONF_API_HOSTNAME,
    CONF_AUTOMATIC_BASELINE_CAPTURE,
    CONF_BOOTSTRAP_FIRMWARE_VERSION,
    CONF_BOOTSTRAP_METADATA_CONFIRMED,
    CONF_BOOTSTRAP_NO_UPDATE_CONFIRMED,
    CONF_BOOTSTRAP_TECHNICIAN_URL,
    CONF_CERTIFICATE,
    CONF_CONTRACTOR_BRAND,
    CONF_CONTRACTOR_LOGO_PATH,
    CONF_CONTRACTOR_PHONE,
    CONF_CONTRACTOR_URL,
    CONF_CONTROL_ENABLED,
    CONF_DEPLOYMENT_PROFILE,
    CONF_LISTEN_HOST,
    CONF_LISTEN_PORT,
    CONF_PRIVATE_KEY,
    CONF_SERIAL,
    CONF_TEMP_CORRECTION_VERSION,
    CONF_THERMOSTAT_HTTPS_PORT,
    CONF_THERMOSTAT_IP,
    CONF_TRUSTED_PROXY_IP,
    DEPLOYMENT_PROFILE_DIRECT_TLS,
    DEPLOYMENT_PROFILE_REVERSE_PROXY,
    DOMAIN,
)
from custom_components.nuve_local.runtime import NuveRuntime
from tests.ha_harness import SERIAL, async_start_hass, async_stop_hass, config_entry
from tests.helpers import ready_runtime

CONTRACTOR = {
    CONF_CONTRACTOR_BRAND: "Example HVAC",
    CONF_CONTRACTOR_PHONE: "555-0100",
    CONF_CONTRACTOR_URL: "https://contractor.example/qr",
    CONF_CONTRACTOR_LOGO_PATH: "/config/www/logo.png",
}
COMMISSIONING = {
    CONF_BOOTSTRAP_FIRMWARE_VERSION: "1.5.8",
    CONF_TEMP_CORRECTION_VERSION: "2",
    CONF_BOOTSTRAP_METADATA_CONFIRMED: True,
    CONF_BOOTSTRAP_NO_UPDATE_CONFIRMED: True,
    CONF_AUTOMATIC_BASELINE_CAPTURE: True,
}


def _marker(result: Any, key: str) -> vol.Marker:
    return next(marker for marker in result["data_schema"].schema if marker.schema == key)


def _setup_entry_is_a_no_op(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Let HA set up created entries without starting a listener."""

    set_up: list[str] = []

    async def async_setup_entry(hass: HomeAssistant, entry: Any) -> bool:
        set_up.append(entry.entry_id)
        return True

    monkeypatch.setattr(integration, "async_setup_entry", async_setup_entry)
    return set_up


def test_user_flow_creates_an_entry_through_schema_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        set_up = _setup_entry_is_a_no_op(monkeypatch)
        flows = hass.config_entries.flow
        try:
            result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
            assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
            result = await flows.async_configure(
                result["flow_id"], {CONF_DEPLOYMENT_PROFILE: DEPLOYMENT_PROFILE_REVERSE_PROXY}
            )
            assert result["step_id"] == DEPLOYMENT_PROFILE_REVERSE_PROXY

            # A blank proxy address must not let the listener "detect" loopback.
            blank = await flows.async_configure(
                result["flow_id"],
                {
                    CONF_THERMOSTAT_IP: "192.0.2.23",
                    CONF_SERIAL: SERIAL,
                    CONF_API_HOSTNAME: "nuve-local.example.net",
                    CONF_TRUSTED_PROXY_IP: "",
                    CONF_THERMOSTAT_HTTPS_PORT: 443,
                },
            )
            assert blank["type"] is FlowResultType.FORM
            assert blank["errors"][CONF_LISTEN_HOST] == "listen_address_unavailable"
            assert blank["errors"][CONF_TRUSTED_PROXY_IP] == "trusted_proxy_required"

            result = await flows.async_configure(
                result["flow_id"],
                {
                    CONF_THERMOSTAT_IP: "192.0.2.23",
                    CONF_SERIAL: SERIAL,
                    CONF_API_HOSTNAME: "Nuve-Local.Example.Net",
                    CONF_LISTEN_HOST: "192.0.2.10",
                    CONF_TRUSTED_PROXY_IP: "192.0.2.1",
                    CONF_THERMOSTAT_HTTPS_PORT: 443,
                },
            )
            assert result["step_id"] == "commissioning"
            for key in (CONF_BOOTSTRAP_FIRMWARE_VERSION, CONF_TEMP_CORRECTION_VERSION):
                assert _marker(result, key).default is vol.UNDEFINED
            # Required selects have no invalid "" default: omitting one is rejected.
            with pytest.raises(vol.Invalid):
                await flows.async_configure(
                    result["flow_id"],
                    {
                        key: value
                        for key, value in COMMISSIONING.items()
                        if key != CONF_BOOTSTRAP_FIRMWARE_VERSION
                    },
                )

            # The technician URL is left blank: the stock URL was verified empty.
            result = await flows.async_configure(result["flow_id"], COMMISSIONING)
            assert result["type"] is FlowResultType.CREATE_ENTRY
            data = result["data"]
            assert data[CONF_API_HOSTNAME] == "nuve-local.example.net"
            assert data[CONF_BOOTSTRAP_TECHNICIAN_URL] == ""
            assert data[CONF_TEMP_CORRECTION_VERSION] == 2
            assert data[CONF_CONTROL_ENABLED] is False
            await hass.async_block_till_done()
            entry = result["result"]
            assert set_up == [entry.entry_id]
            assert entry.state is ConfigEntryState.LOADED
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


class _RecordingSocket:
    families: list[int] = []

    def __init__(self, family: int, kind: int) -> None:
        self.families.append(family)
        self._local = "2001:db8::10" if family == socket.AF_INET6 else "192.0.2.10"

    def __enter__(self) -> _RecordingSocket:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def connect(self, address: tuple[str, int]) -> None:
        return None

    def getsockname(self) -> tuple[str, int]:
        return (self._local, 40000)


def test_listen_host_detection_supports_ipv6_and_rejects_blank_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _RecordingSocket.families = []
    monkeypatch.setattr(config_flow.socket, "socket", _RecordingSocket)

    assert config_flow._detect_listen_host("2001:db8::1") == "2001:db8::10"
    assert config_flow._detect_listen_host(" 192.0.2.1 ") == "192.0.2.10"
    assert _RecordingSocket.families == [socket.AF_INET6, socket.AF_INET]
    for target in ("", "   ", "None", "proxy.example"):
        with pytest.raises(ValueError):
            config_flow._detect_listen_host(target)
    assert len(_RecordingSocket.families) == 2  # no probe for an invalid target


def _options_entry(hass: HomeAssistant, **overrides: Any) -> Any:
    entry = config_entry(
        **{
            **COMMISSIONING,
            CONF_TEMP_CORRECTION_VERSION: 2,
            CONF_BOOTSTRAP_TECHNICIAN_URL: "https://stock.example/qr",
            **overrides,
        }
    )
    hass.config_entries._entries[entry.entry_id] = entry
    return entry


async def _open_options_step(hass: HomeAssistant, entry: Any, step: str) -> dict[str, Any]:
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await options.async_configure(result["flow_id"], {"next_step_id": step})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == step
    return dict(result)


def test_options_contractor_fields_can_be_cleared(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        entry = _options_entry(hass)
        hass.config_entries.async_update_entry(entry, options=dict(CONTRACTOR))
        try:
            form = await _open_options_step(hass, entry, "contractor")
            for key, value in CONTRACTOR.items():
                marker = _marker(form, key)
                assert marker.default is vol.UNDEFINED
                assert marker.description == {"suggested_value": value}
            # The frontend omits every field the user cleared.
            result = await hass.config_entries.options.async_configure(form["flow_id"], {})
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert {key: entry.options[key] for key in CONTRACTOR} == dict.fromkeys(CONTRACTOR, "")
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


def test_options_network_switches_reverse_proxy_to_direct_tls(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        entry = _options_entry(hass)
        try:
            form = await _open_options_step(hass, entry, "network")
            proxy = _marker(form, CONF_TRUSTED_PROXY_IP)
            assert proxy.default is vol.UNDEFINED
            assert proxy.description == {"suggested_value": "192.0.2.1"}
            # Proxy address and port cleared; certificate pair supplied.
            result = await hass.config_entries.options.async_configure(
                form["flow_id"],
                {
                    CONF_DEPLOYMENT_PROFILE: DEPLOYMENT_PROFILE_DIRECT_TLS,
                    CONF_THERMOSTAT_IP: "192.0.2.23",
                    CONF_LISTEN_HOST: "192.0.2.10",
                    CONF_LISTEN_PORT: 18443,
                    CONF_API_HOSTNAME: "nuve-local.example.net",
                    CONF_CERTIFICATE: "/ssl/fullchain.pem",
                    CONF_PRIVATE_KEY: "/ssl/privkey.pem",
                },
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY, result.get("errors")
            assert entry.options[CONF_DEPLOYMENT_PROFILE] == DEPLOYMENT_PROFILE_DIRECT_TLS
            assert entry.options[CONF_TRUSTED_PROXY_IP] == ""
            assert entry.options[CONF_THERMOSTAT_HTTPS_PORT] is None

            # And back: clearing the certificate pair is equally possible.
            form = await _open_options_step(hass, entry, "network")
            assert _marker(form, CONF_CERTIFICATE).description == {
                "suggested_value": "/ssl/fullchain.pem"
            }
            result = await hass.config_entries.options.async_configure(
                form["flow_id"],
                {
                    CONF_DEPLOYMENT_PROFILE: DEPLOYMENT_PROFILE_REVERSE_PROXY,
                    CONF_THERMOSTAT_IP: "192.0.2.23",
                    CONF_TRUSTED_PROXY_IP: "192.0.2.1",
                    CONF_LISTEN_HOST: "192.0.2.10",
                    CONF_LISTEN_PORT: 18443,
                    CONF_THERMOSTAT_HTTPS_PORT: 443,
                    CONF_API_HOSTNAME: "nuve-local.example.net",
                },
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY, result.get("errors")
            assert entry.options[CONF_CERTIFICATE] == ""
            assert entry.options[CONF_PRIVATE_KEY] == ""
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


def test_options_commissioning_has_no_invalid_select_defaults(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        entry = _options_entry(hass)
        try:
            form = await _open_options_step(hass, entry, "commissioning")
            firmware = _marker(form, CONF_BOOTSTRAP_FIRMWARE_VERSION)
            assert firmware.default is vol.UNDEFINED
            assert firmware.description == {"suggested_value": "1.5.8"}
            assert _marker(form, CONF_TEMP_CORRECTION_VERSION).description == {
                "suggested_value": "2"
            }
            # Clearing the technician URL records the attested empty stock URL.
            result = await hass.config_entries.options.async_configure(
                form["flow_id"], COMMISSIONING
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert entry.options[CONF_BOOTSTRAP_TECHNICIAN_URL] == ""
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


def _write_logo(path: Path) -> None:
    Image.new("RGBA", (750, 375), (10, 20, 30, 255)).save(path, format="PNG")


def test_contractor_details_require_a_logo_and_a_thermostat_https_authority(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path / "config")
        logo = tmp_path / "logo.png"
        _write_logo(logo)
        base = {
            **config_entry().data,
            **CONTRACTOR,
            CONF_CONTRACTOR_LOGO_PATH: str(logo),
        }

        async def load(config: dict[str, Any]) -> tuple[bytes | None, bool]:
            runtime = NuveRuntime(serial=SERIAL)
            loaded = await integration._async_load_contractor_logo(hass, config, runtime)
            return loaded, runtime.contractor_info_ready

        try:
            loaded, ready = await load(base)
            assert loaded is not None and ready is True

            # Without a thermostat-facing port the details would 404.
            loaded, ready = await load({**base, CONF_THERMOSTAT_HTTPS_PORT: None})
            assert loaded is None and ready is False
            assert "thermostat-facing HTTPS port" in caplog.text

            caplog.clear()
            with caplog.at_level(logging.WARNING):
                missing = {**base, CONF_CONTRACTOR_LOGO_PATH: str(tmp_path / "missing.png")}
                loaded, ready = await load(missing)
            assert loaded is None and ready is False
            assert "unavailable or invalid: contractor logo must be an existing" in caplog.text

            # Partial details are simply not configured: no warning at all.
            caplog.clear()
            loaded, ready = await load({**base, CONF_CONTRACTOR_PHONE: ""})
            assert loaded is None and ready is False
            assert caplog.text == ""
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


def test_removing_an_entry_deletes_its_private_baselines(tmp_path: Path) -> None:
    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        entry = config_entry()
        other = config_entry()
        try:
            stores = {
                item.entry_id: Store[dict[str, Any]](
                    hass, 1, f"{DOMAIN}.{item.entry_id}.baselines", private=True
                )
                for item in (entry, other)
            }
            for store in stores.values():
                await store.async_save({"settings": {"system": {"wifiName": "synthetic"}}})
            paths = {entry_id: Path(store.path) for entry_id, store in stores.items()}
            assert all(path.exists() for path in paths.values())

            await integration.async_remove_entry(hass, entry)  # type: ignore[arg-type]
            assert not paths[entry.entry_id].exists()
            assert paths[other.entry_id].exists()
            # Removing again (file already gone) is harmless.
            await integration.async_remove_entry(hass, entry)  # type: ignore[arg-type]
        finally:
            await async_stop_hass(hass)

    asyncio.run(scenario())


def test_repair_manager_start_failure_stops_the_started_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    runtimes: list[NuveRuntime] = []

    class Store:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def async_load(self, *, serial: str) -> dict[str, Any]:
            return {}

    class Server:
        def __init__(self, **kwargs: Any) -> None:
            runtimes.append(kwargs["runtime"])

        async def async_start(self) -> None:
            events.append("server_started")

        async def async_stop(self) -> None:
            events.append("server_stopped")

    class Repairs:
        def __init__(self, *args: Any) -> None:
            pass

        def start(self) -> None:
            raise RuntimeError("repairs could not subscribe")

        def shutdown(self) -> None:
            events.append("repairs_shutdown")

    async def scenario() -> None:
        hass = await async_start_hass(tmp_path)
        monkeypatch.setattr(integration, "NuveBaselineStore", Store)
        monkeypatch.setattr(integration, "NuveApiServer", Server)
        monkeypatch.setattr(integration, "NuveRepairManager", Repairs)

        async def forward(entry: Any, platforms: list[str]) -> None:
            events.append("platforms")

        monkeypatch.setattr(hass.config_entries, "async_forward_entry_setups", forward)
        entry = config_entry()
        hass.config_entries._entries[entry.entry_id] = entry
        try:
            with pytest.raises(RuntimeError, match="repairs could not subscribe"):
                await integration.async_setup_entry(hass, entry)  # type: ignore[arg-type]
            assert events == ["server_started", "platforms", "repairs_shutdown", "server_stopped"]
        finally:
            await async_stop_hass(hass, *runtimes)

    asyncio.run(scenario())


def test_blank_contractor_url_echoes_the_stock_technician_url() -> None:
    async def scenario() -> None:
        runtime = await ready_runtime()
        try:
            stock = runtime.bootstrap_technician_url
            for override in (None, ""):
                runtime.contractor_url = override
                assert runtime._effective_technician_url() == stock
                response = await runtime.async_get_settings_response(
                    requested_at=runtime.state.last_seen
                )
                assert response["qr_url"] == stock
            runtime.contractor_url = "https://contractor.example/qr"
            assert runtime._effective_technician_url() == "https://contractor.example/qr"
            # A stock URL commissioning verified as empty still echoes empty.
            runtime.contractor_url = ""
            runtime.bootstrap_technician_url = ""
            assert runtime._effective_technician_url() == ""
        finally:
            await runtime.async_shutdown()

    asyncio.run(scenario())
