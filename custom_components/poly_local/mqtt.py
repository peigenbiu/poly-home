"""够用就好的 MQTT 3.1.1 客户端：CONNECT / SUBSCRIBE / PUBLISH / PING。"""

from __future__ import annotations

import socket
from typing import Any


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def utf8(text: str) -> bytes:
    raw = text.encode()
    return len(raw).to_bytes(2, "big") + raw


class MqttConnection:
    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = port
        self.sock: socket.socket | None = None
        self._buf = b""

    def open(self, client_id: str, username: str, password: str, keepalive: int = 60) -> int:
        flags = 0x02 | 0x80 | 0x40
        payload = utf8(client_id) + utf8(username) + utf8(password)
        body = utf8("MQTT") + bytes([4, flags]) + keepalive.to_bytes(2, "big") + payload
        packet = bytes([0x10]) + varint(len(body)) + body

        self.close()
        self.sock = socket.create_connection((self.host, self.port), timeout=8)
        self.sock.settimeout(8)
        self.sock.sendall(packet)
        head = self._read_exact(4)
        if head[0] != 0x20:
            raise OSError("不是 CONNACK，首字节 0x%02x" % head[0])
        return head[3]

    def publish(self, topic: str, payload: bytes) -> None:
        body = utf8(topic) + payload
        self.sock.sendall(bytes([0x30]) + varint(len(body)) + body)

    def subscribe(self, topic: str, packet_id: int = 1) -> None:
        body = packet_id.to_bytes(2, "big") + utf8(topic) + bytes([0])
        self.sock.sendall(bytes([0x82]) + varint(len(body)) + body)

    def ping(self) -> None:
        self.sock.sendall(b"\xc0\x00")

    def _read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("网关关闭了连接")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_varint(self) -> int:
        multiplier = 1
        value = 0
        while True:
            byte = self._read_exact(1)[0]
            value += (byte & 0x7F) * multiplier
            if not byte & 0x80:
                return value
            multiplier *= 128
            if multiplier > 128**3:
                raise ValueError("remaining length 非法")

    def read_packet(self, timeout: float) -> tuple[int, bytes] | None:
        self.sock.settimeout(timeout)
        try:
            first = self._read_exact(1)[0]
        except (socket.timeout, TimeoutError):
            return None
        remaining = self._read_varint()
        return first, (self._read_exact(remaining) if remaining else b"")

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        self._buf = b""


def parse_publish(first: int, body: bytes) -> tuple[str, bytes]:
    qos = (first >> 1) & 0x03
    topic_len = int.from_bytes(body[0:2], "big")
    topic = body[2 : 2 + topic_len].decode()
    offset = 2 + topic_len + (2 if qos > 0 else 0)
    return topic, body[offset:]
