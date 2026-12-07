"""网关客户端。

一个后台线程负责：连接、订阅、心跳、请求/响应配对、把主动上报交给推送回调。
HTTP 世界的 DataUpdateCoordinator 由 coordinator.py 负责，这里只管协议。
"""

from __future__ import annotations

import hashlib
import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from .const import (
    CONF_APP_KEY,
    CONF_APP_SECRET,
    CONF_HOST,
    CONF_HOST_SN,
    CONF_PORT,
    CONF_SI,
    CONF_USER_UNIQUE,
    DOMAIN,
    REPORT_SECRET,
    STATE_REPORT_SUFFIX,
)
from .mqtt import MqttConnection, parse_publish
from .protocol import decode_frame, encode_frame

_LOGGER = logging.getLogger(__name__)

RECONNECT_MIN = 2.0
RECONNECT_MAX = 60.0
PING_INTERVAL = 30.0

# 这些主题的包不需要解密：host/app 是我们自己发的回显，tgw_cloud 是大屏遥测
_SKIP_PREFIXES = ("host/app/", "tgw_cloud/")


class GatewayError(Exception):
    """网关通信失败。"""


class GatewayAuthError(GatewayError):
    """凭据被网关拒绝。"""


class GatewayTimeout(GatewayError):
    """网关没有在超时内回应。"""


class LocalGateway:
    def __init__(self, config: dict[str, Any]) -> None:
        self.host = config[CONF_HOST]
        self.port = int(config[CONF_PORT])
        self.host_sn = config[CONF_HOST_SN]
        self.si = config[CONF_SI]
        self.user_unique = config[CONF_USER_UNIQUE]
        self.app_key = config.get(CONF_APP_KEY)
        self.app_secret = config.get(CONF_APP_SECRET)

        self._conn: MqttConnection | None = None
        self._future: dict[str, Future] = {}
        self._outbox: queue.Queue[tuple[str, bytes]] = queue.Queue()
        self._stop = threading.Event()
        self._connected = threading.Event()
        # 登录有结果（成功或明确被拒）时置位，让 start() 不必干等到超时
        self._login_done = threading.Event()
        self._thread: threading.Thread | None = None
        self._push_handler: Callable[[str, dict[str, Any]], None] | None = None
        self._connection_handler: Callable[[bool], None] | None = None
        self._lock = threading.Lock()
        self._login_error: Exception | None = None
        self.home_name = ""

    # ------------------------------------------------------------------ 回调
    def set_push_handler(self, handler: Callable[[str, dict[str, Any]], None] | None) -> None:
        self._push_handler = handler

    def set_connection_handler(self, handler: Callable[[bool], None] | None) -> None:
        self._connection_handler = handler

    def _notify(self, connected: bool) -> None:
        handler = self._connection_handler
        if handler is None:
            return
        try:
            handler(connected)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("连接状态回调出错")

    # ------------------------------------------------------------------ 生命周期
    def start(self, timeout: float = 15.0) -> str:
        """起线程并等待登录完成，返回家庭名。

        认证被拒会立刻抛 GatewayAuthError，不用等满 timeout；
        真正连不上（没响应）才会抛 GatewayTimeout。
        """
        self._thread = threading.Thread(target=self._run, name=f"{DOMAIN}_mqtt", daemon=True)
        self._thread.start()
        if not self._login_done.wait(timeout):
            raise GatewayTimeout("连接网关超时")
        with self._lock:
            if self._login_error is not None:
                raise self._login_error
        return self.home_name

    def stop(self) -> None:
        self._stop.set()
        conn = self._conn
        if conn is not None:
            conn.close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # ------------------------------------------------------------------ 线程主体
    def _run(self) -> None:
        backoff = RECONNECT_MIN
        while not self._stop.is_set():
            try:
                self._open()
                backoff = RECONNECT_MIN
                self._loop()
            except GatewayAuthError as err:
                _LOGGER.error("网关认证失败: %s", err)
                with self._lock:
                    self._login_error = err
                self._connected.clear()
                self._login_done.set()
                return
            except Exception as err:  # noqa: BLE001
                if not self._stop.is_set():
                    _LOGGER.warning("网关连接中断: %s", err)
            finally:
                self._connected.clear()
                self._notify(False)
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
            if self._stop.is_set():
                break
            self._stop.wait(backoff)
            backoff = min(backoff * 2, RECONNECT_MAX)

    def _open(self) -> None:
        username = (
            f"{self.app_key}|{self.si}|poly_app|{int(time.time() * 1000)}|"
        )
        password = hashlib.md5((username + self.app_secret).encode()).hexdigest()
        conn = MqttConnection(self.host, self.port)
        rc = conn.open("poly_" + uuid.uuid4().hex[:8], username, password)
        if rc != 0:
            conn.close()
            raise GatewayAuthError(f"MQTT 认证被拒 rc={rc}")
        conn.subscribe("#")
        self._conn = conn
        self._login()

    def _login(self) -> None:
        """登录必须在读循环启动前同步完成。"""
        payload = {
            "areaCode": "",
            "loginType": 1,
            "oem": "0X8601",
            "si": self.si,
            "userPwd": "",
            "qrCodePwd": "",
            "userUnique": self.user_unique,
            "sn": self.host_sn,
            "userName": "",
        }
        msg_id = self._publish_request("localLogin", "localLogin", payload)
        deadline = time.time() + 10
        while time.time() < deadline:
            packet = self._conn.read_packet(max(0.2, min(1.0, deadline - time.time())))
            if packet is None:
                continue
            first, body = packet
            if (first & 0xF0) != 0x30:
                continue
            topic, raw = parse_publish(first, body)
            if topic.endswith(STATE_REPORT_SUFFIX):
                self._dispatch(topic, decode_frame(raw, REPORT_SECRET))
                continue
            if topic.startswith(_SKIP_PREFIXES):
                continue
            frame = decode_frame(raw, self.app_secret)
            if frame is None:
                continue
            header = frame.get("header") or {}
            if header.get("clientType") != "host":
                continue
            if header.get("msgId") == msg_id:
                result = frame.get("payload") or {}
                if result.get("code") != 0:
                    raise GatewayAuthError(
                        f"localLogin 被拒 code={result.get('code')} desc={result.get('desc')}"
                    )
                data = result.get("data") or {}
                self.home_name = data.get("homeName") or ""
                with self._lock:
                    self._login_error = None
                self._connected.set()
                self._login_done.set()
                self._notify(True)
                _LOGGER.info("已登录保利网关 %s", self.home_name)
                return
            self._dispatch(topic, frame)
        raise GatewayTimeout("localLogin 无响应")

    def _loop(self) -> None:
        last_ping = time.time()
        while not self._stop.is_set():
            while True:
                try:
                    topic, payload = self._outbox.get_nowait()
                except queue.Empty:
                    break
                self._conn.publish(topic, payload)

            if time.time() - last_ping > PING_INTERVAL:
                self._conn.ping()
                last_ping = time.time()

            packet = self._conn.read_packet(0.5)
            if packet is None:
                continue
            first, body = packet
            if (first & 0xF0) != 0x30:
                continue
            topic, raw = parse_publish(first, body)

            # 状态上报用网关自己的产品密钥（REPORT_SECRET），跟登录密钥不同
            if topic.endswith(STATE_REPORT_SUFFIX):
                self._dispatch(topic, decode_frame(raw, REPORT_SECRET))
                continue
            # 自己发出去被回显的包、大屏的遥测，都不需要解密
            if topic.startswith(_SKIP_PREFIXES):
                continue

            frame = decode_frame(raw, self.app_secret)
            if frame is None:
                continue
            header = frame.get("header") or {}
            if header.get("clientType") != "host":
                continue

            msg_id = header.get("msgId") or ""
            with self._lock:
                future = self._future.get(msg_id)
            if future is not None and not future.done():
                future.set_result(frame.get("payload") or {})
                continue
            self._dispatch(topic, frame)

    def _dispatch(self, topic: str, frame: dict[str, Any]) -> None:
        handler = self._push_handler
        if handler is None:
            return
        try:
            handler(topic, frame)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("推送处理出错 topic=%s", topic)

    # ------------------------------------------------------------------ 请求
    def _publish_request(self, method: str, section: str, payload: dict[str, Any]) -> str:
        msg_id = f"{time.time_ns()}_{uuid.uuid4().hex[:6]}"
        envelope = {
            "header": {
                "clientType": "poly_app",
                "identity": self.si,
                "msgId": msg_id,
                "appkey": self.app_key,
                "userUnique": self.user_unique,
                "params": {"si": self.si},
                "version": "1.0",
                "isEncrypt": "true",
            },
            "payload": payload,
        }
        import json

        frame = encode_frame(
            json.dumps(envelope, separators=(",", ":")), self.app_key, self.app_secret
        )
        self._conn.publish(f"host/app/{section}/{self.host_sn}/{method}", frame)
        return msg_id

    def request(
        self, method: str, section: str, payload: dict[str, Any], timeout: float = 10.0
    ) -> dict[str, Any]:
        if not self._connected.wait(timeout):
            raise GatewayTimeout("网关未连接")
        msg_id = f"{time.time_ns()}_{uuid.uuid4().hex[:6]}"
        frame = self._build_frame(msg_id, payload)
        future: Future = Future()
        with self._lock:
            self._future[msg_id] = future
        self._outbox.put((f"host/app/{section}/{self.host_sn}/{method}", frame))
        try:
            return future.result(timeout)
        except Exception as err:  # noqa: BLE001
            raise GatewayTimeout(f"{method} 超时") from err
        finally:
            with self._lock:
                self._future.pop(msg_id, None)

    def _build_frame(self, msg_id: str, payload: dict[str, Any]) -> bytes:
        import json

        envelope = {
            "header": {
                "clientType": "poly_app",
                "identity": self.si,
                "msgId": msg_id,
                "appkey": self.app_key,
                "userUnique": self.user_unique,
                "params": {"si": self.si},
                "version": "1.0",
                "isEncrypt": "true",
            },
            "payload": payload,
        }
        return encode_frame(
            json.dumps(envelope, separators=(",", ":")), self.app_key, self.app_secret
        )

    # ------------------------------------------------------------------ 业务
    def get_device_list(self) -> list[dict[str, Any]]:
        result = self.request("getDeviceList", "deviceInfo", {"sn": self.host_sn})
        if result.get("code") != 0:
            raise GatewayError(f"getDeviceList code={result.get('code')}")
        return (result.get("data") or {}).get("deviceList") or []

    def get_states(self) -> list[dict[str, Any]]:
        result = self.request("getDeviceStateList", "deviceInfo", {"sn": self.host_sn})
        if result.get("code") != 0:
            raise GatewayError(f"getDeviceStateList code={result.get('code')}")
        return (result.get("data") or {}).get("deviceList") or []

    def control(self, device_id: int, properties: dict[str, Any]) -> dict[str, Any]:
        result = self.request(
            "deviceControl",
            "deviceControl",
            {
                "controlSources": "user",
                "sn": self.host_sn,
                "deviceId": device_id,
                "properties": properties,
                "controlSourcesIdentity": {
                    "triggerType": 2,
                    "userUnique": self.user_unique,
                    "userType": 1,
                },
            },
        )
        if result.get("code") != 0:
            raise GatewayError(f"控制被拒 code={result.get('code')} desc={result.get('desc')}")
        return result.get("data") or {}
