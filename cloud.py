"""云端推送：订阅 polymq.unisiot.com，收设备状态变化。

实测（2026-11-10 初次打通，2026-11-23 复核）：
- broker  polymq.unisiot.com:51322（TLS）
- 认证    username = app_key|si|poly_app|<毫秒>|<token>
          password = md5(username + poly_secret)
- 关键    si 必须是「这台设备注册过的 si」，token 必须有效；
          占位 si + 空 token 会被拒（CONNACK rc=5）
          旧 token 只要没被别的登录顶掉，可以长期复用
- 主题    common/tgw_cloud/deviceState/{sn}/deviceStateReport
- 报文    78 字节头 + AES-256-ECB（无 zlib），密钥是产品级的 tgw secret
"""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import ssl
import threading
import time
from typing import Any, Callable

from .const import (
    CLOUD_APP_KEY,
    CLOUD_HOST,
    CLOUD_KEEPALIVE,
    CLOUD_PASSWORD_SECRET,
    CLOUD_PING_EVERY,
    CLOUD_PORT,
    REPORT_SECRET,
    STATE_REPORT_SUFFIX,
)
from .mqtt import parse_publish, utf8, varint
from .protocol import aes_decrypt

_LOGGER = logging.getLogger(__name__)

RECONNECT_MIN = 5.0
RECONNECT_MAX = 120.0

CONNACK_TEXT = {
    1: "协议版本不被接受",
    2: "clientId 被拒绝",
    3: "服务不可用",
    4: "用户名或密码错误",
    5: "未授权（si 或 token 不被接受）",
}


def decode_cloud_report(payload: bytes) -> dict[str, Any] | None:
    """云端状态报文 -> {"deviceId": .., "properties": {..}}。"""
    if len(payload) < 78 or payload[0:4] != b"UIOT":
        return None
    eos = payload.find(b"EOS", 70)
    if eos < 0:
        return None
    body = payload[eos + 4:]
    if not body:
        return None

    for attempt in (body, None):
        try:
            raw = attempt if attempt is not None else body
            if body[0] == 0x78 and attempt is None:
                import zlib

                raw = zlib.decompress(body)
            text = aes_decrypt(raw, REPORT_SECRET).decode("utf-8")
            obj = json.loads(text)
        except Exception:  # noqa: BLE001
            continue
        data = ((obj.get("payload") or {}).get("data")) or {}
        device_id = data.get("deviceId")
        props = data.get("properties")
        if device_id is None or not isinstance(props, dict) or not props:
            return None
        try:
            return {"deviceId": int(device_id), "properties": dict(props)}
        except (TypeError, ValueError):
            return None
    return None


class _TlsMqtt:
    def __init__(self, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._sock: ssl.SSLSocket | None = None
        self._buf = b""

    def connect(self, client_id: str, username: str, password: str) -> int:
        ctx = ssl.create_default_context()
        raw = socket.create_connection((self._host, self._port), timeout=12)
        sock = ctx.wrap_socket(raw, server_hostname=self._host)
        sock.settimeout(12)
        self._sock = sock

        # clean session + username + password（三位都要置位，少一位包就是畸形的）
        flags = 0x02 | 0x80 | 0x40
        payload = utf8(client_id) + utf8(username) + utf8(password)
        body = (
            utf8("MQTT")
            + bytes([4, flags])
            + CLOUD_KEEPALIVE.to_bytes(2, "big")
            + payload
        )
        sock.sendall(bytes([0x10]) + varint(len(body)) + body)
        head = self._read_exact(4)
        return head[3] if head[:1] == b"\x20" else -1

    def subscribe(self, topic: str, packet_id: int = 1) -> None:
        body = packet_id.to_bytes(2, "big") + utf8(topic) + bytes([0])
        self._sock.sendall(bytes([0x82]) + varint(len(body)) + body)

    def ping(self) -> None:
        self._sock.sendall(bytes([0xC0, 0x00]))

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(8192)
            if not chunk:
                raise ConnectionError("云端关闭了连接")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_varint(self) -> int:
        mult, value = 1, 0
        while True:
            byte = self._read_exact(1)[0]
            value += (byte & 0x7F) * mult
            if not byte & 0x80:
                return value
            mult *= 128
            if mult > 128**3:
                raise ValueError("remaining length 非法")

    def read_raw(self, timeout: float) -> tuple[int, bytes] | None:
        """读一个完整包，返回 (packet_type, body)；超时返回 None。"""
        self._sock.settimeout(timeout)
        try:
            first = self._read_exact(1)[0]
        except (socket.timeout, TimeoutError):
            return None
        remaining = self._read_varint()
        body = self._read_exact(remaining) if remaining else b""
        return first, body

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        self._buf = b""


class CloudPush:
    """后台线程订阅云端，收到变化就回调。

    si 必须是注册过的设备标识，token 必须是该账号有效登录态里拿到的那个。
    详见 const.py 里的 CONF_TOKEN 说明。
    """

    def __init__(
        self,
        host_sn: str,
        si: str,
        token: str,
        on_update: Callable[[int, dict[str, Any]], None],
    ) -> None:
        self._topic = f"common/tgw_cloud/deviceState/{host_sn}/{STATE_REPORT_SUFFIX}"
        self._si = (si or "").strip()
        self._token = (token or "").strip()
        self._on_update = on_update
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._conn: _TlsMqtt | None = None
        self._state_handler: Callable[[bool], None] | None = None
        self._ok = False
        self._warned = False
        self.connected = threading.Event()

    def set_state_handler(self, handler: Callable[[bool], None] | None) -> None:
        """连接状态变化回调：True=已订阅成功，False=断开了。"""
        self._state_handler = handler

    def _notify_state(self, connected: bool) -> None:
        handler = self._state_handler
        if handler is None:
            return
        try:
            handler(connected)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("云端连接状态回调出错")

    @property
    def enabled(self) -> bool:
        return bool(self._si) and bool(self._token)

    def start(self) -> None:
        if not self.enabled:
            if not self._warned:
                self._warned = True
                _LOGGER.warning(
                    "云端推送未启用：缺少 si 或 token。实时状态会退化为周期同步；"
                    "请在「设置 → 设备与服务 → 保利智家 → 配置」里填入云端 token"
                )
            return
        self._thread = threading.Thread(target=self._run, name="poly_cloud", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        conn = self._conn
        if conn is not None:
            conn.close()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _run(self) -> None:
        backoff = RECONNECT_MIN
        while not self._stop.is_set():
            self._ok = False
            try:
                self._session()
            except Exception as err:  # noqa: BLE001
                if not self._stop.is_set():
                    _LOGGER.warning("云端连接中断: %s", err)
            finally:
                self.connected.clear()
                if self._conn is not None:
                    self._conn.close()
                    self._conn = None
                self._notify_state(False)
            if self._stop.is_set():
                break
            # 上一次真正连通过，就从最短间隔重来，别一直挂着 2 分钟
            if self._ok:
                backoff = RECONNECT_MIN
            self._stop.wait(backoff)
            backoff = min(backoff * 2, RECONNECT_MAX)

    def _session(self) -> None:
        ts = int(time.time() * 1000)
        username = f"{CLOUD_APP_KEY}|{self._si}|poly_app|{ts}|{self._token}"
        password = hashlib.md5((username + CLOUD_PASSWORD_SECRET).encode()).hexdigest()

        conn = _TlsMqtt(CLOUD_HOST, CLOUD_PORT)
        rc = conn.connect(f"poly_app-ha-{ts}", username, password)
        if rc != 0:
            conn.close()
            hint = CONNACK_TEXT.get(rc, "")
            if rc == 5:
                raise ConnectionError(
                    "云端拒绝连接 rc=5"
                    f"（{hint}）：请确认 si={self._si} 是本机注册过的设备，"
                    "token 未失效；到集成「配置」里更新后会自动重连"
                )
            raise ConnectionError(f"云端 CONNACK rc={rc} {hint}")

        self._conn = conn
        conn.subscribe(self._topic)

        # 等 SUBACK 确认订阅真的被接受，别自欺欺人
        deadline = time.time() + 6
        sub_ok = False
        while time.time() < deadline and not self._stop.is_set():
            packet = conn.read_raw(0.5)
            if packet is None:
                continue
            kind, body = packet
            if (kind & 0xF0) == 0x90:
                granted = body[2] if len(body) > 2 else 0x80
                if granted == 0x80:
                    conn.close()
                    raise ConnectionError("云端拒绝订阅（SUBACK 0x80）：这个 sn 没有权限")
                sub_ok = True
                break
            if (kind & 0xF0) == 0xE0:
                raise ConnectionError("云端主动断开（connect 阶段）")

        if not sub_ok:
            raise ConnectionError("订阅没有收到 SUBACK")

        self._ok = True
        self.connected.set()
        self._notify_state(True)
        _LOGGER.info("已订阅云端推送 %s", self._topic)

        last_ping = time.time()
        while not self._stop.is_set():
            if time.time() - last_ping > CLOUD_PING_EVERY:
                conn.ping()
                last_ping = time.time()
            packet = conn.read_raw(1.0)
            if packet is None:
                continue
            kind, body = packet
            if (kind & 0xF0) == 0xE0:
                raise ConnectionError("云端主动断开")
            if (kind & 0xF0) != 0x30:
                continue  # PINGRESP / SUBACK 之类，忽略
            _topic, payload = parse_publish(kind, body)
            report = decode_cloud_report(payload)
            if report is None:
                continue
            try:
                self._on_update(report["deviceId"], report["properties"])
            except Exception:  # noqa: BLE001
                _LOGGER.exception("处理云端推送失败")
