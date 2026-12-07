"""推送驱动的协调器。

网关主动上报只当"有变化"的信号用：收到就去要一次最新状态，合进 data。
没有定时轮询；update_interval 只是很长的兜底对账（默认 15 分钟）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CLOUD_FALLBACK_POLL,
    CLOUD_STALE_SECONDS,
    CONF_HOST_SN,
    CONF_SI,
    CONF_TOKEN,
    CONFIRM_DELAY_SECONDS,
    DEBOUNCE_SECONDS,
    DOMAIN,
    MAX_REFRESH_PER_MINUTE,
    MIN_REFRESH_INTERVAL,
    RESYNC_SECONDS,
    STATE_REPORT_SUFFIX,
)
from .cloud import CloudPush
from .gateway import GatewayAuthError, GatewayError, GatewayTimeout, LocalGateway
from .report import extract_device_updates

_LOGGER = logging.getLogger(__name__)


class PolyCoordinator(DataUpdateCoordinator[dict[int, dict[str, Any]]]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=(
                timedelta(seconds=RESYNC_SECONDS) if RESYNC_SECONDS > 0 else None
            ),
        )
        self.gateway = LocalGateway({**entry.data, **entry.options})
        self.gateway.set_push_handler(self._on_push_thread)
        self.gateway.set_connection_handler(self._on_connection_thread)
        # 云端订阅：覆盖 App / 墙面板 / 任何来源的变化，秒级
        # 必须用「注册过的 si + 有效 token」，占位值会被 broker 拒绝（rc=5）
        config = {**entry.data, **entry.options}
        self.cloud = CloudPush(
            entry.data[CONF_HOST_SN],
            config.get(CONF_SI, ""),
            config.get(CONF_TOKEN, ""),
            self._on_cloud_update,
        )
        self._meta: dict[int, dict[str, Any]] = {}
        self._refresh_handle: asyncio.TimerHandle | None = None
        # 每次回读状态都记下是谁触发的，方便在日志里分辨推送和兜底
        self._reason = "首次加载"
        self._last_refresh = 0.0
        self._refresh_log: deque[float] = deque()
        self._watchdog = None
        # 最近一次收到云端推送的时刻。1.0.7 用它做"静默太久"判定，
        # 取代了固定周期的对账轮询。
        self._last_cloud_msg = 0.0
        self.cloud.set_state_handler(self._on_cloud_state_thread)

    @property
    def host_sn(self) -> str:
        return self.gateway.host_sn

    async def async_connect(self) -> None:
        try:
            await self.hass.async_add_executor_job(self.gateway.start)
        except GatewayAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (GatewayError, OSError) as err:
            raise ConfigEntryNotReady(str(err)) from err

        # 云端订阅失败不影响本地控制，只降级成"没有实时推送"
        try:
            await self.hass.async_add_executor_job(self.cloud.start)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("云端推送启动失败，实时更新将退化为周期同步: %s", err)

        # 兜底看门狗：只做两件事——
        #   1) 云端不在线：最多 60 秒补读一次
        #   2) 云端在线、但长时间一条推送都没有：补读一次
        # 正常运行（云端在线且一直有推送）时，这里一次都不会触发。
        self._watchdog = async_track_time_interval(
            self.hass, self._async_cloud_watchdog, timedelta(seconds=CLOUD_FALLBACK_POLL)
        )

    async def _async_cloud_watchdog(self, _now) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        now = time.monotonic()

        if not self.cloud.connected.is_set():
            if now - self._last_refresh < MIN_REFRESH_INTERVAL:
                return
            _LOGGER.debug("云端推送不在线，用本地读兜底一次")
            self._last_refresh = now
            await self._async_refresh_with_reason("云端离线兜底")
            return

        # 云端连着：只有"很久没收到任何推送"才补一次
        if self._last_cloud_msg <= 0:
            return
        if now - self._last_cloud_msg < CLOUD_STALE_SECONDS:
            return
        _LOGGER.warning(
            "云端已连接但 %d 秒没有任何推送，补读一次状态核对",
            int(now - self._last_cloud_msg),
        )
        self._last_cloud_msg = now
        self._last_refresh = now
        await self._async_refresh_with_reason("云端静默兜底")

    async def async_shutdown(self) -> None:
        if self._watchdog is not None:
            self._watchdog()
            self._watchdog = None
        await super().async_shutdown()
        try:
            await self.hass.async_add_executor_job(self.cloud.stop)
        finally:
            await self.hass.async_add_executor_job(self.gateway.stop)

    def _on_cloud_update(self, device_id: int, props: dict[str, Any]) -> None:
        """云端线程 -> 事件循环。"""
        self._last_cloud_msg = time.monotonic()
        try:
            self.hass.loop.call_soon_threadsafe(self._apply_updates, [(device_id, props)])
        except RuntimeError:
            pass

    def _on_cloud_state_thread(self, connected: bool) -> None:
        try:
            self.hass.loop.call_soon_threadsafe(self._apply_cloud_state, connected)
        except RuntimeError:
            pass

    @callback
    def _apply_cloud_state(self, connected: bool) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        if not connected:
            _LOGGER.debug("云端推送断开")
            return
        self._last_cloud_msg = time.monotonic()
        if self.data is None:
            # 首次加载由 async_config_entry_first_refresh 负责，别重复读一次
            return
        # 断线期间云端不会补发漏掉的推送，所以每次重连后对一次账
        _LOGGER.info("云端推送已连上，补一次状态对账")
        self.hass.async_create_task(self._async_refresh_with_reason("云端重连"))

    # ---------------------------------------------------------------- 推送
    # 注意：方法名不能叫 _schedule_refresh / _fire_*，
    # DataUpdateCoordinator 有自己的 _schedule_refresh（每次刷新后由 HA 调用），
    # 覆盖它会让"刷完再排一次"变成自循环。所以这里统一加 push_ 前缀。
    def _on_push_thread(self, topic: str, frame: dict[str, Any]) -> None:
        if not topic.endswith(STATE_REPORT_SUFFIX):
            return
        updates = extract_device_updates(frame)
        try:
            if updates:
                # 报文里直接带着改动，增量更新即可，不必回读
                self.hass.loop.call_soon_threadsafe(self._apply_updates, updates)
            else:
                self.hass.loop.call_soon_threadsafe(self._schedule_push_refresh)
        except RuntimeError:
            pass

    @callback
    def _apply_updates(self, updates: list[tuple[int, dict[str, Any]]]) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        data = dict(self.data or {})
        changed = False
        unknown: list[int] = []
        for device_id, props in updates:
            device = data.get(device_id)
            if not isinstance(device, dict):
                # 推送里出现了我们数据里没有的设备：说明设备表过期了，
                # 记下来稍后整体重读一次（只读一次，不是轮询）
                unknown.append(device_id)
                continue
            merged = {**(device.get("properties") or {}), **props}
            # 收到这台设备的推送 = 它一定是活的，顺手把在线标志扶正，
            # 否则开机那一刻读到的 0 会一直卡着（推送报文不带这个字段）
            online_fix = device.get("deviceOnlineState") != 1
            if merged == (device.get("properties") or {}) and not online_fix:
                continue
            data[device_id] = {
                **device,
                "properties": merged,
                "deviceOnlineState": 1,
            }
            changed = True
        if changed:
            self.async_set_updated_data(data)
        if unknown:
            _LOGGER.debug("推送里出现未知设备 %s，触发一次整体重读", unknown)
            self._schedule_push_refresh()

    def _on_connection_thread(self, connected: bool) -> None:
        try:
            self.hass.loop.call_soon_threadsafe(self._apply_connection, connected)
        except RuntimeError:
            pass

    @callback
    def _apply_connection(self, connected: bool) -> None:
        if getattr(self, "_shutdown_requested", False):
            return
        if connected:
            _LOGGER.info("已连上网关，拉一次初始状态")
            self.hass.async_create_task(self._async_refresh_with_reason("连接建立"))
        else:
            _LOGGER.warning("与网关的连接断开")

    @callback
    def _schedule_push_refresh(self) -> None:
        """推送来了，合并抖动后排一次回读。只排一次，绝不自我续期。"""
        if getattr(self, "_shutdown_requested", False):
            return
        if self._refresh_handle is not None:
            return

        delay = DEBOUNCE_SECONDS
        gap = MIN_REFRESH_INTERVAL - (time.monotonic() - self._last_refresh)
        if gap > delay:
            delay = gap
        self._refresh_handle = self.hass.loop.call_later(delay, self._fire_push_refresh)

    @callback
    def _fire_push_refresh(self) -> None:
        self._refresh_handle = None
        if getattr(self, "_shutdown_requested", False):
            return

        now = time.monotonic()
        self._refresh_log.append(now)
        while self._refresh_log and now - self._refresh_log[0] > 60:
            self._refresh_log.popleft()

        if len(self._refresh_log) > MAX_REFRESH_PER_MINUTE:
            _LOGGER.warning(
                "一分钟内回读状态 %d 次，已抑制本次，避免拖垮网关", len(self._refresh_log)
            )
            return

        self._last_refresh = now
        self.hass.async_create_task(self._async_refresh_with_reason("推送"))

    async def _async_refresh_with_reason(self, reason: str) -> None:
        self._reason = reason
        await self.async_refresh()

    async def async_refresh_now(self, reason: str = "手动刷新") -> None:
        """对外的一次性刷新入口（服务调用用），不排任何后续定时器。"""
        await self._async_refresh_with_reason(reason)

    # ---------------------------------------------------------------- 取状态
    async def _async_update_data(self) -> dict[int, dict[str, Any]]:
        _LOGGER.debug("回读设备状态（触发原因：%s）", self._reason)
        try:
            if not self._meta:
                devices = await self.hass.async_add_executor_job(self.gateway.get_device_list)
                self._meta = {d["deviceId"]: d for d in devices}
            states = await self.hass.async_add_executor_job(self.gateway.get_states)
        except GatewayAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (GatewayError, GatewayTimeout, OSError) as err:
            raise UpdateFailed(str(err)) from err

        data: dict[int, dict[str, Any]] = {}
        previous = self.data or {}
        for state in states:
            device_id = state.get("deviceId")
            if device_id is None:
                continue
            merged = {**self._meta.get(device_id, {}), **state}
            merged.setdefault("properties", {})
            # 网关的状态查询不一定带回所有属性（实测新风的 powerSwitch 常缺席），
            # 整块替换会把刚下发的开机状态冲掉，所以和上一次已知属性合并。
            prev_props = (previous.get(device_id) or {}).get("properties") or {}
            merged["properties"] = {**prev_props, **merged["properties"]}
            _LOGGER.debug("回读 %s 属性: %s", device_id, merged["properties"])
            data[device_id] = merged

        # 网关自己报的在线标志，只作为参考信息打印出来。
        # 以前它决定卡片可用性，导致开机时读到 0 就永久"不可用"，已弃用。
        offline = [
            f"{d.get('deviceId')} {d.get('deviceName') or ''}".strip()
            for d in data.values()
            if str(d.get("deviceOnlineState")) in ("0", "False")
        ]
        if offline:
            _LOGGER.info(
                "这次读取里网关报 %d 台设备离线（仅作参考，不再影响卡片可用性）: %s",
                len(offline),
                "、".join(offline),
            )
        return data

    # ---------------------------------------------------------------- 控制
    async def async_control(self, device_id: int, properties: dict[str, Any]) -> None:
        try:
            result = await self.hass.async_add_executor_job(
                self.gateway.control, device_id, properties
            )
        except (GatewayError, GatewayTimeout, OSError) as err:
            raise HomeAssistantError(f"保利智家控制失败: {err}") from err

        # 控制响应里直接带新状态，先本地生效，UI 立刻反映
        data = dict(self.data or {})
        device = dict(data.get(device_id) or {})
        props = dict(device.get("properties") or {})
        for item in result.get("deviceState") or []:
            if item.get("deviceId") == device_id:
                props.update(item.get("properties") or {})
        props.update(properties)
        device["properties"] = props
        # 指令下发成功 = 设备是活的，在线标志顺手扶正
        device["deviceOnlineState"] = 1
        data[device_id] = device
        self.async_set_updated_data(data)

        self.hass.async_create_task(self._confirm_soon())

    async def _confirm_soon(self) -> None:
        await asyncio.sleep(CONFIRM_DELAY_SECONDS)
        await self._async_refresh_with_reason("控制确认")
