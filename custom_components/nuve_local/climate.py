"""Climate entity for locally confirmed Nuve Samo state and control."""

from __future__ import annotations

import math
from typing import Any, ClassVar, Never

from homeassistant.components.climate import (
    ClimateEntity,
)
from homeassistant.components.climate.const import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.temperature import display_temp
from homeassistant.util.unit_conversion import TemperatureConverter

from .commands import (
    FAHRENHEIT_GRID,
    TemperatureGrid,
    device_temperature_grid,
    nearest_grid_stop_celsius,
    validated_command_celsius,
)
from .const import (
    DOMAIN,
    MAX_AUTO_TEMPERATURE,
    MAX_TARGET_TEMPERATURE,
    MIN_AUTO_TEMPERATURE,
    MIN_TARGET_TEMPERATURE,
    TARGET_TEMPERATURE_STEP,
)
from .data import NuveConfigEntry
from .entity import NuveEntity
from .models import NuveMode
from .runtime import NuveRuntime

NUVE_TO_HA_MODE: dict[NuveMode, HVACMode] = {
    NuveMode.COOL: HVACMode.COOL,
    NuveMode.HEAT: HVACMode.HEAT,
    NuveMode.AUTO: HVACMode.HEAT_COOL,
    NuveMode.OFF: HVACMode.OFF,
}

HA_TO_NUVE_MODE: dict[HVACMode, NuveMode] = {
    HVACMode.COOL: NuveMode.COOL,
    HVACMode.HEAT: NuveMode.HEAT,
    HVACMode.HEAT_COOL: NuveMode.AUTO,
    HVACMode.OFF: NuveMode.OFF,
}

NUVE_TO_HA_FAN_MODE = {0: "auto", 1: "on", 2: "off"}
HA_TO_NUVE_FAN_MODE = {value: key for key, value in NUVE_TO_HA_FAN_MODE.items()}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NuveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Nuve climate entity."""

    runtime = entry.runtime_data.runtime
    async_add_entities([NuveClimate(runtime)])


class NuveClimate(NuveEntity, ClimateEntity):
    """A thermostat entity that reports and changes only confirmed local state."""

    _attr_name = None
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes: ClassVar[list[HVACMode]] = list(HA_TO_NUVE_MODE)
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        | ClimateEntityFeature.FAN_MODE
    )
    _attr_fan_modes: ClassVar[list[str]] = list(HA_TO_NUVE_FAN_MODE)

    def __init__(self, runtime: NuveRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.serial}_climate"

    @property
    def native_current_temperature(self) -> float | None:
        return self._runtime.state.current_temperature

    @property
    def _uses_fahrenheit(self) -> bool:
        """Return whether Home Assistant presents and submits Fahrenheit."""

        hass = getattr(self, "hass", None)
        return (
            hass is not None and hass.config.units.temperature_unit == UnitOfTemperature.FAHRENHEIT
        )

    @property
    def _command_grid(self) -> tuple[TemperatureGrid, ...]:
        """Return the device's own slider grid, from its ``temperatureUnit``.

        The wire setpoint follows the thermostat's display unit: whole
        Fahrenheit only when the device itself shows Fahrenheit (1), and the
        live-proven whole-Celsius grid otherwise (0 or unknown).
        """

        return device_temperature_grid(self._runtime.setting("settings", "temperatureUnit"))

    @property
    def _display_matches_grid(self) -> bool:
        """Return whether HA's display unit is the device grid's unit."""

        return self._uses_fahrenheit == (self._command_grid == FAHRENHEIT_GRID)

    @property
    def target_temperature_step(self) -> float:
        """Step one device grid stop in Home Assistant's display unit."""

        if self._display_matches_grid:
            return TARGET_TEMPERATURE_STEP
        # Whole Celsius is 1.8 F apart; whole Fahrenheit is 5/9 C apart. Either
        # step moves a displayed stop onto the next device stop when snapped.
        return _CELSIUS_STOP_IN_FAHRENHEIT if self._uses_fahrenheit else _FAHRENHEIT_STOP_IN_CELSIUS

    def _firmware_range(self) -> tuple[float, float]:
        if self.hvac_mode == HVACMode.HEAT_COOL:
            return MIN_AUTO_TEMPERATURE, MAX_AUTO_TEMPERATURE
        return MIN_TARGET_TEMPERATURE, MAX_TARGET_TEMPERATURE

    @property
    def min_temp(self) -> float:
        """Expose the lowest firmware-range stop on the device grid.

        On a Fahrenheit device, 18 C (64.4 F) is not a stop: the first one is
        65 F, computed with Home Assistant's own converter so its service range
        check compares identical floats. When Home Assistant displays the other
        unit, the stop is exposed as its displayed (rounded) value, which the
        service then snaps back onto the device's nearest in-range stop.
        """

        return self._range_stop(self._firmware_range()[0], upward=True)

    @property
    def max_temp(self) -> float:
        """Expose the highest firmware-range stop on the device grid."""

        return self._range_stop(self._firmware_range()[1], upward=False)

    def _range_stop(self, bound: float, *, upward: bool) -> float:
        if self._command_grid == FAHRENHEIT_GRID:
            fahrenheit = _to_fahrenheit(bound)
            stop = (
                math.ceil(fahrenheit - _STOP_TOLERANCE)
                if upward
                else math.floor(fahrenheit + _STOP_TOLERANCE)
            )
            celsius = _to_celsius(stop)
        else:
            celsius = float(
                math.ceil(bound - _STOP_TOLERANCE)
                if upward
                else math.floor(bound + _STOP_TOLERANCE)
            )
        hass = getattr(self, "hass", None)
        if self._display_matches_grid or hass is None:
            return celsius
        shown = display_temp(hass, celsius, UnitOfTemperature.CELSIUS, self.precision)
        if shown is None:
            return celsius
        return _to_celsius(shown) if self._uses_fahrenheit else float(shown)

    @property
    def current_humidity(self) -> float | None:
        return self._runtime.state.current_humidity

    @property
    def native_target_temperature(self) -> float | None:
        if self.hvac_mode == HVACMode.HEAT_COOL:
            return None
        requested = self._runtime.requested_target_temperature
        return requested if requested is not None else self._runtime.state.target_temperature

    @property
    def native_target_temperature_low(self) -> float | None:
        return (
            self._runtime.state.auto_temperature_low
            if self.hvac_mode == HVACMode.HEAT_COOL
            else None
        )

    @property
    def native_target_temperature_high(self) -> float | None:
        return (
            self._runtime.state.auto_temperature_high
            if self.hvac_mode == HVACMode.HEAT_COOL
            else None
        )

    @property
    def hvac_mode(self) -> HVACMode | None:
        mode = self._runtime.state.mode
        return NUVE_TO_HA_MODE.get(mode) if mode is not None else None

    @property
    def hvac_action(self) -> HVACAction | None:
        state = self._runtime.state
        if state.cooling_stage is not None and state.cooling_stage > 0:
            return HVACAction.COOLING
        if state.heating_stage is not None and state.heating_stage > 0:
            return HVACAction.HEATING
        if state.mode == NuveMode.OFF:
            return HVACAction.OFF
        if state.fan_active is True:
            return HVACAction.FAN
        if (
            state.mode is not None
            and state.cooling_stage == 0
            and state.heating_stage == 0
            and state.fan_active is False
        ):
            return HVACAction.IDLE
        return None

    @property
    def fan_mode(self) -> str | None:
        fan_mode = self._runtime.fan_mode
        return NUVE_TO_HA_FAN_MODE.get(fan_mode) if fan_mode is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        state = self._runtime.state
        return {
            "control_enabled": self._runtime.control_enabled,
            "control_ready": self._runtime.control_ready,
            "control_block_reason": self._runtime.control_block_reason,
            "control_status": self._runtime.command_status,
            "requested_target_temperature": self._runtime.requested_target_temperature,
            "confirmed_target_temperature": state.target_temperature,
            "nuve_mode": int(state.mode) if state.mode is not None else None,
            "cooling_stage": state.cooling_stage,
            "heating_stage": state.heating_stage,
            "fan_active": state.fan_active,
        }

    async def async_set_temperature(self, **kwargs: Any) -> None:
        requested_mode = kwargs.get(ATTR_HVAC_MODE)
        if requested_mode is not None and HVACMode(requested_mode) != self.hvac_mode:
            self._validation_error("combined_change_unsupported")

        if self.hvac_mode == HVACMode.HEAT_COOL:
            await self._async_set_auto_range(kwargs)
            return

        if ATTR_TARGET_TEMP_LOW in kwargs or ATTR_TARGET_TEMP_HIGH in kwargs:
            self._validation_error("range_requires_auto")
        if ATTR_TEMPERATURE not in kwargs:
            self._validation_error("temperature_required")
        requested = kwargs[ATTR_TEMPERATURE]
        if self._shows_current(requested, self.native_target_temperature):
            # Nothing to send, but an in-flight command, uncertainty, disabled
            # control or active schedule must still surface as an error rather
            # than as a silent success.
            await self._run_control(self._runtime.async_assert_control_ready("settings"))
            return
        temperature = self._validated_command(
            requested,
            minimum=MIN_TARGET_TEMPERATURE,
            maximum=MAX_TARGET_TEMPERATURE,
            error_key="invalid_temperature",
        )
        await self._run_control(self._runtime.async_request_settings_change({"temp": temperature}))

    async def _async_set_auto_range(self, kwargs: dict[str, Any]) -> None:
        """Change only the Auto bounds the user actually moved.

        Home Assistant's frontend submits both bounds after rounding them to the
        displayed precision. A bound that still shows its current value keeps the
        exact device-originated number (for example a Fahrenheit-derived
        23.333... C on a Celsius instance) instead of being re-validated as new
        input or nudged onto Home Assistant's grid.
        """

        if ATTR_TEMPERATURE in kwargs:
            self._validation_error("invalid_auto_temperature")
        resolved: dict[str, float] = {}
        changes: dict[str, float] = {}
        for key, attribute, current in (
            ("auto_temp_low", ATTR_TARGET_TEMP_LOW, self.native_target_temperature_low),
            ("auto_temp_high", ATTR_TARGET_TEMP_HIGH, self.native_target_temperature_high),
        ):
            requested = kwargs.get(attribute, current)
            if requested is None:
                self._validation_error("auto_baseline_missing")
            if current is not None and self._shows_current(requested, current):
                resolved[key] = current
                continue
            resolved[key] = changes[key] = self._validated_command(
                requested,
                minimum=MIN_AUTO_TEMPERATURE,
                maximum=MAX_AUTO_TEMPERATURE,
                error_key="invalid_auto_temperature",
            )
        if resolved["auto_temp_low"] >= resolved["auto_temp_high"]:
            self._validation_error("invalid_auto_range")
        if changes:
            await self._run_control(self._runtime.async_request_auto_mode_change(changes))
        else:
            await self._run_control(self._runtime.async_assert_control_ready("auto"))

    def _shows_current(self, requested: Any, current: float | None) -> bool:
        """Return whether ``requested`` is the value Home Assistant already shows."""

        if (
            current is None
            or isinstance(requested, bool)
            or not isinstance(requested, int | float)
            or not math.isfinite(requested)
        ):
            return False
        if math.isclose(requested, current, abs_tol=1e-9):
            return True
        hass = getattr(self, "hass", None)
        if hass is None:
            return False
        precision = self.precision
        return display_temp(hass, requested, UnitOfTemperature.CELSIUS, precision) == display_temp(
            hass, current, UnitOfTemperature.CELSIUS, precision
        )

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        try:
            mode = HA_TO_NUVE_MODE[HVACMode(hvac_mode)]
        except KeyError, ValueError:
            self._validation_error("unsupported_hvac_mode")
        await self._run_control(self._runtime.async_request_settings_change({"mode_id": int(mode)}))

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        try:
            mode = HA_TO_NUVE_FAN_MODE[fan_mode]
        except KeyError:
            self._validation_error("unsupported_fan_mode")
        working_per_hour = self._runtime.fan_working_per_hour
        if working_per_hour is None:
            self._validation_error("control_not_ready")
        await self._run_control(
            self._runtime.async_request_settings_change(
                {"fan": {"mode": mode, "workingPerHour": working_per_hour}}
            )
        )

    def _validated_command(
        self, value: Any, *, minimum: float, maximum: float, error_key: str
    ) -> float:
        """Return the canonical-Celsius device-grid stop for one HA value.

        When Home Assistant displays the device's own unit, the value must be
        an exact stop. Otherwise it is snapped to the device's nearest stop.
        """

        grid = self._command_grid
        try:
            if self._display_matches_grid:
                return validated_command_celsius(
                    value, minimum=minimum, maximum=maximum, grids=grid
                )
            return nearest_grid_stop_celsius(value, minimum=minimum, maximum=maximum, grid=grid[0])
        except ValueError:
            self._validation_error(error_key)

    @staticmethod
    def _validation_error(key: str) -> Never:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


# Float slack when locating the grid stops just inside a Celsius range.
_STOP_TOLERANCE = 1e-9
# One device stop expressed in the other display unit (see target_temperature_step).
_CELSIUS_STOP_IN_FAHRENHEIT = 1.8
_FAHRENHEIT_STOP_IN_CELSIUS = 0.56


def _to_fahrenheit(celsius: float) -> float:
    return TemperatureConverter.convert(
        celsius, UnitOfTemperature.CELSIUS, UnitOfTemperature.FAHRENHEIT
    )


def _to_celsius(fahrenheit: float) -> float:
    return TemperatureConverter.convert(
        fahrenheit, UnitOfTemperature.FAHRENHEIT, UnitOfTemperature.CELSIUS
    )
