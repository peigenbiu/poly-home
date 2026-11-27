"""新风机：开关 + 低/中/高。"""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PolyCoordinator
from .entity import PolyEntity

# 网关的取值 -> 界面上显示的名字
SPEED_TO_PRESET = {"low": "低", "mid": "中", "medium": "中", "high": "高"}
PRESET_TO_SPEED = {"低": "low", "中": "mid", "高": "high"}


def is_fan(device: dict[str, Any]) -> bool:
    props = device.get("properties") or {}
    return "windSpeed" in props and "targetTemperature" not in props


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: PolyCoordinator = entry.runtime_data
    async_add_entities(
        PolyFan(coordinator, device_id)
        for device_id, device in (coordinator.data or {}).items()
        if is_fan(device)
    )


class PolyFan(PolyEntity, FanEntity):
    _attr_name = None
    _attr_preset_modes = ["低", "中", "高"]
    _attr_supported_features = (
        FanEntityFeature.PRESET_MODE
        | FanEntityFeature.TURN_ON
        | FanEntityFeature.TURN_OFF
    )

    def __init__(self, coordinator: PolyCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, "fan")

    @property
    def available(self) -> bool:
        """新风专用：不看 deviceOnlineState，见过就可用（偶发报 0 不该让卡片变灰）。"""
        return self._available_by_last_known()

    @property
    def is_on(self) -> bool:
        return self._props.get("powerSwitch") == "on"

    @property
    def preset_mode(self) -> str | None:
        return SPEED_TO_PRESET.get(str(self._props.get("windSpeed")))

    async def async_turn_on(self, preset_mode: str | None = None, **kwargs: Any) -> None:
        payload: dict[str, Any] = {"powerSwitch": "on"}
        if preset_mode and preset_mode in PRESET_TO_SPEED:
            payload["windSpeed"] = PRESET_TO_SPEED[preset_mode]
        await self.coordinator.async_control(self._device_id, payload)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "off"})

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        await self.coordinator.async_control(
            self._device_id,
            {"powerSwitch": "on", "windSpeed": PRESET_TO_SPEED.get(preset_mode, "low")},
        )
