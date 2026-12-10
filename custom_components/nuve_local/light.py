"""Automation-ready control of the Nuve display backlight."""

from __future__ import annotations

import math
from typing import Any, ClassVar

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,  # pyright: ignore[reportPrivateImportUsage]
    ATTR_HS_COLOR,  # pyright: ignore[reportPrivateImportUsage]
    LightEntity,
)
from homeassistant.components.light.const import ColorMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .data import NuveConfigEntry
from .entity import NuveEntity
from .runtime import NuveRuntime

# Firmware fixed-shade hue #FF8200. Shade indices 0..4 render this hue at
# saturation index / 4; index 5 is the stored free hue at full saturation.
FIXED_SHADE_HUE = 30.58823529411765
FREE_COLOR_SHADE = 5
FIXED_SHADE_STEP = 25.0
# Home Assistant rounds hs_color state attributes to three decimals, so a scene
# that captured the fixed hue restores it within this tolerance.
_FIXED_HUE_TOLERANCE = 0.01


def _is_fixed_hue(hue: float) -> bool:
    return math.isclose(hue % 360.0, FIXED_SHADE_HUE, abs_tol=_FIXED_HUE_TOLERANCE)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NuveConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Nuve display-backlight light entity."""

    async_add_entities([NuveDisplayBacklight(entry.runtime_data.runtime)])


class NuveDisplayBacklight(NuveEntity, LightEntity):
    """Saved backlight model with its exact discrete-saturation behavior."""

    _attr_translation_key = "display_backlight"
    _attr_supported_color_modes: ClassVar[set[ColorMode]] = {ColorMode.HS}
    _attr_color_mode = ColorMode.HS

    def __init__(self, runtime: NuveRuntime) -> None:
        super().__init__(runtime)
        self._attr_unique_id = f"{runtime.serial}_display_backlight"

    @property
    def _backlight(self) -> dict[str, Any] | None:
        return self._runtime.settings_section("backlight")

    @property
    def available(self) -> bool:
        return super().available and self._backlight is not None

    @property
    def is_on(self) -> bool | None:
        value = self._backlight
        return value.get("on") if value is not None and isinstance(value.get("on"), bool) else None

    @property
    def brightness(self) -> int | None:
        value = self._backlight
        brightness = value.get("value") if value is not None else None
        if isinstance(brightness, bool) or not isinstance(brightness, (int, float)):
            return None
        return round(float(brightness) * 255)

    @property
    def hs_color(self) -> tuple[float, float] | None:
        value = self._backlight
        if value is None:
            return None
        shade_index = value.get("shadeIndex")
        hue = value.get("hue")
        if (
            isinstance(shade_index, bool)
            or not isinstance(shade_index, int)
            or isinstance(hue, bool)
            or not isinstance(hue, (int, float))
        ):
            return None
        if shade_index < FREE_COLOR_SHADE:
            return (FIXED_SHADE_HUE, shade_index * FIXED_SHADE_STEP)
        # Full-saturation color at exactly the fixed hue would render, and
        # project, identically to white_100; async_turn_on keeps index 5 for it.
        return (float(hue) * 360.0, 100.0)

    async def async_turn_on(self, **kwargs: Any) -> None:
        changes: dict[str, Any] = {"on": True}
        if ATTR_BRIGHTNESS in kwargs:
            brightness = kwargs[ATTR_BRIGHTNESS]
            if (
                isinstance(brightness, bool)
                or not isinstance(brightness, int | float)
                or not math.isfinite(float(brightness))
                or not 0 <= float(brightness) <= 255
            ):
                self._raise_invalid_value()
            changes["value"] = float(brightness) / 255.0
        if ATTR_HS_COLOR in kwargs:
            color = kwargs[ATTR_HS_COLOR]
            if not isinstance(color, tuple | list) or len(color) != 2:
                self._raise_invalid_value()
            hue, saturation = color
            if (
                isinstance(hue, bool)
                or not isinstance(hue, int | float)
                or not math.isfinite(float(hue))
                or not 0 <= float(hue) <= 360
                or isinstance(saturation, bool)
                or not isinstance(saturation, int | float)
                or not math.isfinite(float(saturation))
                or not 0 <= float(saturation) <= 100
            ):
                self._raise_invalid_value()
            changes.update(self._shade_changes(float(hue), float(saturation)))
        await self._run_control(self._runtime.async_request_settings_change({"backlight": changes}))

    def _shade_changes(self, hue: float, saturation: float) -> dict[str, Any]:
        """Map one HS request onto the six discrete firmware shades.

        Saturation selects the nearest fixed step. At full saturation the hue
        decides: the fixed hue is white_100 (index 4) and any other hue is the
        free color (index 5). A free color already showing the fixed hue keeps
        index 5, so capturing and restoring either state preserves its index.
        """

        step = round(saturation / FIXED_SHADE_STEP)
        if step < FREE_COLOR_SHADE - 1:
            return {"shadeIndex": step}
        if _is_fixed_hue(hue):
            current = self._backlight or {}
            current_hue = current.get("hue")
            keeps_free_color = (
                current.get("shadeIndex") == FREE_COLOR_SHADE
                and isinstance(current_hue, int | float)
                and not isinstance(current_hue, bool)
                and _is_fixed_hue(float(current_hue) * 360.0)
            )
            if not keeps_free_color:
                return {"shadeIndex": FREE_COLOR_SHADE - 1}
        return {"hue": (hue % 360.0) / 360.0, "shadeIndex": FREE_COLOR_SHADE}

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._run_control(
            self._runtime.async_request_settings_change({"backlight": {"on": False}})
        )

    @staticmethod
    def _raise_invalid_value() -> None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_display_option",
        )
