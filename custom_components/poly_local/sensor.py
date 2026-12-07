"""数值与状态传感器：温度、电量、PM2.5、CO2、甲醛、滤网。"""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import PolyCoordinator
from .entity import PolyEntity, to_float

# key -> (名称, 设备类别, 单位, state_class)
NUMERIC_SPECS: dict[str, tuple[str, Any, str | None, Any]] = {
    "currentTemperature": (
        "温度",
        SensorDeviceClass.TEMPERATURE,
        UnitOfTemperature.CELSIUS,
        SensorStateClass.MEASUREMENT,
    ),
    "batteryPercentage": (
        "电量",
        SensorDeviceClass.BATTERY,
        PERCENTAGE,
        SensorStateClass.MEASUREMENT,
    ),
    "pm25": ("PM2.5", getattr(SensorDeviceClass, "PM25", None), "µg/m³", SensorStateClass.MEASUREMENT),
    "co2": ("CO₂", getattr(SensorDeviceClass, "CO2", None), "ppm", SensorStateClass.MEASUREMENT),
    "formaldehyde": ("甲醛", None, "mg/m³", SensorStateClass.MEASUREMENT),
}

TEXT_SPECS: dict[str, tuple[str, str]] = {
    "filterStatus": ("滤网状态", "mdi:air-filter"),
}


def _should_skip_temperature(device: dict[str, Any]) -> bool:
    """有 targetTemperature 的设备由 climate 负责，不再重复出温度传感器。"""
    return "targetTemperature" in (device.get("properties") or {})


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: PolyCoordinator = entry.runtime_data
    entities: list[SensorEntity] = []
    for device_id, device in (coordinator.data or {}).items():
        props = device.get("properties") or {}
        for key, spec in NUMERIC_SPECS.items():
            if key not in props:
                continue
            if key == "currentTemperature" and _should_skip_temperature(device):
                continue
            entities.append(PolyNumericSensor(coordinator, device_id, key, spec))
        for key, spec in TEXT_SPECS.items():
            if key in props:
                entities.append(PolyTextSensor(coordinator, device_id, key, spec))
    async_add_entities(entities)


class PolyNumericSensor(PolyEntity, SensorEntity):
    def __init__(
        self,
        coordinator: PolyCoordinator,
        device_id: int,
        key: str,
        spec: tuple[str, Any, str | None, Any],
    ) -> None:
        super().__init__(coordinator, device_id, key)
        self._key = key
        name, device_class, unit, state_class = spec
        self._attr_name = name
        if device_class is not None:
            self._attr_device_class = device_class
        if unit is not None:
            self._attr_native_unit_of_measurement = unit
        if state_class is not None:
            self._attr_state_class = state_class

    @property
    def native_value(self):
        return to_float(self._props.get(self._key))


class PolyTextSensor(PolyEntity, SensorEntity):
    def __init__(
        self,
        coordinator: PolyCoordinator,
        device_id: int,
        key: str,
        spec: tuple[str, str],
    ) -> None:
        super().__init__(coordinator, device_id, key)
        self._key = key
        name, icon = spec
        self._attr_name = name
        self._attr_icon = icon

    @property
    def native_value(self):
        value = self._props.get(self._key)
        return str(value) if value not in (None, "") else None
