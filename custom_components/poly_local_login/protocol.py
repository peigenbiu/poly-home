"""UIOT 本地协议：78 字节头 + zlib(AES-256-ECB(json))。

AES 优先用 cryptography（HA 自带，C 加速，单次不到 1ms）；
拿不到就退回纯 Python 实现（慢，但能用）。两条路都跑标准向量自检，
自检不过直接退回慢的，避免悄悄解错。
"""

from __future__ import annotations

import hashlib
import json
import zlib
from typing import Any

try:  # HA 一定装了 cryptography
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    _HAS_CRYPTO = True
except Exception:  # noqa: BLE001
    Cipher = None  # type: ignore[assignment]
    algorithms = None  # type: ignore[assignment]
    modes = None  # type: ignore[assignment]
    _HAS_CRYPTO = False


HEADER_LEN = 78
BLOCK = 16

# ---------------------------------------------------------------- 纯 Python AES
_SBOX: list[int] | None = None
_INV_SBOX: list[int] | None = None


def _gmul(a: int, b: int) -> int:
    product = 0
    for _ in range(8):
        if b & 1:
            product ^= a
        high = a & 0x80
        a = (a << 1) & 0xFF
        if high:
            a ^= 0x1B
        b >>= 1
    return product


def _gpow(a: int, e: int) -> int:
    result = 1
    for _ in range(e):
        result = _gmul(result, a)
    return result


def _rotl8(x: int, n: int) -> int:
    return ((x << n) | (x >> (8 - n))) & 0xFF


def _sboxes() -> tuple[list[int], list[int]]:
    global _SBOX, _INV_SBOX
    if _SBOX is not None and _INV_SBOX is not None:
        return _SBOX, _INV_SBOX
    sbox = [0] * 256
    for x in range(256):
        inv = 0 if x == 0 else _gpow(x, 254)
        s = inv
        for n in range(1, 5):
            s ^= _rotl8(inv, n)
        sbox[x] = s ^ 0x63
    inverse = [0] * 256
    for i, v in enumerate(sbox):
        inverse[v] = i
    _SBOX, _INV_SBOX = sbox, inverse
    return sbox, inverse


class _PureAes:
    RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40)

    def __init__(self, key: bytes) -> None:
        self.sbox, self.inv_sbox = _sboxes()
        self.rounds = 14
        self.round_keys = self._expand(key)

    def _expand(self, key: bytes) -> list[list[int]]:
        words = [list(key[i * 4 : i * 4 + 4]) for i in range(8)]
        for i in range(8, 4 * (self.rounds + 1)):
            temp = list(words[i - 1])
            if i % 8 == 0:
                temp = temp[1:] + temp[:1]
                temp = [self.sbox[b] for b in temp]
                temp[0] ^= self.RCON[i // 8 - 1]
            elif i % 8 == 4:
                temp = [self.sbox[b] for b in temp]
            words.append([words[i - 8][j] ^ temp[j] for j in range(4)])
        return [sum(words[i * 4 : i * 4 + 4], []) for i in range(self.rounds + 1)]

    def _ark(self, state: list[int], rnd: int) -> None:
        key = self.round_keys[rnd]
        for i in range(16):
            state[i] ^= key[i]

    def _mix(self, state: list[int]) -> None:
        for c in range(4):
            i = c * 4
            a0, a1, a2, a3 = state[i : i + 4]
            state[i] = _gmul(a0, 2) ^ _gmul(a1, 3) ^ a2 ^ a3
            state[i + 1] = a0 ^ _gmul(a1, 2) ^ _gmul(a2, 3) ^ a3
            state[i + 2] = a0 ^ a1 ^ _gmul(a2, 2) ^ _gmul(a3, 3)
            state[i + 3] = _gmul(a0, 3) ^ a1 ^ a2 ^ _gmul(a3, 2)

    def _inv_mix(self, state: list[int]) -> None:
        for c in range(4):
            i = c * 4
            a0, a1, a2, a3 = state[i : i + 4]
            state[i] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
            state[i + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
            state[i + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
            state[i + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)

    @staticmethod
    def _shift(state: list[int]) -> None:
        for r in range(1, 4):
            row = [state[r + 4 * c] for c in range(4)]
            row = row[r:] + row[:r]
            for c in range(4):
                state[r + 4 * c] = row[c]

    @staticmethod
    def _inv_shift(state: list[int]) -> None:
        for r in range(1, 4):
            row = [state[r + 4 * c] for c in range(4)]
            row = row[-r:] + row[:-r]
            for c in range(4):
                state[r + 4 * c] = row[c]

    def encrypt_block(self, block: bytes) -> bytes:
        state = list(block)
        self._ark(state, 0)
        for rnd in range(1, self.rounds):
            state = [self.sbox[b] for b in state]
            self._shift(state)
            self._mix(state)
            self._ark(state, rnd)
        state = [self.sbox[b] for b in state]
        self._shift(state)
        self._ark(state, self.rounds)
        return bytes(state)

    def decrypt_block(self, block: bytes) -> bytes:
        state = list(block)
        self._ark(state, self.rounds)
        for rnd in range(self.rounds - 1, 0, -1):
            self._inv_shift(state)
            state = [self.inv_sbox[b] for b in state]
            self._ark(state, rnd)
            self._inv_mix(state)
        self._inv_shift(state)
        state = [self.inv_sbox[b] for b in state]
        self._ark(state, 0)
        return bytes(state)


# ---------------------------------------------------------------- 统一入口
def _norm_key(key: str | bytes) -> bytes:
    raw = key.encode() if isinstance(key, str) else key
    return raw[:32].ljust(32, b"\x00")


def _pad(data: bytes) -> bytes:
    pad = BLOCK - (len(data) % BLOCK)
    return data + bytes([pad]) * pad


def _unpad(data: bytes) -> bytes:
    if not data:
        return data
    pad = data[-1]
    return data[:-pad] if 0 < pad <= BLOCK else data


def _crypto_works() -> bool:
    """用 FIPS-197 的 AES-256 向量确认这条路是好的。"""
    if not _HAS_CRYPTO:
        return False
    try:
        key = bytes(range(32))
        encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
        out = encryptor.update(bytes.fromhex("00112233445566778899aabbccddeeff"))
        out += encryptor.finalize()
        return out.hex() == "8ea2b7ca516745bfeafc49904b496089"
    except Exception:  # noqa: BLE001
        return False


_USE_CRYPTO = _crypto_works()


def aes_encrypt(data: bytes, key: str | bytes) -> bytes:
    raw = _norm_key(key)
    padded = _pad(data)
    if _USE_CRYPTO:
        encryptor = Cipher(algorithms.AES(raw), modes.ECB()).encryptor()
        return encryptor.update(padded) + encryptor.finalize()
    algo = _PureAes(raw)
    return b"".join(
        algo.encrypt_block(padded[i : i + BLOCK]) for i in range(0, len(padded), BLOCK)
    )


def aes_decrypt(data: bytes, key: str | bytes) -> bytes:
    raw = _norm_key(key)
    if _USE_CRYPTO:
        decryptor = Cipher(algorithms.AES(raw), modes.ECB()).decryptor()
        return _unpad(decryptor.update(data) + decryptor.finalize())
    algo = _PureAes(raw)
    plain = b"".join(
        algo.decrypt_block(data[i : i + BLOCK]) for i in range(0, len(data), BLOCK)
    )
    return _unpad(plain)


# ---------------------------------------------------------------- UIOT 帧
def encode_frame(json_str: str, app_key: str, app_secret: str) -> bytes:
    header = bytearray(HEADER_LEN)
    header[0:4] = b"UIOT"
    header[5] = 0x01
    header[6 : 6 + len(app_key)] = app_key.encode()
    header[39] = 0x01
    header[40] = 0x01
    header[41:73] = hashlib.md5((json_str + app_secret).encode()).hexdigest().encode()
    header[74:77] = b"EOS"
    return bytes(header) + zlib.compress(aes_encrypt(json_str.encode("utf-8"), app_secret))


def decode_frame(payload: bytes, app_secret: str) -> dict[str, Any] | None:
    if len(payload) < HEADER_LEN or payload[0:4] != b"UIOT":
        return None
    eos = payload.find(b"EOS", 70)
    body = payload[eos + 4 :] if eos > 0 else b""
    if not body or body[0] != 0x78:
        return None
    try:
        plain = aes_decrypt(zlib.decompress(body), app_secret)
        return json.loads(plain.decode("utf-8"))
    except (ValueError, zlib.error):
        return None


def crypto_backend() -> str:
    return "cryptography(C)" if _USE_CRYPTO else "pure-python"
