"""A real Home Assistant core for entity, service, and flow integration tests.

The suite does not depend on the pytest-homeassistant plugin. This harness
boots the pieces of Core those tests exercise for real: the loader (which
discovers this repository's ``custom_components``), the entity/device/issue
registries, translations, the entity domain components and their services,
and an ``EntityPlatform`` bound to a real ``ConfigEntry``. Entities are then
added, written to the state machine, and driven through
``hass.services.async_call`` exactly as in a running instance.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from homeassistant import bootstrap, loader
from homeassistant.config_entries import SOURCE_USER, ConfigEntries, ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.setup import async_setup_component
from homeassistant.util.unit_system import METRIC_SYSTEM, UnitSystem

from custom_components.nuve_local.commands import validated_auto_changes, validated_settings_changes
from custom_components.nuve_local.const import (
    CONF_API_HOSTNAME,
    CONF_DEPLOYMENT_PROFILE,
    CONF_LISTEN_HOST,
    CONF_LISTEN_PORT,
    CONF_SERIAL,
    CONF_THERMOSTAT_HTTPS_PORT,
    CONF_THERMOSTAT_IP,
    CONF_TRUSTED_PROXY_IP,
    DEPLOYMENT_PROFILE_REVERSE_PROXY,
    DOMAIN,
)
from custom_components.nuve_local.data import NuveRuntimeData
from custom_components.nuve_local.runtime import NuveRuntime

SERIAL = "00-000-000000"
_LOGGER = logging.getLogger(__name__)


async def async_start_hass(config_dir: Path, *, units: UnitSystem = METRIC_SYSTEM) -> HomeAssistant:
    """Return a Core with registries, translations and the loader initialized."""

    hass = HomeAssistant(str(config_dir))
    hass.config.units = units
    hass.config.skip_pip = True
    hass.config_entries = ConfigEntries(hass, {})
    loader.async_setup(hass)
    assert await bootstrap.async_load_base_functionality(hass)
    return hass


def config_entry(**overrides: Any) -> ConfigEntry:
    """Return one real reverse-proxy config entry with synthetic addressing."""

    data: dict[str, Any] = {
        CONF_SERIAL: SERIAL,
        CONF_THERMOSTAT_IP: "192.0.2.23",
        CONF_API_HOSTNAME: "nuve-local.example.net",
        CONF_LISTEN_HOST: "127.0.0.1",
        CONF_LISTEN_PORT: 18443,
        CONF_DEPLOYMENT_PROFILE: DEPLOYMENT_PROFILE_REVERSE_PROXY,
        CONF_TRUSTED_PROXY_IP: "192.0.2.1",
        CONF_THERMOSTAT_HTTPS_PORT: 443,
    }
    data.update(overrides)
    kwargs: dict[str, Any] = {
        "data": data,
        "domain": DOMAIN,
        "minor_version": 1,
        "options": {},
        "source": SOURCE_USER,
        "title": "Nuve Samo",
        "unique_id": data[CONF_SERIAL],
        "version": 3,
    }
    signature = inspect.signature(ConfigEntry.__init__)
    if "discovery_keys" in signature.parameters:
        kwargs["discovery_keys"] = MappingProxyType({})
    if "subentries_data" in signature.parameters:
        kwargs["subentries_data"] = None
    return ConfigEntry(**kwargs)


class _IdleServer:
    """The listener is outside these tests; entities only read its state."""

    is_running = True

    async def async_stop(self) -> None:
        return None


def attach_entry(hass: HomeAssistant, runtime: NuveRuntime, **overrides: Any) -> ConfigEntry:
    """Register a config entry whose runtime data is ``runtime``."""

    entry = config_entry(**overrides)
    hass.config_entries._entries[entry.entry_id] = entry
    entry.runtime_data = NuveRuntimeData(runtime=runtime, server=_IdleServer())  # type: ignore[arg-type]
    return entry


async def async_mount(
    hass: HomeAssistant,
    entry: ConfigEntry,
    domain: str,
    entities: Iterable[Entity] | None = None,
    *,
    enable_all: bool = False,
) -> dict[str, Entity]:
    """Add entities to the state machine through a real config-entry platform.

    With ``entities`` omitted, the integration's own ``async_setup_entry`` for
    ``domain`` supplies them, as Home Assistant would. The domain component is
    set up first so its entity services (``climate.set_temperature`` and so on)
    are registered. ``enable_all`` pre-registers disabled-by-default entities as
    enabled, as a user enabling them in the UI would. Returns the added
    entities keyed by entity_id.
    """

    assert await async_setup_component(hass, domain, {})
    platform = EntityPlatform(
        hass=hass,
        logger=_LOGGER,
        domain=domain,
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry
    await platform.platform_data.async_load_translations()
    if entities is None:
        module = __import__(f"custom_components.{DOMAIN}.{domain}", fromlist=["async_setup_entry"])
        collected: list[Entity] = []
        await module.async_setup_entry(hass, entry, collected.extend)
        entities = collected
    entities = list(entities)
    if enable_all:
        registry = er.async_get(hass)
        for entity in entities:
            if entity.unique_id is not None and not entity.entity_registry_enabled_default:
                registry.async_get_or_create(
                    domain,
                    DOMAIN,
                    entity.unique_id,
                    config_entry=entry,
                    suggested_object_id=entity.unique_id,
                    disabled_by=None,
                )
    await platform.async_add_entities(entities)
    await hass.async_block_till_done()
    return dict(platform.entities)


def entity_id_for(hass: HomeAssistant, domain: str, key: str) -> str:
    """Return the registered entity_id of one description key."""

    entity_id = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"{SERIAL}_{key}")
    assert entity_id is not None, key
    return entity_id


def record_runtime_requests(
    monkeypatch: pytest.MonkeyPatch, runtime: NuveRuntime
) -> list[tuple[str, dict[str, Any]]]:
    """Record each entity request after the runtime's own validators accepted it.

    Used where a test sweeps many service calls and only the entity-to-runtime
    boundary matters; end-to-end tests drive the real runtime instead.
    """

    requests: list[tuple[str, dict[str, Any]]] = []

    def recorder(
        kind: str, validator: Callable[[dict[str, Any]], dict[str, Any]]
    ) -> Callable[[NuveRuntime, dict[str, Any]], Awaitable[None]]:
        async def record(self: NuveRuntime, changes: dict[str, Any]) -> None:
            assert self is runtime
            requests.append((kind, validator(changes)))

        return record

    # The runtime uses __slots__, so the recorder replaces the class methods for
    # one test only; monkeypatch restores them afterwards.
    monkeypatch.setattr(
        NuveRuntime,
        "async_request_settings_change",
        recorder("settings", validated_settings_changes),
    )
    monkeypatch.setattr(
        NuveRuntime, "async_request_auto_mode_change", recorder("auto", validated_auto_changes)
    )
    return requests


async def async_stop_hass(hass: HomeAssistant, *runtimes: NuveRuntime) -> None:
    """Stop owned runtimes, then Core."""

    for runtime in runtimes:
        await runtime.async_shutdown()
    await hass.async_block_till_done()
    await hass.async_stop(force=True)
