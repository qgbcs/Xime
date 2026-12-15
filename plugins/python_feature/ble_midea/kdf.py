# @pkg 模块：HKDF-SHA256 与 P-256 ECDH（纯 Python）
from .base import hashlib, hmac, secrets  # @pkg
# @pkg 分隔线（组装时整行剔除）
# ============================================================ HKDF / P-256 ECDH

_P = 0xFFFFFFFF00000001000000000000000000000000FFFFFFFFFFFFFFFFFFFFFFFF
_A = _P - 3
_B = 0x5AC635D8AA3A93E7B3EBBD55769886BC651D06B0CC53B0F63BCE3C3E27D2604B
_GX = 0x6B17D1F2E12C4247F8BCE6E563A440F277037D812DEB33A0F4A13945D898C296
_GY = 0x4FE342E2FE1A7F9B8EE7EB4A7C0F9E162BCE33576B315ECECBB6406837BF51F5
_N = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551


def hkdf_sha256(ikm, salt, info, length):
    if not salt:
        salt = b"\x00" * 32
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def derive_root_key(advertis_data):
    return hkdf_sha256(bytes(advertis_data), b"", b"midea_bleapp", 16)


def _ec_add(p1, p2):
    if p1 is None:
        return p2
    if p2 is None:
        return p1
    if p1[0] == p2[0]:
        if (p1[1] + p2[1]) % _P == 0:
            return None
        lam = (3 * p1[0] * p1[0] + _A) * pow(2 * p1[1], -1, _P) % _P
    else:
        lam = (p2[1] - p1[1]) * pow(p2[0] - p1[0], -1, _P) % _P
    x = (lam * lam - p1[0] - p2[0]) % _P
    return x, (lam * (p1[0] - x) - p1[1]) % _P


def _ec_mul(scalar, point):
    result = None
    addend = point
    while scalar:
        if scalar & 1:
            result = _ec_add(result, addend)
        addend = _ec_add(addend, addend)
        scalar >>= 1
    return result


def create_keypair():
    """返回 (priv 32B, pub64 = X||Y)。"""
    while True:
        priv = secrets.randbelow(_N - 1) + 1
        point = _ec_mul(priv, (_GX, _GY))
        if point is not None:
            return priv.to_bytes(32, "big"), point[0].to_bytes(32, "big") + point[1].to_bytes(32, "big")


def derive_session_key(my_pri, peer_pub64):
    peer = (int.from_bytes(peer_pub64[:32], "big"), int.from_bytes(peer_pub64[32:], "big"))
    shared = _ec_mul(int.from_bytes(my_pri, "big"), peer)
    if shared is None:
        raise ValueError("invalid shared point")
    return hashlib.sha256(shared[0].to_bytes(32, "big")).digest()[:16]


