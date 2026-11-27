"""只有开关属性的设备（继电器面板等）。"""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .climate import is_climate
from .coordinator import PolyCoordinator
from .entity import PolyEntity
from .fan import is_fan


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: PolyCoordinator = entry.runtime_data
    entities = []
    for device_id, device in (coordinator.data or {}).items():
        props = device.get("properties") or {}
        if "powerSwitch" not in props:
            continue
        # mainDeviceFlag=1 是物理面板本体（双开/三开零火开关），它不接受
        # deviceControl，点了会 10 秒超时；真正可控的是它下面的通道（flag=2）。
        if device.get("mainDeviceFlag") == 1:
            continue
        # 空调/地暖归 climate，新风归 fan，别重复出开关
        if is_climate(device) or is_fan(device):
            continue
        entities.append(PolySwitch(coordinator, device_id))
    async_add_entities(entities)


class PolySwitch(PolyEntity, SwitchEntity):
    _attr_name = None

    def __init__(self, coordinator: PolyCoordinator, device_id: int) -> None:
        super().__init__(coordinator, device_id, "switch")

    @property
    def is_on(self) -> bool:
        return self._props.get("powerSwitch") == "on"

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "on"})

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_control(self._device_id, {"powerSwitch": "off"})
