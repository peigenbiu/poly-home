"""解析网关主动上报的设备状态。

报文（解密后）形如：
    {"header": {...}, "payload": {"code": 0, "data": {
        "deviceId": 31, "deviceModel": "...", "properties": {...}}}}

一条报文只带一个设备，正好可以做增量更新。
"""

from __future__ import annotations

from typing import Any


def extract_device_updates(frame: Any) -> list[tuple[int, dict[str, Any]]]:
    """从上报帧里取出 [(deviceId, properties)]；取不到返回空列表。"""
    if not isinstance(frame, dict):
        return []
    payload = frame.get("payload")
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []

    updates: list[tuple[int, dict[str, Any]]] = []

    def one(node: dict[str, Any]) -> None:
        device_id = node.get("deviceId", node.get("id"))
        props = node.get("properties") or node.get("state")
        if device_id is None or not isinstance(props, dict) or not props:
            return
        try:
            updates.append((int(device_id), dict(props)))
        except (TypeError, ValueError):
            return

    one(data)
    for key in ("deviceList", "devices"):
        items = data.get(key)
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    one(item)
    return updates
