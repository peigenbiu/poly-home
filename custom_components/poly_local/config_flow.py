"""配置流程：一次填完，连上网关验证通过才保存。"""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .const import (
    CONF_APP_KEY,
    CONF_APP_SECRET,
    CONF_HOST,
    CONF_HOST_SN,
    CONF_PORT,
    CONF_SI,
    CONF_TOKEN,
    CONF_USER_UNIQUE,
    DEFAULT_APP_KEY,
    DEFAULT_APP_SECRET,
    DEFAULT_HOST,
    DEFAULT_PORT,
    DOMAIN,
)
from .gateway import GatewayAuthError, GatewayError, GatewayTimeout, LocalGateway

_LOGGER = logging.getLogger(__name__)

FIELDS = (CONF_HOST, CONF_PORT, CONF_HOST_SN, CONF_SI, CONF_USER_UNIQUE, CONF_TOKEN)


def _schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, DEFAULT_HOST)): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): int,
            vol.Required(CONF_HOST_SN, default=defaults.get(CONF_HOST_SN, "")): str,
            vol.Required(CONF_SI, default=defaults.get(CONF_SI, "")): str,
            vol.Required(
                CONF_USER_UNIQUE, default=defaults.get(CONF_USER_UNIQUE, "")
            ): str,
            # 可留空：留空则只做本地同步（状态最多晚 CLOUD_FALLBACK_POLL 秒）
            vol.Optional(CONF_TOKEN, default=defaults.get(CONF_TOKEN, "")): str,
        }
    )


def _probe(data: dict[str, Any]) -> str:
    gateway = LocalGateway(data)
    try:
        return gateway.start()
    finally:
        gateway.stop()


async def _async_probe(hass: HomeAssistant, data: dict[str, Any]) -> tuple[str, dict[str, str]]:
    try:
        home = await hass.async_add_executor_job(_probe, data)
    except GatewayAuthError:
        return "", {"base": "invalid_auth"}
    except (GatewayError, GatewayTimeout, OSError):
        return "", {"base": "cannot_connect"}
    return home or data[CONF_HOST_SN], {}


class PolyLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                **user_input,
                CONF_APP_KEY: DEFAULT_APP_KEY,
                CONF_APP_SECRET: DEFAULT_APP_SECRET,
            }
            title, errors = await _async_probe(self.hass, data)
            if not errors:
                await self.async_set_unique_id(data[CONF_HOST_SN], raise_on_progress=False)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(title=title, data=data)
        return self.async_show_form(
            step_id="user", data_schema=_schema(user_input or {}), errors=errors
        )

    @staticmethod
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return PolyLocalOptionsFlow()


class PolyLocalOptionsFlow(OptionsFlow):
    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        entry = self.config_entry
        defaults = {**entry.data, **entry.options}
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**defaults, **user_input}
            _, errors = await _async_probe(self.hass, data)
            if not errors:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="init", data_schema=_schema(defaults), errors=errors
        )
