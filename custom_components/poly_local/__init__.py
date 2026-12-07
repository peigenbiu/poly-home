"""保利智家本地网关集成。"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall

from .const import DOMAIN, PLATFORMS, SERVICE_REFRESH, VERSION
from .coordinator import PolyCoordinator
from .protocol import crypto_backend

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    _LOGGER.info("保利智家 %s 启动，AES 后端：%s", VERSION, crypto_backend())
    coordinator = PolyCoordinator(hass, entry)
    try:
        await coordinator.async_connect()
        await coordinator.async_config_entry_first_refresh()
    except Exception:
        await coordinator.async_shutdown()
        raise
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    if not hass.services.has_service(DOMAIN, SERVICE_REFRESH):
        async def _handle_refresh(_call: ServiceCall) -> None:
            """手动重读一次全部设备状态。只读一次，不会开启轮询。"""
            for item in hass.config_entries.async_entries(DOMAIN):
                coord = getattr(item, "runtime_data", None)
                if coord is not None:
                    await coord.async_refresh_now("手动刷新")
                    _LOGGER.info("已按手动请求刷新一次设备状态")

        hass.services.async_register(DOMAIN, SERVICE_REFRESH, _handle_refresh)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_shutdown()
    if unloaded and not hass.config_entries.async_entries(DOMAIN):
        hass.services.async_remove(DOMAIN, SERVICE_REFRESH)
    return unloaded


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
