"""保利智家云端接口（http 层）。

作用是替用户把那几个"手抄凭据"自动拿到：
  1. app.user.verifyCode            发短信验证码
  2. app.login.verifyCode           验证码换 token / userUnique
  3. backdevice.si.register         用 token 注册一个 si（本地 MQTT 登录要用）
  4. smallSmarthome.home.listHomeSn 拿网关序列号 sn、家庭名、在线状态

信封格式跟 App 一致：
  header : method/tid/nonce/appkey/timestamp/signType/version/isEncrypt/encryptType/token/data
  sign   : md5(按 key 字典序拼 k=v&... 再拼 app_secret)，data 也参与签名
  POST   : body = base64(hex(AES-256-ECB(json)))，其余字段走 header
  GET    : data 只 hex（不套 base64），其余字段走查询串
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import time
import uuid
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

CLOUD_API = "https://polysh.unisiot.com/gateway"
OEM = "0X8601"
AREA_CODE = "86"
APP_MODEL = "HomeAssistant"

# 云端业务码：账号 / 验证码一类的问题，配置界面要单独提示
AUTH_CODES = {1, 20001, 20002, 20003, 20004}


class CloudError(Exception):
    """云端接口不可用或返回了错误。"""


class CloudNetworkError(CloudError):
    """网络或服务本身不通，跟账号无关。"""


class CloudAPIError(CloudError):
    """云端正常应答但业务码非 0。"""

    def __init__(self, desc: str, code: Any) -> None:
        super().__init__(f"{desc}（code={code}）")
        self.desc = desc
        self.code = code


class CloudAuthError(CloudError):
    """手机号 / 验证码不对。"""


def new_session_id() -> str:
    return "android" + hashlib.md5(uuid.uuid4().hex.encode()).hexdigest()[:16]


def _key(secret: str) -> bytes:
    return secret.encode()[:32].ljust(32, b"\x00")


def _encrypt(obj: Any, secret: str, raw_hex: bool = False) -> str:
    text = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    pad = 16 - len(text) % 16
    padded = text + bytes([pad]) * pad
    enc = Cipher(algorithms.AES(_key(secret)), modes.ECB()).encryptor()
    blob = binascii.hexlify(enc.update(padded) + enc.finalize())
    return blob.decode() if raw_hex else base64.b64encode(blob).decode()


def _decrypt(payload: str, secret: str) -> Any:
    raw = binascii.unhexlify(base64.b64decode(payload))
    dec = Cipher(algorithms.AES(_key(secret)), modes.ECB()).decryptor()
    plain = dec.update(raw) + dec.finalize()
    pad = plain[-1] if plain else 0
    if 0 < pad <= 16:
        plain = plain[:-pad]
    return json.loads(plain.decode("utf-8"))


async def async_call(
    session: aiohttp.ClientSession,
    method: str,
    params: dict[str, Any],
    session_id: str,
    app_key: str,
    app_secret: str,
    token: str = "",
    *,
    get: bool = False,
) -> Any:
    """发一个请求，返回已解密的 data。"""
    headers: dict[str, str] = {
        "method": method,
        "tid": session_id,
        "nonce": "11111",
        "appkey": app_key,
        "timestamp": str(int(time.time() * 1000)),
        "signType": "md5",
        "version": "1.0",
        "isEncrypt": "true",
        "encryptType": "AES",
    }
    if token:
        headers["token"] = token
    headers["data"] = _encrypt(params, app_secret, raw_hex=get)
    signing = "&".join(f"{k}={headers[k]}" for k in sorted(headers))
    headers["sign"] = hashlib.md5((signing + app_secret).encode()).hexdigest()

    try:
        if get:
            async with session.get(
                CLOUD_API,
                params=headers,
                headers={"method": method, "User-Agent": "okhttp/4.9.0"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                text = await resp.text()
        else:
            body = headers.pop("data")
            async with session.post(
                CLOUD_API,
                data=body.encode("utf-8"),
                headers={
                    **headers,
                    "Content-Type": "application/json; charset=utf-8",
                    "User-Agent": "okhttp/4.9.0",
                },
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                text = await resp.text()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise CloudNetworkError(f"连不上云端：{type(err).__name__}") from err

    try:
        payload = json.loads(text)
    except ValueError as err:
        raise CloudNetworkError("云端返回的不是 JSON") from err

    if payload.get("code") != 0:
        desc = payload.get("desc") or payload.get("message") or "未知原因"
        raise CloudAPIError(str(desc), payload.get("code"))

    data = payload.get("data")
    if isinstance(data, str):
        if data in ("", "null"):
            return {}
        try:
            return _decrypt(data, app_secret)
        except Exception as err:  # noqa: BLE001
            raise CloudNetworkError(f"云端数据解不开：{type(err).__name__}") from err
    return data or {}


async def async_send_code(
    session: aiohttp.ClientSession, phone: str, app_key: str, app_secret: str
) -> str:
    """发短信，返回本次流程的 session_id（登录时要带上同一个）。"""
    session_id = new_session_id()
    try:
        await async_call(
            session,
            "app.user.verifyCode",
            {"areaCode": AREA_CODE, "username": phone, "oemFirm": OEM, "type": "login"},
            session_id,
            app_key,
            app_secret,
        )
    except CloudAPIError as err:
        # 手机号没注册、或者刚发过一条还在冷却，都属于这一类
        raise CloudAuthError(str(err)) from err
    return session_id


async def async_login(
    session: aiohttp.ClientSession,
    phone: str,
    code: str,
    session_id: str,
    app_key: str,
    app_secret: str,
) -> dict[str, str]:
    """验证码登录，返回 token / user_unique。"""
    try:
        data = await async_call(
            session,
            "app.login.verifyCode",
            {
                "areaCode": AREA_CODE,
                "username": phone,
                "verifyCode": code,
                "si": session_id,
                "locations": "",
                "loginAddress": "",
                "appLanguage": "ZH_CN",
                "oemFirm": OEM,
                "appModel": APP_MODEL,
            },
            session_id,
            app_key,
            app_secret,
        )
    except CloudAPIError as err:
        # 这一步用户只输入了验证码，业务报错基本就是验证码的问题
        raise CloudAuthError(str(err)) from err
    token = data.get("token") or ""
    user_unique = data.get("userUnique") or data.get("uniqkey") or ""
    if not token or not user_unique:
        raise CloudAuthError("登录成功但没返回 token / userUnique，账号可能不完整")
    return {"token": token, "user_unique": user_unique}


async def async_register_si(
    session: aiohttp.ClientSession,
    session_id: str,
    token: str,
    app_key: str,
    app_secret: str,
) -> str:
    """注册一个 si，本地网关 MQTT 登录要用它。"""
    data = await async_call(
        session,
        "backdevice.si.register",
        {
            "appDevice": "phone",
            "appImei": "",
            "appMac": "",
            "appModel": APP_MODEL,
            "appPackage": "com.poly.smarthome.pro",
            "appSys": "android",
            "appVer": "5.06.002",
            "sysVer": "",
            "clientType": "poly_app",
            "oemFirm": OEM,
            "resolvingPower": "",
        },
        session_id,
        app_key,
        app_secret,
        token,
    )
    si = data.get("si") or ""
    if not si:
        raise CloudError("注册 si 失败：云端没返回 si")
    return si


async def async_list_homes(
    session: aiohttp.ClientSession,
    token: str,
    session_id: str,
    app_key: str,
    app_secret: str,
) -> list[dict[str, Any]]:
    """列出账号下的家庭（每个家庭对应一个网关主机）。"""
    data = await async_call(
        session,
        "smallSmarthome.home.listHomeSn",
        {"token": token, "appType": "tgwApp"},
        session_id,
        app_key,
        app_secret,
        token,
        get=True,
    )
    homes = data.get("homeSnList") if isinstance(data, dict) else None
    return list(homes or [])
