"""空调与地暖。

判定依据是属性而不是 devicesType：
- 有 targetTemperature -> 可以设温度，做成 climate
- 另外有 thermostatMode -> 制冷/制热/送风/内循环/自动
- 只有 targetTemperature 没有模式（地暖）-> 只给 off / heat

新风机没有温度，归 fan.py 处理。
"""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PolyCoordinator
from .entity import PolyEntity, to_float

MODE_TO_HA = {
    "cool": HVACMode.COOL,
    "heat": HVACMode.HEAT,
    "fan": HVACMode.FAN_ONLY,
    "innerLoop": HVACMode.DRY,
    "auto": HVACMode.AUTO,
    "dry": HVACMode.DRY,
}
HA_TO_MODE = {
    HVACMode.COOL: "cool",
    HVACMode.HEAT: "heat",
    HVACMode.FAN_ONLY: "fan",
    HVACMode.DRY: "innerLoop",
    HVACMode.AUTO: "auto",
}

FAN_TO_HA = {"low": "低", "mid": "中", "medium": "中", "high": "高", "auto": "自动"}
HA_TO_FAN = {"低": "low", "中": "mid", "高": "high", "自动": "auto"}

FULL_MODES = [
    HVACMode.OFF,
    HVACMode.COOL,
    HVACMode.HEAT,
    HVACMode.FAN_ONLY,
    HVACMode.DRY,
    HVACMode.AUTO,
]
HEAT_ONLY_MODES = [HVACMode.OFF, HVACMode.HEAT]


def is_climate(device: dict[str, Any]) -> bool:
    return "targetTemperature" in (device.get("properties") or {})


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: PolyCoordinator = entry.runtime_data
    async_add_entities(
        PolyClimate(coordinator, device_id)
        for device_id, device in (coordinator.data or {}).items()
        if is_climate(device)
    )


class PolyClimate(PolyEntity, ClimateEntity):
    _attr_name = None
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_min_temp = 16
    _attr_max_temp = 30
    _attr_target_temperature_step = 1
    _attr_fan_modes = ["低", "中", "高", "自动"]

    def __init__(self, coordinator: PolyCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, "climate")
        props = self._props
        self._has_mode = "thermostatMode" in props or "thermostatMode" in (
            (coordinator.data or {}).get(device_id, {}).get("deviceModel") or ""
        )
        self._attr_hvac_modes = FULL_MODES if "thermostatMode" in props else HEAT_ONLY_MODES
        # TURN_ON / TURN_OFF 必须声明，否则 HA 卡片上的电源按钮是禁用的
        features = (
            ClimateEntityFeature.TARGET_TEMPERATURE
            | ClimateEntityFeature.TURN_ON
            | ClimateEntityFeature.TURN_OFF
        )
        if "windSpeed" in props:
            features |= ClimateEntityFeature.FAN_MODE
        self._attr_supported_features = features

    @property
    def available(self) -> bool:
        """空调 / 地暖专用：不看 deviceOnlineState，见过就可用。

        这几类设备在待机、485 总线空闲、刚上电时网关会报 deviceOnlineState=0，
        旧判断会让卡片变"不可用"，重载集成后又恢复。这里不再拿它做判断。
        """
        return self._available_by_last_known()

    @property
    def hvac_modes(self):
        return FULL_MODES if self._has_mode else self._attr_hvac_modes

    @property
    def current_temperature(self) -> float | None:
        return to_float(self._props.get("currentTemperature"))

    @property
    def target_temperature(self) -> float | None:
        return to_float(self._props.get("targetTemperature"))

    @property
    def hvac_mode(self) -> HVACMode:
        if self._props.get("powerSwitch") != "on":
            return HVACMode.OFF
        mode = self._props.get("thermostatMode")
        if mode is None:
            return HVACMode.HEAT
        return MODE_TO_HA.get(str(mode), HVACMode.COOL)

    @property
    def fan_mode(self) -> str | None:
        return FAN_TO_HA.get(str(self._props.get("windSpeed")))

    async def _ensure_on(self) -> None:
        """3h1 空调只接受单独的开机指令：带其他属性一起发就不启动。"""
        if self._props.get("powerSwitch") == "on":
            return
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "on"})
        await asyncio.sleep(2.5)

    async def async_turn_on(self) -> None:
        """电源按钮：只开不换模式，设备会沿用上次的模式。"""
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "on"})

    async def async_turn_off(self) -> None:
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "off"})

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        if hvac_mode == HVACMode.OFF:
            await self.coordinator.async_control(self._device_id, {"powerSwitch": "off"})
            return
        await self._ensure_on()
        if self._has_mode:
            await self.coordinator.async_control(
                self._device_id, {"thermostatMode": HA_TO_MODE.get(hvac_mode, "cool")}
            )

    async def async_set_temperature(self, **kwargs: Any) -> None:
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return
        await self._ensure_on()
        await self.coordinator.async_control(
            self._device_id, {"targetTemperature": str(int(temperature))}
        )

    async def async_set_fan_mode(self, fan_mode: str) -> None:
        await self._ensure_on()
        await self.coordinator.async_control(
            self._device_id, {"windSpeed": HA_TO_FAN.get(fan_mode, "auto")}
        )
