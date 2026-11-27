"""配置流程：输手机号 → 收验证码 → 其余凭据全部自动取回。

一次配置会把下面这些值全部填好，用户不用再从 App 里抄：
    si           backdevice.si.register 返回
    user_unique  验证码登录返回
    token        验证码登录返回（云端推送用）
    host_sn      smallSmarthome.home.listHomeSn 里的 sn
    host         局域网扫描到的网关地址（扫不到才让用户手填）
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import cloud_login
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
from .discovery import scan_gateways
from .gateway import GatewayAuthError, GatewayError, GatewayTimeout, LocalGateway

_LOGGER = logging.getLogger(__name__)

CONF_PHONE = "phone"
CONF_CODE = "code"
CONF_HOME = "home"

MODE_MANUAL = "manual"
MODE_RELOGIN = "relogin"


# --------------------------------------------------------------------- 工具
def _manual_schema(defaults: dict[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, DEFAULT_HOST)): str,
            vol.Required(CONF_PORT, default=defaults.get(CONF_PORT, DEFAULT_PORT)): int,
            vol.Required(CONF_HOST_SN, default=defaults.get(CONF_HOST_SN, "")): str,
            vol.Required(CONF_SI, default=defaults.get(CONF_SI, "")): str,
            vol.Required(
                CONF_USER_UNIQUE, default=defaults.get(CONF_USER_UNIQUE, "")
            ): str,
            vol.Optional(CONF_TOKEN, default=defaults.get(CONF_TOKEN, "")): str,
        }
    )


def _probe(data: dict[str, Any], timeout: float = 12.0) -> tuple[str, int]:
    """真连一次网关，返回 (家庭名, 设备数量)。"""
    gateway = LocalGateway(data)
    try:
        home = gateway.start(timeout)
        devices = len(gateway.get_device_list())
        return home, devices
    finally:
        gateway.stop()


async def _async_probe(
    hass: HomeAssistant, data: dict[str, Any]
) -> tuple[tuple[str, int] | None, dict[str, str]]:
    try:
        result = await hass.async_add_executor_job(_probe, data)
    except GatewayAuthError:
        return None, {"base": "invalid_auth"}
    except (GatewayError, GatewayTimeout, OSError):
        return None, {"base": "cannot_connect"}
    return result, {}


def _url_ips(hass: HomeAssistant) -> list[str]:
    """从 HA 配置的内外网地址里取 IP，容器里也能拿到真实网段。"""
    ips: list[str] = []
    for attr in ("internal_url", "external_url"):
        url = getattr(hass.config, attr, None)
        if not url:
            continue
        host = urlparse(str(url)).hostname or ""
        if host.count(".") == 3 and host.replace(".", "").isdigit():
            ips.append(host)
    return ips


def _find_gateway(
    data: dict[str, Any], extra_ips: list[str]
) -> tuple[tuple[str, str, int] | None, bool]:
    """扫局域网 → 逐个试登录。

    返回 (结果, 是否遇到过“端口通但凭据被拒”)。
    第二项用来区分「压根没找到网关」和「找到了但这套凭据进不去」。
    """
    auth_rejected = False
    for ip in scan_gateways(extra_ips):
        try:
            home, devices = _probe({**data, CONF_HOST: ip}, timeout=8.0)
            return (ip, home, devices), auth_rejected
        except GatewayAuthError:
            auth_rejected = True
            continue
        except (GatewayError, OSError):
            continue
    return None, auth_rejected


def _entry_title(home: dict[str, Any]) -> str:
    name = (home.get("homeName") or "").strip() or "保利智家"
    sn = (home.get("sn") or "").strip()
    return f"{name}（{sn[-4:]}）" if sn else name


# --------------------------------------------------------------------- 主流程
class PolyLocalConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._phone = ""
        self._session_id = ""
        self._token = ""
        self._user_unique = ""
        self._si = ""
        self._homes: list[dict[str, Any]] = []
        self._host_hint = ""
        self._reauth_entry: ConfigEntry | None = None

    # ---------------------------------------------------------- 第一步：手机号
    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            phone = str(user_input[CONF_PHONE]).strip().replace(" ", "")
            if not phone.isdigit() or not 11 <= len(phone) <= 13:
                errors["base"] = "invalid_phone"
            else:
                try:
                    session = async_get_clientsession(self.hass)
                    self._session_id = await cloud_login.async_send_code(
                        session, phone, DEFAULT_APP_KEY, DEFAULT_APP_SECRET
                    )
                    self._phone = phone
                    self._host_hint = str(user_input.get(CONF_HOST) or "").strip()
                    return await self.async_step_code()
                except cloud_login.CloudAuthError:
                    errors["base"] = "invalid_phone"
                except cloud_login.CloudError as err:
                    _LOGGER.warning("发送验证码失败: %s", err)
                    errors["base"] = "send_failed"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PHONE, default=self._phone or ""): str,
                    vol.Optional(CONF_HOST, default=self._host_hint): str,
                }
            ),
            errors=errors,
        )

    # ---------------------------------------------------------- 第二步：验证码
    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = str(user_input[CONF_CODE]).strip()
            if not code.isdigit() or len(code) < 4:
                errors["base"] = "invalid_code"
            else:
                try:
                    session = async_get_clientsession(self.hass)
                    creds = await cloud_login.async_login(
                        session,
                        self._phone,
                        code,
                        self._session_id,
                        DEFAULT_APP_KEY,
                        DEFAULT_APP_SECRET,
                    )
                    self._token = creds["token"]
                    self._user_unique = creds["user_unique"]
                    self._si = await cloud_login.async_register_si(
                        session,
                        self._session_id,
                        self._token,
                        DEFAULT_APP_KEY,
                        DEFAULT_APP_SECRET,
                    )
                    self._homes = await cloud_login.async_list_homes(
                        session,
                        self._token,
                        self._session_id,
                        DEFAULT_APP_KEY,
                        DEFAULT_APP_SECRET,
                    )
                except cloud_login.CloudAuthError:
                    errors["base"] = "invalid_code"
                except cloud_login.CloudError as err:
                    _LOGGER.warning("验证码登录失败: %s", err)
                    errors["base"] = "cloud_error"

                if not errors:
                    if not self._homes:
                        errors["base"] = "no_home"
                    elif len(self._homes) == 1:
                        return await self._async_finish(self._homes[0])
                    else:
                        return await self.async_step_home()

        return self.async_show_form(
            step_id="code",
            data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
            description_placeholders={"phone": self._phone},
            errors=errors,
        )

    # ------------------------------------------------------- 第三步：多家庭选择
    async def async_step_home(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        if user_input is not None:
            chosen = user_input[CONF_HOME]
            for home in self._homes:
                if str(home.get("sn")) == str(chosen):
                    return await self._async_finish(home)
        options = [
            selector.SelectOptionDict(
                value=str(home.get("sn") or ""),
                label=_entry_title(home)
                + ("" if home.get("connectState") else "（离线）"),
            )
            for home in self._homes
        ]
        return self.async_show_form(
            step_id="home",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOME): selector.SelectSelector(
                        selector.SelectSelectorConfig(
                            options=options,
                            mode=selector.SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    # ----------------------------------------------------- 第四步：找网关并落地
    async def _async_finish(
        self, home: dict[str, Any] | None = None, host: str = ""
    ) -> FlowResult:
        sn = str((home or {}).get("sn") or "").strip()
        if not sn and self._reauth_entry is not None:
            sn = str(self._reauth_entry.data.get(CONF_HOST_SN) or "").strip()
        if not sn:
            return self.async_abort(reason="no_home")

        base = {
            CONF_HOST_SN: sn,
            CONF_SI: self._si,
            CONF_USER_UNIQUE: self._user_unique,
            CONF_TOKEN: self._token,
            CONF_APP_KEY: DEFAULT_APP_KEY,
            CONF_APP_SECRET: DEFAULT_APP_SECRET,
            CONF_PORT: DEFAULT_PORT,
        }

        home_name = ""
        devices = 0
        if not host:
            host = self._host_hint
        if host:
            try:
                home_name, devices = await self.hass.async_add_executor_job(
                    _probe, {**base, CONF_HOST: host}, 10.0
                )
            except GatewayAuthError:
                return await self.async_step_host(errors={"base": "invalid_auth"})
            except (GatewayError, OSError):
                return await self.async_step_host(errors={"base": "cannot_connect"})
        else:
            result, auth_rejected = await self.hass.async_add_executor_job(
                _find_gateway, base, _url_ips(self.hass)
            )
            if result is None:
                return await self.async_step_host(
                    errors={"base": "invalid_auth" if auth_rejected else "gateway_not_found"}
                )
            host, home_name, devices = result

        data = {**base, CONF_HOST: host}

        if self._reauth_entry is not None:
            self.hass.config_entries.async_update_entry(
                self._reauth_entry, data={**self._reauth_entry.data, **data}
            )
            await self.hass.config_entries.async_reload(self._reauth_entry.entry_id)
            return self.async_abort(reason="reauth_successful")

        await self.async_set_unique_id(sn, raise_on_progress=False)
        self._abort_if_unique_id_configured()
        title = _entry_title(home) if home else (home_name or "保利智家")
        return self.async_create_entry(
            title=title,
            data=data,
            description=f"已连接，读到 {devices} 台设备",
        )

    async def async_step_host(
        self,
        user_input: dict[str, Any] | None = None,
        errors: dict[str, str] | None = None,
    ) -> FlowResult:
        """自动扫描没找到时，让用户手填地址（其余凭据仍然自动）。"""
        errors = dict(errors or {})
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            home = self._homes[0] if self._homes else None
            return await self._async_finish(home, host)
        sn = str(self._homes[0].get("sn") or "") if self._homes else ""
        return self.async_show_form(
            step_id="host",
            data_schema=vol.Schema(
                {vol.Required(CONF_HOST, default=self._host_hint or DEFAULT_HOST): str}
            ),
            errors=errors,
            description_placeholders={"sn": sn},
        )

    # -------------------------------------------------------------- 重新认证
    async def async_step_reauth(self, entry_data: dict[str, Any]) -> FlowResult:
        entry_id = self.context.get("entry_id")
        if entry_id:
            self._reauth_entry = self.hass.config_entries.async_get_entry(entry_id)
        return await self.async_step_user()

    @staticmethod
    def async_get_options_flow(entry: ConfigEntry) -> OptionsFlow:
        return PolyLocalOptionsFlow()


# --------------------------------------------------------------------- 选项
class PolyLocalOptionsFlow(OptionsFlow):
    def __init__(self) -> None:
        super().__init__()
        self._phone = ""
        self._session_id = ""
        self._si = ""
        self._user_unique = ""
        self._token = ""

    @property
    def _defaults(self) -> dict[str, Any]:
        return {**self.config_entry.data, **self.config_entry.options}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        return self.async_show_menu(
            step_id="init",
            menu_options=[MODE_RELOGIN, MODE_MANUAL],
        )

    # 手机号重新登录（token 被 App 顶掉后走这里）
    async def async_step_relogin(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            phone = str(user_input[CONF_PHONE]).strip().replace(" ", "")
            if not phone.isdigit() or not 11 <= len(phone) <= 13:
                errors["base"] = "invalid_phone"
            else:
                try:
                    session = async_get_clientsession(self.hass)
                    self._session_id = await cloud_login.async_send_code(
                        session, phone, DEFAULT_APP_KEY, DEFAULT_APP_SECRET
                    )
                    self._phone = phone
                    return await self.async_step_relogin_code()
                except cloud_login.CloudAuthError:
                    errors["base"] = "invalid_phone"
                except cloud_login.CloudError:
                    errors["base"] = "send_failed"
        return self.async_show_form(
            step_id="relogin",
            data_schema=vol.Schema(
                {vol.Required(CONF_PHONE, default=self._phone or ""): str}
            ),
            errors=errors,
        )

    async def async_step_relogin_code(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                session = async_get_clientsession(self.hass)
                creds = await cloud_login.async_login(
                    session,
                    self._phone,
                    str(user_input[CONF_CODE]).strip(),
                    self._session_id,
                    DEFAULT_APP_KEY,
                    DEFAULT_APP_SECRET,
                )
                self._token = creds["token"]
                self._user_unique = creds["user_unique"]
                self._si = await cloud_login.async_register_si(
                    session,
                    self._session_id,
                    self._token,
                    DEFAULT_APP_KEY,
                    DEFAULT_APP_SECRET,
                )
            except cloud_login.CloudAuthError:
                errors["base"] = "invalid_code"
            except cloud_login.CloudError:
                errors["base"] = "cloud_error"
            if not errors:
                data = {
                    **self._defaults,
                    CONF_SI: self._si,
                    CONF_USER_UNIQUE: self._user_unique,
                    CONF_TOKEN: self._token,
                }
                return self.async_create_entry(data=data)
        return self.async_show_form(
            step_id="relogin_code",
            data_schema=vol.Schema({vol.Required(CONF_CODE): str}),
            description_placeholders={"phone": self._phone},
            errors=errors,
        )

    # 手动改地址 / 凭据（老用法，保留）
    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        defaults = self._defaults
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {**defaults, **user_input}
            _, errors = await _async_probe(self.hass, data)
            if not errors:
                return self.async_create_entry(data=user_input)
        return self.async_show_form(
            step_id="manual", data_schema=_manual_schema(defaults), errors=errors
        )
