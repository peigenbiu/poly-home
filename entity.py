"""实体基类。

只有「空调 / 地暖 / 新风」这三类放宽可用性（见 climate.py、fan.py 里的 available），
开关、传感器等其它实体保持原来的判断，一个字没改。
"""

from __future__ import annotations

from typing import Any

from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import PolyCoordinator


class PolyEntity(CoordinatorEntity[PolyCoordinator]):
    _attr_has_entity_name = True

    def __init__(self, coordinator: PolyCoordinator, device_id: int, suffix: str) -> None:
        super().__init__(coordinator)
        self._device_id = device_id
        self._attr_unique_id = f"{coordinator.host_sn}_{device_id}_{suffix}"
        # 「见过就记住」用的标记，只有空调/地暖/新风会用到
        self._ever_seen = bool(
            (coordinator.data or {}).get(device_id)
            or (getattr(coordinator, "_meta", None) or {}).get(device_id)
        )

    @property
    def _device(self) -> dict[str, Any]:
        return (self.coordinator.data or {}).get(self._device_id, {})

    @property
    def _props(self) -> dict[str, Any]:
        return self._device.get("properties") or {}

    @property
    def available(self) -> bool:
        """原来的判断，开关/传感器继续用这套。"""
        if not super().available:
            return False
        device = (self.coordinator.data or {}).get(self._device_id)
        if not device:
            return False
        return device.get("deviceOnlineState", 1) != 0

    def _available_by_last_known(self) -> bool:
        """空调/地暖/新风专用：不看在线标志，见过就可用。

        网关整机读取时会带 deviceOnlineState。灯具一直是 1，
        但 3h1 空调、地暖、新风会在「待机 / 485 总线空闲 / 刚上电」时报 0，
        用它当开关就会误判"不可用"；重载集成后重读一次拿到 1 又恢复。
        """
        device = (self.coordinator.data or {}).get(self._device_id)
        if device:
            self._ever_seen = True
            return True
        return self._ever_seen

    @property
    def device_info(self) -> DeviceInfo:
        device = self._device
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self.coordinator.host_sn}_{self._device_id}")},
            name=device.get("deviceName") or f"设备 {self._device_id}",
            manufacturer="保利智家",
            model=device.get("deviceModel"),
            sw_version=device.get("softwareVersion"),
            suggested_area=device.get("roomName") or None,
        )


def to_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
