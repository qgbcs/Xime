"""美的空调 BLE 直连：单文件纯 Python 实现（协议 + BLE 传输 + 原生界面）。

参照 midea-ble-go 的协议实现逐行移植：
- 密码学：HKDF-SHA256（rootKey）、P-256 ECDH（sessionKey）、AES-128-CCM（tag 8 / nonce 8）；
  设备上没有 cryptography/pycryptodome，全部用纯 Python 实现，零第三方依赖。
- 三层帧：conn(AA 55 LEN SEQ TYPE body CHK) / security(CMD SEQ LEN body) / biz(TYPE LEN 00 body CHK)。
- 握手：T1 getVersion -> C1(openID6, rootKey) -> C2(空) -> C3(pub64||Cipher(advertisData)) -> 业务 C4。
- 业务：查询帧 0x41 / 控制帧 0x40 / 状态帧 0xC0（含 crc8_854）。

约束沿用 filebrowser_ui.py：
- build_view 在主线程执行，只建 View；扫描、握手、收发等耗时操作全部在后台线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存。
"""
import hashlib
import hmac
import json
import os
import queue
import secrets
import threading
import time

try:
    import feature_midea_ble as _ble
except Exception:   # 持久桥模块缺失时退回旧行为，只降级
    _ble = None

_LOG = []

_PROXIES = {}
_PROXY_CACHE_NAME = "_xime_feature_proxy_cache"
_ACTIVE = {}
_MAIN_HANDLER = [None]
_COLOR_CACHE = {}
_DENSITY = {}
_SCAN_SECONDS = 10.0   # 单次扫描时长：到点自动停止，避免长时间扫描被系统降频


# ============================================================ 基础工具

def _dp(context, value):
    density = _DENSITY.get(id(context))
    if density is None:
        density = context.getResources().getDisplayMetrics().density
        _DENSITY[id(context)] = density
    return int(value * density + 0.5)


def _color(value):
    cached = _COLOR_CACHE.get(value)
    if cached is not None:
        return cached
    from android.graphics import Color
    cached = Color.parseColor(value)
    _COLOR_CACHE[value] = cached
    return cached


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    _LOG.append(detail[:300])
    if len(_LOG) > 60:
        del _LOG[:20]
    try:
        from android.util import Log
        Log.e("xime-midea", detail[:500])
    except Exception:
        print(detail[:500])


def _trace(message):
    try:
        from android.util import Log
        Log.i("xime-midea", str(message)[:500])
    except Exception:
        print(message)


def _handler():
    if _MAIN_HANDLER[0] is None:
        from android.os import Handler, Looper
        _MAIN_HANDLER[0] = Handler(Looper.getMainLooper())
    return _MAIN_HANDLER[0]


_POST = {"lock": threading.RLock(), "pending": [], "posted": False, "runnable": None}


def _run_pending():
    """主线程执行合并后的回调；单条失败只记日志，绝不让异常穿透杀进程。"""
    with _POST["lock"]:
        tasks = _POST["pending"]
        _POST["pending"] = []
        _POST["posted"] = False
    for task in tasks:
        try:
            task()
        except BaseException as error:
            _log("post task", error)


def _post(fn):
    """投递到主线程：复用同一个 Runnable 代理，相同回调合并。

    Chaquopy 17 的 dynamic_proxy 在高频新建代理时会随机抛
    NotImplementedError: DynamicProxy._chaquopyGetType is abstract，
    直接杀掉输入法进程；UI 刷新属于可降级的边缘功能，这里只保留一个
    Runnable 实例并按回调去重，避免高频新建代理。
    """
    if fn is None:
        return
    try:
        with _POST["lock"]:
            for item in _POST["pending"]:
                if item is fn:
                    return
            _POST["pending"].append(fn)
            if _POST["posted"]:
                return
            _POST["posted"] = True
            runnable = _POST["runnable"]
            if runnable is None:
                runnable = _runnable_class()(_run_pending)
                _POST["runnable"] = runnable
        _handler().post(runnable)
    except Exception as error:
        with _POST["lock"]:
            _POST["posted"] = False
        _log("post", error)


def _toast(context, text):
    """Toast 统一进 Kotlin 侧的 ToastQueue。

    系统对单应用 Toast 有限流（一秒内超过几条直接丢弃），多条还会被 SystemUI 串行排队，
    越排越晚；队列里只用一个 Toast 实例串行复用，既不丢也不会延后。
    旧 APK 没有 ToastQueue 时退回原来的 makeText + 主线程投递（后台直接 makeText 会抛
    RuntimeException，所以仍交给 _post）。
    """
    body = str(text)
    try:
        from java import jclass
        jclass("com.kingzcheung.xime.util.ToastQueue").show(context, body)
        return
    except Exception as error:
        _log("toast queue", error)

    def show():
        try:
            from android.widget import Toast
            Toast.makeText(context, body, Toast.LENGTH_SHORT).show()
        except Exception as error:
            _log("toast", error)

    _post(show)


def _hex(data):
    return "".join("%02x" % (item & 0xFF) for item in data)


# ============================================================ AES-128（纯 Python）

_SBOX = (
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
)
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36)


def _xtime(value):
    value <<= 1
    if value & 0x100:
        value = (value ^ 0x1B) & 0xFF
    return value & 0xFF


def _aes_expand(key):
    """AES-128 密钥扩展：返回 11 组 16 字节轮密钥。"""
    words = [list(key[index:index + 4]) for index in range(0, 16, 4)]
    for index in range(4, 44):
        temp = list(words[index - 1])
        if index % 4 == 0:
            temp = temp[1:] + temp[:1]
            temp = [_SBOX[item] for item in temp]
            temp[0] ^= _RCON[index // 4 - 1]
        words.append([words[index - 4][pos] ^ temp[pos] for pos in range(4)])
    return [sum(words[base:base + 4], []) for base in range(0, 44, 4)]


def _aes_encrypt_block(round_keys, block):
    state = [block[pos] ^ round_keys[0][pos] for pos in range(16)]
    for rnd in range(1, 11):
        state = [_SBOX[item] for item in state]
        # ShiftRows（列优先存放）
        state = [state[(pos + 4 * (pos % 4)) % 16] for pos in range(16)]
        if rnd != 10:
            mixed = []
            for col in range(4):
                a0, a1, a2, a3 = state[4 * col:4 * col + 4]
                total = a0 ^ a1 ^ a2 ^ a3
                mixed.append(a0 ^ total ^ _xtime(a0 ^ a1))
                mixed.append(a1 ^ total ^ _xtime(a1 ^ a2))
                mixed.append(a2 ^ total ^ _xtime(a2 ^ a3))
                mixed.append(a3 ^ total ^ _xtime(a3 ^ a0))
            state = mixed
        state = [state[pos] ^ round_keys[rnd][pos] for pos in range(16)]
    return bytes(state)


# ============================================================ AES-128-CCM（L=7, tag=8）

def _ccm_b0(nonce, length, tag_len, length_field):
    flags = ((tag_len - 2) // 2) << 3 | (length_field - 1)
    return bytes([flags]) + nonce + int(length).to_bytes(length_field, "big")


def _ccm_ctr(round_keys, nonce, length_field, counter):
    prefix = bytes([length_field - 1]) + nonce
    return _aes_encrypt_block(round_keys, prefix + int(counter).to_bytes(length_field, "big"))


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def _ccm_seal(key, nonce, plaintext, tag_len=8, length_field=7):
    round_keys = _aes_expand(key)
    mac = _aes_encrypt_block(round_keys, _ccm_b0(nonce, len(plaintext), tag_len, length_field))
    data = bytes(plaintext)
    padding = (-len(data)) % 16
    padded = data + b"\x00" * padding
    for offset in range(0, len(padded), 16):
        mac = _aes_encrypt_block(round_keys, _xor(padded[offset:offset + 16], mac))
    out = bytearray()
    for index in range(0, len(data), 16):
        stream = _ccm_ctr(round_keys, nonce, length_field, index // 16 + 1)
        out += _xor(data[index:index + 16], stream)
    s0 = _ccm_ctr(round_keys, nonce, length_field, 0)
    return bytes(out) + _xor(mac[:tag_len], s0[:tag_len])


def _ccm_open(key, nonce, ciphertext, tag, tag_len=8, length_field=7):
    round_keys = _aes_expand(key)
    data = bytearray()
    for index in range(0, len(ciphertext), 16):
        stream = _ccm_ctr(round_keys, nonce, length_field, index // 16 + 1)
        data += _xor(ciphertext[index:index + 16], stream)
    mac = _aes_encrypt_block(round_keys, _ccm_b0(nonce, len(data), tag_len, length_field))
    padding = (-len(data)) % 16
    padded = bytes(data) + b"\x00" * padding
    for offset in range(0, len(padded), 16):
        mac = _aes_encrypt_block(round_keys, _xor(padded[offset:offset + 16], mac))
    s0 = _ccm_ctr(round_keys, nonce, length_field, 0)
    if not hmac.compare_digest(_xor(mac[:tag_len], s0[:tag_len]), bytes(tag)):
        raise ValueError("ccm tag mismatch")
    return bytes(data)


def cipher_msg(key, plaintext):
    """nonce(8) || ciphertext || tag(8)，与 Go 的 CipherMsg 一致。"""
    nonce = secrets.token_bytes(8)
    return nonce + _ccm_seal(key, nonce, plaintext)


def decipher_msg(key, blob):
    if len(blob) < 16:
        raise ValueError("cipher blob too short")
    return _ccm_open(key, blob[:8], blob[8:-8], blob[-8:])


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


# ============================================================ 三层帧

def _checksum_neg(data):
    return (-sum(data)) & 0xFF


def encode_conn(frame_type, body, seq):
    length = len(body) + 4
    if length > 255:
        raise ValueError("conn body too long")
    head = bytes([0xAA, 0x55, length, seq & 0xFF, frame_type]) + bytes(body)
    return head + bytes([_checksum_neg(head[2:])])


def decode_conn(buf):
    if len(buf) < 6 or buf[0] != 0xAA or buf[1] != 0x55:
        raise ValueError("conn sync mismatch")
    length = buf[2]
    body_len = length - 4
    if body_len < 0 or 5 + body_len > len(buf):
        raise ValueError("conn bad length")
    return buf[4], bytes(buf[5:5 + body_len]), buf[3]


def encode_security(cmd, body, seq):
    return bytes([cmd, seq & 0xFF, len(body)]) + bytes(body)


def decode_security(buf):
    if len(buf) < 3:
        raise ValueError("security frame too short")
    end = min(3 + buf[2], len(buf))
    return buf[0], bytes(buf[3:end]), buf[1]


def encode_biz(biz_type, body):
    length = len(body) + 4
    out = bytearray(length)
    out[0] = biz_type
    out[1] = length
    out[3:3 + len(body)] = body
    out[length - 1] = _checksum_neg(out[:length - 1])
    return bytes(out)


def decode_biz(buf):
    if len(buf) < 4:
        raise ValueError("biz frame too short")
    return bytes(buf[3:len(buf) - 1])


T1, T2, T3 = 0x01, 0x02, 0x03
C1, C2, C3, C4 = 0x01, 0x02, 0x03, 0x04
BIZ_TYPE_AC = 32


class Handshake:
    """握手状态机：出包构造 + 入包解析（对应 Go 的 proto.HandshakeState）。"""

    def __init__(self, advertis_data, open_id6):
        if len(advertis_data) < 11:
            raise ValueError("advertisData 太短: %d" % len(advertis_data))
        if len(open_id6) != 6:
            raise ValueError("openID6 必须 6 字节")
        self.advertis_data = bytes(advertis_data)
        self.open_id6 = bytes(open_id6)
        self.root_key = derive_root_key(self.advertis_data)
        self.session_key = None
        self.my_pri = None
        self.my_pub64 = None
        self.peer_pub64 = None
        self._conn_seq = secrets.randbelow(254) + 1
        self._sec_seq = secrets.randbelow(254) + 1

    def _next_conn(self):
        self._conn_seq = self._conn_seq % 255 + 1
        return self._conn_seq

    def _next_sec(self):
        self._sec_seq = self._sec_seq % 255 + 1
        return self._sec_seq

    def build_get_version(self):
        return encode_conn(T1, bytes([1, 0, 0, 0, 0, 0, 0, 0, 0, 0]), self._next_conn())

    def build_c1(self):
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C1, self.open_id6, self._next_sec())),
                           self._next_conn())

    def build_c2(self):
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C2, b"", self._next_sec())),
                           self._next_conn())

    def build_c3(self):
        if self.session_key is None:
            raise ValueError("需先完成 c2 才能发 c3")
        inner = cipher_msg(self.session_key, self.advertis_data)
        body = self.my_pub64 + inner
        return encode_conn(T2, cipher_msg(self.root_key, encode_security(C3, body, self._next_sec())),
                           self._next_conn())

    def build_biz(self, biz_body):
        if self.session_key is None:
            raise ValueError("需先完成握手")
        biz = encode_biz(BIZ_TYPE_AC, biz_body)
        return encode_conn(T3, cipher_msg(self.session_key, encode_security(C4, biz, self._next_sec())),
                           self._next_conn())

    def on_recv(self, raw):
        """返回 dict(kind, result, peer_pub64, biz_body)。"""
        frame_type, body, _seq = decode_conn(raw)
        info = {"kind": "unknown", "result": -1, "body": body}
        if frame_type == T1:
            info["kind"] = "t1"
            return info
        if frame_type in (T2, T3) and len(body) < 16:
            info["kind"] = "sec_error"
            return info
        if frame_type == T2:
            inner = decipher_msg(self.root_key, body)
        elif frame_type == T3:
            if self.session_key is None:
                raise ValueError("sessionKey 未就绪")
            inner = decipher_msg(self.session_key, body)
        else:
            return info
        cmd, sec_body, _ = decode_security(inner)
        if cmd == C1:
            info["kind"] = "c1"
            info["result"] = sec_body[0] if sec_body else -1
        elif cmd == C2:
            info["kind"] = "c2"
            info["peer_pub64"] = sec_body
        elif cmd == C3:
            info["kind"] = "c3"
            info["result"] = sec_body[0] if sec_body else -1
        elif cmd == C4:
            info["kind"] = "biz"
            info["biz_body"] = decode_biz(sec_body)
        else:
            info["kind"] = "unknown_sec"
        return info


# ============================================================ 空调业务帧

MODE_AUTO, MODE_COOL, MODE_DRY, MODE_HEAT, MODE_FAN, MODE_SMART_DRY = 1, 2, 3, 4, 5, 6
WIND_LOW, WIND_MID, WIND_HIGH, WIND_FULL, WIND_AUTO = 40, 60, 80, 100, 102

MODE_NAMES = {MODE_AUTO: "auto", MODE_COOL: "cool", MODE_DRY: "dry",
              MODE_HEAT: "heat", MODE_FAN: "fan", MODE_SMART_DRY: "smart_dry"}
WIND_NAMES = {WIND_LOW: "low", WIND_MID: "mid", WIND_HIGH: "high",
              WIND_FULL: "full", WIND_AUTO: "auto"}
MODE_BY_NAME = {value: key for key, value in MODE_NAMES.items()}
WIND_BY_NAME = {value: key for key, value in WIND_NAMES.items()}

MODE_LABELS = {"auto": "自动", "cool": "制冷", "dry": "除湿",
               "heat": "制热", "fan": "送风", "smart_dry": "智干燥"}
WIND_LABELS = {"low": "低", "mid": "中", "high": "高", "full": "强劲", "auto": "自动"}

# 温度曲线文本：每 4 位一段，前两位是温度或特殊状态，后两位是该段分钟数
CURVE_OFF = 88   # 关机（后续温度段会重新开机，模式保持不变）
CURVE_FAN = 77   # 纯吹风（后续温度段恢复原模式）
CURVE_TEMP_MIN, CURVE_TEMP_MAX = 16, 30
CURVE_MIN_MIN, CURVE_MAX_MIN = 1, 99


def _normalize_curve_temp(value):
    try:
        number = float(value)
    except Exception:
        return None
    if abs(number - CURVE_OFF) < 1e-6:
        return CURVE_OFF
    if abs(number - CURVE_FAN) < 1e-6:
        return CURVE_FAN
    if number < CURVE_TEMP_MIN or number > CURVE_TEMP_MAX:
        return None
    doubled = int(number * 2.0 + 0.5)
    if abs(number * 2.0 - doubled) > 1e-6:
        return None
    snapped = doubled / 2.0
    if abs(snapped - round(snapped)) < 1e-6:
        return int(round(snapped))
    return snapped


def parse_curve_text(text):
    """解析温度曲线文本，返回 (segments, error)。

    每段支持两种写法：
      - 整数温度/特殊状态：4 位，如 2701（27℃ 1 分钟）、8801（关机 1 分钟）
      - 带 0.5℃ 小数：如 28.5_99（28.5℃ 99 分钟）
    段之间空格可选；分钟数 1-99；解析失败返回 (None, 错误说明)。
    """
    raw = str(text or "")
    pos = 0
    length = len(raw)
    segments = []
    while pos < length:
        while pos < length and raw[pos].isspace():
            pos += 1
        if pos >= length:
            break
        piece = raw[pos:pos + 7]
        if (len(piece) == 7 and piece[0:2].isdigit() and piece[2] == "."
                and piece[3].isdigit() and piece[4] == "_" and piece[5:7].isdigit()):
            temp_token = piece[:4]
            minutes = int(piece[5:7])
            pos += 7
        elif pos + 4 <= length and raw[pos:pos + 4].isdigit():
            piece = raw[pos:pos + 4]
            temp_token = piece[:2]
            minutes = int(piece[2:4])
            pos += 4
        else:
            return None, "第 %d 段格式错误，应为 2801 或 28.5_99" % (len(segments) + 1)
        temp = _normalize_curve_temp(temp_token)
        if temp is None:
            return None, "第 %d 段温度只能是 16-30（0.5 步进）或 77/88" % (len(segments) + 1)
        if minutes < CURVE_MIN_MIN or minutes > CURVE_MAX_MIN:
            return None, "第 %d 段分钟数需在 1-99" % (len(segments) + 1)
        segments.append([temp, minutes])
    if not segments:
        return None, "曲线为空"
    return segments, ""


def format_curve_text(segments):
    """把曲线段列表格式化成 '2805 28.5_99 2630' 这样的文本。"""
    parts = []
    for item in segments or []:
        try:
            temp = _normalize_curve_temp(item[0])
            minutes = int(item[1])
        except Exception:
            continue
        if temp is None:
            continue
        temp_float = float(temp)
        if abs(temp_float - round(temp_float)) < 1e-6:
            parts.append("%02d%02d" % (int(round(temp_float)), minutes))
        else:
            parts.append("%.1f_%02d" % (temp_float, minutes))
    return " ".join(parts)


def clear_timing_fields(state):
    """清空控制帧里的定时字段：定时/曲线帧只生效一次，后续帧不能再带着旧定时重发。"""
    state.timing_type = 0
    state.timing_is_valid = 0
    state.timing_on_switch = 0
    state.timing_off_switch = 0
    state.timing_on_minute = 0
    state.timing_off_minute = 0

# 美居 app 的功能开关：属性帧（0xB0 单个属性块）与 0x40 控制帧两套下发方式。
# 属性 id 与 lua 插件 ac22040057.dec.lua 的 jsonToData 分支一致。
PROP_FEATURES = {
    "against_cool": (0x42, 0x00),        # 防直吹，值 0-3
    "auto_against_cool": (0x26, 0x02),   # 自动防直吹，0/1
    "no_wind_sense": (0x18, 0x00),       # 无风感，0/1
    "prevent_super_cool": (0x49, 0x00),  # 防过冷，0/1（数据固定 5 字节）
    "self_clean": (0x39, 0x00),          # 自清洁，0/1
}

FRAME_FEATURES = {
    "sleep": "cosy_sleep_mode",      # 舒睡：frame[18] bit0-1
    "turbo": "strong",               # 强劲：frame[18] bit5
    "power_save": "power_save",      # 省电：frame[18] bit3
    "eco": "eco_func",               # 节能：frame[19] bit7
    "elec_heat": "elec_heat",        # 电辅热：frame[19] bit3
    "natural_wind": "natural_wind",  # 自然风：frame[27] bit6
    "buzzer": "btn_sound",           # 蜂鸣：frame[11] bit6
}

FEATURE_ORDER = ("against_cool", "auto_against_cool", "no_wind_sense", "prevent_super_cool",
                 "self_clean", "sleep", "turbo", "eco", "elec_heat", "natural_wind",
                 "buzzer", "power_save")

FEATURE_LABELS = {
    "against_cool": "防直吹", "auto_against_cool": "自动防直吹", "no_wind_sense": "无风感",
    "prevent_super_cool": "防过冷", "self_clean": "自清洁", "sleep": "舒睡",
    "turbo": "强劲", "eco": "节能", "elec_heat": "电辅热", "natural_wind": "自然风",
    "buzzer": "蜂鸣", "power_save": "省电",
}

_CRC8854 = (
    0, 94, 188, 226, 97, 63, 221, 131, 194, 156, 126, 32, 163, 253, 31, 65,
    157, 195, 33, 127, 252, 162, 64, 30, 95, 1, 227, 189, 62, 96, 130, 220,
    35, 125, 159, 193, 66, 28, 254, 160, 225, 191, 93, 3, 128, 222, 60, 98,
    190, 224, 2, 92, 223, 129, 99, 61, 124, 34, 192, 158, 29, 67, 161, 255,
    70, 24, 250, 164, 39, 121, 155, 197, 132, 218, 56, 102, 229, 187, 89, 7,
    219, 133, 103, 57, 186, 228, 6, 88, 25, 71, 165, 251, 120, 38, 196, 154,
    101, 59, 217, 135, 4, 90, 184, 230, 167, 249, 27, 69, 198, 152, 122, 36,
    248, 166, 68, 26, 153, 199, 37, 123, 58, 100, 134, 216, 91, 5, 231, 185,
    140, 210, 48, 110, 237, 179, 81, 15, 78, 16, 242, 172, 47, 113, 147, 205,
    17, 79, 173, 243, 112, 46, 204, 146, 211, 141, 111, 49, 178, 236, 14, 80,
    175, 241, 19, 77, 206, 144, 114, 44, 109, 51, 209, 143, 12, 82, 176, 238,
    50, 108, 142, 208, 83, 13, 239, 177, 240, 174, 76, 18, 145, 207, 45, 115,
    202, 148, 118, 40, 171, 245, 23, 73, 8, 86, 180, 234, 105, 55, 213, 139,
    87, 9, 235, 181, 54, 104, 138, 212, 149, 203, 41, 119, 244, 170, 72, 22,
    233, 183, 85, 11, 136, 214, 52, 106, 43, 117, 151, 201, 74, 20, 246, 168,
    116, 42, 200, 150, 21, 75, 169, 247, 182, 232, 10, 84, 215, 137, 107, 53,
)


def _make_sum(data, count):
    return (255 - sum(data[:count]) + 1) & 0xFF


def _crc8854(data, count):
    value = 0
    for index in range(count):
        value = _CRC8854[value ^ data[index]]
    return value


class ACState:
    """控制帧编码所需状态，默认值与 Go 的 NewACState 一致。"""

    def __init__(self):
        self.run_status = 0
        self.control_source = 1
        self.i_mode = 0
        self.child_sleep_mode = 0
        self.timing_type = 0
        self.quick_chk_sts = 0
        self.btn_sound = 1
        self.mode = MODE_COOL
        self.temp_set = 26.0
        self.temp_mode_switch = 0
        self.wind_speed = WIND_AUTO
        self.timing_is_valid = 0
        self.timing_on_switch = 0
        self.timing_off_switch = 0
        self.timing_on_minute = 0
        self.timing_off_minute = 0
        self.cosy_wind = 0
        self.left_up_down = 0
        self.right_up_down = 0
        self.left_left_right = 0
        self.right_left_right = 0
        self.cosy_sleep_mode = 0
        self.alm_sleep = 0
        self.power_save = 0
        self.farce_wind = 0
        self.strong = 0
        self.energy_save = 0
        self.body_sense = 0
        self.wisdom_eye = 0
        self.chg_of_air = 0
        self.diy_func = 0
        self.elec_heat = 0
        self.elec_heat_forced = 0
        self.clean_up_func = 0
        self.eco_func = 0
        self.sleep_func_state = 0
        self.tubro_func_state = 0
        self.against_cool = 0
        self.night_light = 0
        self.pmv = 0
        self.dust_flow = 0
        self.clean_fan_run_time = 0
        self.sleep_temps = [26.0] * 10
        self.comfort_sleep_time = 10
        self.natural_wind = 0
        self.temp_set2 = 26.0
        self.humidity = 0
        self.down_wind = 0
        self.cseco = 0
        self.order = 1


def _round_half(value):
    return int(value + 0.5) if value >= 0 else -int(-value + 0.5)


def _check_temp(value):
    temp = _round_half(value)
    return 17 if temp < 17 else (30 if temp > 30 else temp)


def build_control_frame(state):
    """控制帧：opcode 0x40，37 字节。"""
    frame = bytearray(37)
    frame[0] = 0xAA
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10] = 64
    state.control_source = 1
    frame[11] = (((state.btn_sound & 1) << 6) | ((state.quick_chk_sts & 1) << 5) |
                 ((state.timing_type & 1) << 4) | ((state.child_sleep_mode & 1) << 3) |
                 ((state.i_mode & 1) << 2) | ((state.control_source & 1) << 1) |
                 (state.run_status & 1))
    frame[12] = (state.mode & 7) << 5
    tenth = _round_half(10 * state.temp_set)
    if 160 <= tenth <= 300:
        frame[12] |= (tenth // 10 - 16) & 15
    if tenth % 10 == 5:
        frame[12] |= 16
    elif tenth % 10 != 0:
        raise ValueError("温度只能是 0.5 的整数倍: %s" % state.temp_set)
    frame[13] = ((state.timing_is_valid & 1) << 7) | (state.wind_speed & 127)
    if state.timing_type == 1:
        frame[14] = (state.timing_on_switch << 7) | (state.timing_on_hour << 2) | (state.timing_on_minute // 15)
        frame[15] = (state.timing_off_switch << 7) | (state.timing_off_hour << 2) | (3 & state.timing_off_minute)
        frame[16] = ((state.timing_on_minute % 15) << 4) | (state.timing_off_minute % 15)
    else:
        # 相对分钟模式：14/15 字节 = 开关位 + (小时*4+步长)，步长 15 分钟一档；
        # 16 字节高/低半字节分别是“开/关”的分钟余数（15-余数，15 表示 0 分钟）。
        on_minutes = state.timing_on_minute if state.timing_on_switch == 1 else 0
        off_minutes = state.timing_off_minute if state.timing_off_switch == 1 else 0
        if on_minutes > 0:
            frame[14] = 128 | ((on_minutes // 15) & 127)
        else:
            frame[14] = 127
        if off_minutes > 0:
            frame[15] = 128 | ((off_minutes // 15) & 127)
        else:
            frame[15] = 127
        frame[16] = (((15 - on_minutes % 15) & 15) << 4) | ((15 - off_minutes % 15) & 15)
    if state.cosy_wind == 0:
        frame[17] = 48 | ((state.right_left_right & 1) << 0) | ((state.left_left_right & 1) << 1) \
            | ((state.right_up_down & 1) << 2) | ((state.left_up_down & 1) << 3)
    elif state.cosy_wind < 10:
        frame[17] = state.cosy_wind + 16
    else:
        frame[17] = state.cosy_wind + 22
    frame[18] = ((3 & state.cosy_sleep_mode) | (state.alm_sleep << 2) | (state.power_save << 3) |
                 (state.farce_wind << 4) | (state.strong << 5) | (state.energy_save << 6) |
                 (state.body_sense << 7))
    state.chg_comfort_sleep = 1 if state.cosy_sleep_mode > 0 else 0
    frame[19] = ((state.wisdom_eye << 0) | (state.chg_of_air << 1) | (state.diy_func << 2) |
                 (state.elec_heat << 3) | (state.elec_heat_forced << 4) | (state.clean_up_func << 5) |
                 (state.chg_comfort_sleep << 6) | (state.eco_func << 7))
    frame[20] = ((state.sleep_func_state << 0) | (state.tubro_func_state << 1) |
                 (state.temp_mode_switch << 2) | (state.against_cool << 3) |
                 (state.night_light << 4) | (state.pmv << 5) | (state.dust_flow << 6) |
                 (state.clean_fan_run_time << 7))
    for index in range(5):
        low = _check_temp(state.sleep_temps[index * 2]) - 17
        high = _check_temp(state.sleep_temps[index * 2 + 1]) - 17
        frame[21 + index] = low | (high << 4)
    frame[26] = 0
    for index in range(8):
        if _round_half(10 * state.sleep_temps[index]) % 10 == 5:
            frame[26] |= 1 << index
    frame[27] = 0
    if _round_half(10 * state.sleep_temps[8]) % 10 == 5:
        frame[27] |= 16
    if _round_half(10 * state.sleep_temps[9]) % 10 == 5:
        frame[27] |= 32
    frame[27] |= 15 & state.comfort_sleep_time
    frame[27] |= (8 & state.pmv) << 4
    frame[27] |= (1 & state.natural_wind) << 6
    frame[28] = (7 & state.pmv) << 5
    tenth2 = _round_half(10 * state.temp_set2 + 0.5)
    frame[28] |= (tenth2 // 10 - 12) & 31
    frame[29] = (127 & state.humidity) + 128
    frame[30] = (1 & state.down_wind) << 7
    frame[31] = 0
    frame[32] = state.cseco & 0xFF
    frame[33] = 0
    frame[34] = state.order & 0xFF
    frame[35] = _crc8854(frame[10:], 25)
    frame[1] = 36
    frame[36] = _make_sum(frame[1:], 35)
    return bytes(frame)


def build_property_frame(blocks, order=1):
    """0xB0 属性控制帧：只带指定属性块（固定风向角度用 0x79/0x7A 块）。

    帧尾是 序号 + CRC8（CRC 只覆盖到序号之前，与 lua 插件 crc8_854(body, 0, cursor) 一致），
    外层再做一次 makeSum。
    """
    body = bytearray()
    body.append(0xB0)
    body.append(len(blocks) & 0xFF)
    for block in blocks:
        body.extend(bytearray(block))
    body.append(order & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 2
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


# 固定风向角度只有 5 个档位：美居面板（T0xAC_22040057/weex.js 的 standardUDangle/
# standardLRangle）就是“1段/2段/3段/4段/5段”对应 1/25/50/75/100，回读值也按这 5 个值比较。
ANGLE_STEPS = (1, 25, 50, 75, 100)


def snap_angle(value):
    """把任意值吸附到设备支持的 5 档固定角度。

    设备对其它值（实测 40 之类）也会存进属性、0xB1 也能读回，但导风板不动，
    所以下发前统一吸附到最近的档位。
    """
    try:
        number = int(value or 0)
    except Exception:
        number = 0
    return min(ANGLE_STEPS, key=lambda step: abs(step - number))


def build_angle_payload(kind, value=0, order=1):
    """固定风向角度下发帧：UD 用 0x09 块，LR 用 0x0A 块，数据为单个档位值。

    对应 lua 插件 jsonToData 的 wind_swing_ud_angle / wind_swing_lr_angle 分支：
    属性块 = [id, 0x00, 0x01, 档位]，档位只认 1/25/50/75/100（见 snap_angle）。
    """
    block_id = 0x0A if str(kind or "").lower() == "lr" else 0x09
    block = [block_id, 0x00, 0x01, snap_angle(value)]
    return build_property_frame([block], order)


def build_prop_payload(ident, sub, value, order=1):
    """单个属性块的控制帧（0xB0）：防直吹 0x42 / 无风感 0x18 / 自清洁 0x39 等。

    0x49（防过冷）在 lua 里固定 5 字节数据 [值, 0xFF, 0xFF, 0xFF, 0xFF]，其余属性 1 字节。
    """
    ident = int(ident) & 0xFF
    if ident == 0x49:
        data = [int(value) & 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
    else:
        data = [int(value) & 0xFF]
    block = [ident, int(sub) & 0xFF, len(data)] + data
    return build_property_frame([block], order)


# 固定风向角度相关属性 id：0x09/0x0A 为单个固定角度，0x79/0x7A 为上限/下限/记忆
ANGLE_QUERY_PROPS = ((0x79, 0x00), (0x7A, 0x00), (0x09, 0x00), (0x0A, 0x00))

# 连通后逐个查询的属性：固定风向角度 + 防直吹等开关当前值（0xB1 一次只带一个）
FEATURE_QUERY_PROPS = ((0x42, 0x00), (0x18, 0x00), (0x26, 0x02), (0x39, 0x00),
                       (0x49, 0x00))
QUERY_PROPS = ANGLE_QUERY_PROPS + FEATURE_QUERY_PROPS


def build_property_query(props=None, order=None):
    """0xB1 属性查询帧：body = B1 | N | (id,sub)*N | seq | crc，外层 cType=0x03。

    与 lua 插件 jsonToData 的 query 分支一致：seq 取 1-254，CRC8 只覆盖到 seq 之前，
    外层再做一次 makeSum。设备只用这个帧回固定风向角度，0xC0 固定状态帧里没有角度。
    """
    props = list(ANGLE_QUERY_PROPS if props is None else props)
    if order is None:
        order = secrets.randbelow(254) + 1
    body = bytearray()
    body.append(0xB1)
    body.append(len(props) & 0xFF)
    for ident, sub in props:
        body.append(int(ident) & 0xFF)
        body.append(int(sub) & 0xFF)
    body.append(int(order) & 0xFF)
    body.append(_crc8854(body, len(body)))
    total = len(body) + 12
    frame = bytearray(total)
    frame[0] = 0xAA
    frame[1] = len(body) + 11
    frame[2] = 0xAC
    frame[8] = 2
    frame[9] = 3
    frame[10:10 + len(body)] = body
    frame[total - 1] = _make_sum(frame[1:], total - 2)
    return bytes(frame)


def parse_property_reply(frame):
    """解析 0xB1 属性回包，返回 {"ud": {...}, "lr": {...}}。

    回包 body（去掉 10 字节帧头）= B1 | N | (id, sub, len_hi, len_lo, data*len)*N | seq | crc | sum，
    与请求帧不同，长度字段是 2 字节大端；长度 0 表示该机型没有这个属性。
    """
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return angles
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        if sub != 0:
            continue
        if not data:
            if ident in (0x79, 0x7A):
                key = "ud" if ident == 0x79 else "lr"
                angles.setdefault(key, {})["range_missing"] = True
            continue
        if ident in (0x79, 0x7A) and length >= 3:
            key = "ud" if ident == 0x79 else "lr"
            angles.setdefault(key, {}).update({
                "up": int(data[0]), "down": int(data[1]), "remember": int(data[2])})
        elif ident in (0x09, 0x0A):
            key = "ud" if ident == 0x09 else "lr"
            angles.setdefault(key, {})["cur"] = int(data[0])
    return angles


def parse_property_values(frame):
    """解析 0xB1 回包里的所有属性块，返回 {(id, sub): [data...]}。

    块结构 = [id, sub, len_hi, len_lo, data*len]；data 为空表示该机型不支持此属性。
    与 parse_property_reply 的区别：这里不做角度语义解释，供防直吹等属性开关回显用。
    """
    values = {}
    body = frame[10:] if len(frame) > 10 else b""
    if len(body) < 4 or body[0] != 0xB1:
        return values
    count = body[1]
    cursor = 2
    for _ in range(count):
        if cursor + 4 > len(body):
            break
        ident = body[cursor]
        sub = body[cursor + 1]
        length = (body[cursor + 2] << 8) | body[cursor + 3]
        data = body[cursor + 4:cursor + 4 + length]
        cursor += 4 + length
        values[(ident, sub)] = list(data)
    return values


def parse_angle_blocks(frame):
    """从业务帧里扫角度属性块，返回 {"ud": {...}, "lr": {...}}（扫不到就是空字典）。

    块结构统一为 [id, sub, len, data...]：
    - 0x79/0x7A：len=3，data=[上限, 下限, 记忆]（固定风向角度范围）
    - 0x09/0x0A：len=1，data=[角度]（当前固定角度）
    """
    angles = {}
    body = frame[10:] if len(frame) > 10 else b""
    for block_id, key in ((0x79, "ud"), (0x7A, "lr")):
        for index in range(2, max(2, len(body) - 5)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 3:
                continue
            angles.setdefault(key, {})
            angles[key].update({"up": int(body[index + 3]), "down": int(body[index + 4]),
                                "remember": int(body[index + 5])})
            break
    for block_id, key in ((0x09, "ud"), (0x0A, "lr")):
        for index in range(2, max(2, len(body) - 3)):
            if body[index] != block_id or body[index + 1] != 0 or body[index + 2] != 1:
                continue
            angles.setdefault(key, {})
            angles[key]["cur"] = int(body[index + 3])
            break
    return angles


def build_query_frame(order, sound=0):
    """查询帧：opcode 0x41，24 字节。"""
    frame = bytearray(24)
    frame[0] = 0xAA
    frame[1] = 23
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10] = 65
    frame[11] = ((sound & 1) << 6) | 33
    frame[12] = 0
    frame[13] = 255
    frame[14] = 3
    frame[15] = 255
    frame[16] = 0
    frame[17] = 2
    frame[18] = 0
    frame[19] = 0
    frame[20] = 0
    frame[21] = order & 0xFF
    frame[22] = _crc8854(frame[10:], 12)
    frame[23] = _make_sum(frame[1:], 22)
    return bytes(frame)


def build_screen_toggle(order=1, buzzer_on=True):
    """屏显（整机 LED 显示）切换帧，36 字节。

    来源：美居插件 ac22040057 反编译 lua 的 jsonToData 里 KEY_SCREEN_DISPLAY 分支：
    body 固定 [41 C1 00 FF 02 FF 02 02 ... random crc]，蜂鸣关时第二字节改 0x81。
    帧内容与“开/关”无关（设备只认“切换”），所以要确定当前状态只能回读 0xC0 的
    body[14] 高 3 位（0x07 = 熄屏，其余 = 亮屏）。
    """
    body = bytearray(25)
    body[0] = 0x41
    body[1] = 0xC1 if buzzer_on else 0x81
    body[3] = 0xFF
    body[4] = 0x02
    body[5] = 0xFF
    body[6] = 0x02
    body[7] = 0x02
    body[23] = int(order or 1) & 0xFF
    body[24] = _crc8854(body, 23)
    frame = bytearray(36)
    frame[0] = 0xAA
    frame[1] = 35
    frame[2] = 0xAC
    frame[8] = 0
    frame[9] = 3
    frame[10:35] = body
    frame[35] = _make_sum(frame[1:], 34)
    return bytes(frame)


def parse_status_frame(frame):
    """解析 0xC0 状态回包（对应 Go 的 ParseStatusFrame）。"""
    if not frame or frame[0] != 0xAA:
        raise ValueError("not an appliance frame")
    total = frame[1] + 1
    if _make_sum(frame[1:], total - 1) != 0:
        raise ValueError("checksum fail")
    if frame[10] != 0xC0:
        raise ValueError("非 0xC0 状态帧, opcode=%#x" % frame[10])
    body = frame[10:]

    def at(index):
        """越界读 0：设备回了短帧也不能抛异常。"""
        return body[index] if index < len(body) else 0

    status = {"raw": _hex(frame)}
    status["fault"] = 1 if 128 & at(1) else 0
    status["power"] = 1 if 1 & at(1) else 0
    status["mode"] = (224 & at(2)) >> 5
    status["mode_name"] = MODE_NAMES.get(status["mode"], str(status["mode"]))
    temp = float(16 + (15 & at(2)))
    if 16 & at(2):
        temp += 0.5
    status["temp_set"] = temp
    status["wind_speed"] = at(3)
    status["wind_name"] = WIND_NAMES.get(at(3), str(at(3)))
    status["swing_lr"] = 0
    status["swing_ud"] = 0
    status["wind_lr"] = 0
    status["wind_ud"] = 0
    if (240 & at(7)) == 48:
        # S[7] 低 4 位：bit0-1 左右导风板代码，bit2-3 上下导风板代码，3=摆动
        status["wind_lr"] = at(7) & 0x03
        status["wind_ud"] = (at(7) >> 2) & 0x03
        status["swing_lr"] = 1 if status["wind_lr"] else 0
        status["swing_ud"] = 1 if status["wind_ud"] else 0
    status["strong"] = 1 if 32 & at(8) else 0
    status["elec_heat"] = 1 if 8 & at(9) else 0
    status["eco"] = 1 if 16 & at(9) else 0
    # 与 0x40 控制帧同源的状态位（对照 lua binToModel）：S[8] 舒睡/省电、S[9] 自然风、
    # S[10] 防直吹。位定义来自插件，机型不支持时设备不会置位，只影响开关回显。
    status["sleep"] = at(8) & 0x03
    status["power_save"] = 1 if 8 & at(8) else 0
    status["natural_wind"] = 1 if 2 & at(9) else 0
    status["comfort_sleep"] = 1 if 64 & at(9) else 0
    status["against_cool"] = 1 if 32 & at(10) else 0
    # 室内/室外温度：S[11]/S[12] 为偏移后的半度值，S[15] 为小数位；无效值给 None
    status["temp_in"] = None
    status["temp_out"] = None
    if 30 <= at(11) <= 130:
        tin = float(int((at(11) - 50) / 2))
        tin = tin - 0.1 * (at(15) & 15) if tin < 0 else tin + 0.1 * (at(15) & 15)
        status["temp_in"] = round(tin, 1)
    if 30 <= at(12) <= 130:
        tout = (at(12) - 50) / 2.0 + 0.1 * ((at(15) >> 4) & 15)
        status["temp_out"] = round(tout, 1)
    status["temp_set2"] = float(12 + (31 & at(13)))
    if 16 & at(2):
        status["temp_set2"] += 0.5
    status["screen"] = (112 & at(14)) >> 4
    status["err_code"] = at(16)
    return status


# ============================================================ BLE 传输层

# FFA0/FFA1/FFA2/CCCD 的 UUID 与 MTU 都由 Java 桥内部处理（见 MideaBleBridge.java）
_MIDEA_COMPANY_ID = 0x06A8


def _sdk_int():
    try:
        from android.os import Build
        return int(Build.VERSION.SDK_INT)
    except Exception:
        return 21


_BRIDGE_DEX_B64 = (
    "ZGV4CjAzOACtaXGL+8Hbx5ZcjJC8XnooBja9IQtIhmu4OgAAcAAAAHhWNBIAAAAAAAAAAOg5AAAPAQAAcAAAAC8AAACsBAAA"
    "TAAAAGgFAAAgAAAA+AgAAJEAAAD4CQAABQAAAIAOAACYKwAAIA8AADImAAA0JgAAPSYAAEAmAABEJgAARyYAAG0mAACTJgAA"
    "uSYAAN8mAADpJgAA8SYAAPUmAAD7JgAA/iYAAAknAAANJwAAEicAABUnAAAaJwAAHicAACInAAAoJwAAKycAAC4nAAAyJwAA"
    "NicAADonAABAJwAARycAAG0nAACSJwAAtScAAOAnAAARKAAAPigAAGgoAACOKAAAuSgAAN4oAAABKQAAJCkAAFEpAAB2KQAA"
    "kSkAAK0pAADDKQAA2CkAAOwpAAAOKgAAMioAAFQqAAB2KgAAlioAALoqAADfKgAA/yoAAB4rAAA1KwAASisAAF4rAAB0KwAA"
    "iCsAAKMrAAC6KwAA0isAAOorAAAALAAAEiwAACQsAAA2LAAAZCwAAJIsAACdLAAArSwAAMIsAADPLAAA3iwAAOcsAADxLAAA"
    "9iwAAPksAAD9LAAAAi0AAAYtAAALLQAAES0AABYtAAAcLQAAIi0AAC4tAAAxLQAANS0AADktAAA+LQAAQy0AAEgtAABMLQAA"
    "Ty0AAFMtAABZLQAAbi0AAHotAACGLQAAky0AAKAtAACtLQAAui0AAMctAADULQAA4S0AAO4tAAD7LQAACC4AABUuAAAiLgAA"
    "Ly4AADwuAABILgAAVS4AAGIuAABvLgAAfC4AAIkuAACWLgAAoi4AAK4uAAC6LgAAxi4AANIuAADeLgAA6i4AAPcuAAAALwAA"
    "CS8AABUvAAAdLwAALC8AADcvAAA+LwAARC8AAFEvAABeLwAAZi8AAG0vAAB0LwAAfS8AAIovAACeLwAApS8AALEvAAC7LwAA"
    "zS8AAOAvAAAAMAAAIjAAAEIwAABmMAAAlzAAALgwAADTMAAA8zAAAAkxAAAkMQAAMTEAAD4xAABMMQAAVjEAAHMxAACPMQAA"
    "pzEAAMoxAADnMQAA/jEAABQyAAAgMgAAKjIAADYyAAA8MgAASDIAAFYyAABbMgAAZzIAAHMyAACKMgAAoTIAAKsyAAC+MgAA"
    "zTIAANgyAADnMgAA9jIAAAczAAAQMwAAHzMAACszAAA4MwAASjMAAFMzAABdMwAAZjMAAGszAAB0MwAAfzMAAIkzAACRMwAA"
    "njMAAKQzAACqMwAAsjMAAL4zAADLMwAA2DMAAN8zAADzMwAADDQAACM0AAA8NAAATzQAAF00AABrNAAAeTQAAI80AACZNAAA"
    "nzQAAKo0AAC8NAAAxjQAANM0AADhNAAA7TQAAPg0AAAANQAADTUAABk1AAAeNQAAKzUAADk1AABENQAATzUAAFg1AABmNQAA"
    "hTUAAJE1AACeNQAAqDUAALY1AAC8NQAAwzUAAM41AADVNQAA3TUAAOc1AADvNQAA+TUAAP81AAAGNgAAEzYAAB82AAAmNgAA"
    "LzYAADI2AAA9NgAASDYAAF02AABuNgAAeDYAAIc2AACTNgAAmzYAAJ42AAANAAAAEQAAABYAAAAdAAAAHgAAAB8AAAAgAAAA"
    "IQAAACIAAAAjAAAAJAAAACUAAAAmAAAAJwAAACgAAAApAAAAKgAAACsAAAAsAAAALQAAAC4AAAAvAAAAMAAAADEAAAAyAAAA"
    "MwAAADQAAAA1AAAANgAAADcAAAA4AAAAOQAAADoAAAA7AAAAPAAAAD0AAAA+AAAAPwAAAEAAAABCAAAAQwAAAEUAAABGAAAA"
    "UAAAAFoAAABiAAAAZAAAAA8AAAAAAAAAGCUAABAAAAAAAAAAICUAABEAAAABAAAAAAAAABIAAAABAAAAKCUAABMAAAABAAAA"
    "GCUAABQAAAABAAAAMCUAABUAAAABAAAAOCUAABcAAAADAAAAAAAAABcAAAAEAAAAAAAAABoAAAAEAAAAMCUAABcAAAAFAAAA"
    "AAAAABsAAAAFAAAARCUAABwAAAAFAAAAUCUAABoAAAAHAAAAXCUAABoAAAAHAAAAZCUAABoAAAAIAAAAbCUAABoAAAAIAAAA"
    "ZCUAABoAAAAJAAAAZCUAABcAAAALAAAAAAAAABcAAAANAAAAAAAAABkAAAAPAAAAGCUAABcAAAAQAAAAAAAAABcAAAARAAAA"
    "AAAAABcAAAATAAAAAAAAABcAAAAUAAAAAAAAABcAAAAhAAAAAAAAABkAAAAhAAAAGCUAABoAAAAhAAAAMCUAABcAAAAjAAAA"
    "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"
    "AgAAAAEAAQACAAAAAAABAAEAAAAjAAAAAwAAACMAIwAlAAAAAwAAABEALAAGAAAABAAAABEALAAGAAEAAQAAAAcAAAABAAAA"
    "KQAAAAEAAAAIAAAAAQAAAAUAAAABAAAAIQAAAAEAAAAtAAAAAQAAAAAAAAACAAAAAQAOAAIAAAAFAAEAAwAAAAUAAQABAAAA"
    "AgAAAAUABwADAAAABQAHAAEAAAADAAAABQAIAAEAAAABAAAADAAAAAEAAAAOAAAAAQAAABEAAAABAAAAFAAAAAIAAAAYAAUA"
    "AQAAACgAAAADAAAAKAAQAAwAAAACAAAAKgAjAAIAAAAHACwAAgAAABEAIwACAAAAIgACAAEAAAAsAAAAByBwcm9wcz0AASgA"
    "AilWAAEsACQwMDAwMjkwMi0wMDAwLTEwMDAtODAwMC0wMDgwNWY5YjM0ZmIAJDAwMDBmZmEwLTAwMDAtMTAwMC04MDAwLTAw"
    "ODA1ZjliMzRmYgAkMDAwMGZmYTEtMDAwMC0xMDAwLTgwMDAtMDA4MDVmOWIzNGZiACQwMDAwZmZhMi0wMDAwLTEwMDAtODAw"
    "MC0wMDgwNWY5YjM0ZmIACDxjbGluaXQ+AAY8aW5pdD4AAj47AAQ+OylWAAFDAAlDQ0NEX1VVSUQAAkNJAANDSUkAAUkAA0lD"
    "SQACSUkAAklMAARJTExMAAFKAAFMAAJMQwACTEkAAkxMAARMTFpMAAVMTFpMSQAkTGFuZHJvaWQvYmx1ZXRvb3RoL0JsdWV0"
    "b290aEFkYXB0ZXI7ACNMYW5kcm9pZC9ibHVldG9vdGgvQmx1ZXRvb3RoRGV2aWNlOwAhTGFuZHJvaWQvYmx1ZXRvb3RoL0Js"
    "dWV0b290aEdhdHQ7AClMYW5kcm9pZC9ibHVldG9vdGgvQmx1ZXRvb3RoR2F0dENhbGxiYWNrOwAvTGFuZHJvaWQvYmx1ZXRv"
    "b3RoL0JsdWV0b290aEdhdHRDaGFyYWN0ZXJpc3RpYzsAK0xhbmRyb2lkL2JsdWV0b290aC9CbHVldG9vdGhHYXR0RGVzY3Jp"
    "cHRvcjsAKExhbmRyb2lkL2JsdWV0b290aC9CbHVldG9vdGhHYXR0U2VydmljZTsAJExhbmRyb2lkL2JsdWV0b290aC9CbHVl"
    "dG9vdGhNYW5hZ2VyOwApTGFuZHJvaWQvYmx1ZXRvb3RoL2xlL0JsdWV0b290aExlU2Nhbm5lcjsAI0xhbmRyb2lkL2JsdWV0"
    "b290aC9sZS9TY2FuQ2FsbGJhY2s7ACFMYW5kcm9pZC9ibHVldG9vdGgvbGUvU2NhblJlY29yZDsAIUxhbmRyb2lkL2JsdWV0"
    "b290aC9sZS9TY2FuUmVzdWx0OwArTGFuZHJvaWQvYmx1ZXRvb3RoL2xlL1NjYW5TZXR0aW5ncyRCdWlsZGVyOwAjTGFuZHJv"
    "aWQvYmx1ZXRvb3RoL2xlL1NjYW5TZXR0aW5nczsAGUxhbmRyb2lkL2NvbnRlbnQvQ29udGV4dDsAGkxhbmRyb2lkL29zL0J1"
    "aWxkJFZFUlNJT047ABRMYW5kcm9pZC9vcy9IYW5kbGVyOwATTGFuZHJvaWQvb3MvTG9vcGVyOwASTGFuZHJvaWQvdXRpbC9M"
    "b2c7ACBMY29tL3FnYi9taWRlYS9NaWRlYUJsZUJyaWRnZSQxOwAiTGNvbS9xZ2IvbWlkZWEvTWlkZWFCbGVCcmlkZ2UkMiQx"
    "OwAgTGNvbS9xZ2IvbWlkZWEvTWlkZWFCbGVCcmlkZ2UkMjsAIExjb20vcWdiL21pZGVhL01pZGVhQmxlQnJpZGdlJDM7AB5M"
    "Y29tL3FnYi9taWRlYS9NaWRlYUJsZUJyaWRnZTsAIkxkYWx2aWsvYW5ub3RhdGlvbi9FbmNsb3NpbmdDbGFzczsAI0xkYWx2"
    "aWsvYW5ub3RhdGlvbi9FbmNsb3NpbmdNZXRob2Q7AB5MZGFsdmlrL2Fubm90YXRpb24vSW5uZXJDbGFzczsAHUxkYWx2aWsv"
    "YW5ub3RhdGlvbi9TaWduYXR1cmU7ABVMamF2YS9sYW5nL0NoYXJhY3RlcjsAE0xqYXZhL2xhbmcvSW50ZWdlcjsAEkxqYXZh"
    "L2xhbmcvT2JqZWN0OwAUTGphdmEvbGFuZy9SdW5uYWJsZTsAEkxqYXZhL2xhbmcvU3RyaW5nOwAZTGphdmEvbGFuZy9TdHJp"
    "bmdCdWlsZGVyOwAVTGphdmEvbGFuZy9UaHJvd2FibGU7ABZMamF2YS91dGlsL0FycmF5RGVxdWU7ABZMamF2YS91dGlsL0Fy"
    "cmF5RGVxdWU8ABRMamF2YS91dGlsL0l0ZXJhdG9yOwAQTGphdmEvdXRpbC9MaXN0OwAQTGphdmEvdXRpbC9MaXN0PAAQTGph"
    "dmEvdXRpbC9VVUlEOwAsTGphdmEvdXRpbC9jb25jdXJyZW50L0NvbmN1cnJlbnRMaW5rZWRRdWV1ZTsALExqYXZhL3V0aWwv"
    "Y29uY3VycmVudC9Db25jdXJyZW50TGlua2VkUXVldWU8AAlNQVhfUVVFVUUADk1pZGVhQmxlQnJpZGdlABNNaWRlYUJsZUJy"
    "aWRnZS5qYXZhAAtOT1RJRllfVVVJRAANUFJFRkVSUkVEX01UVQAHU0RLX0lOVAAIU1ZDX1VVSUQAA1RBRwABVgACVkkAA1ZJ"
    "TAACVkwAA1ZMSQAEVkxJSQADVkxMAARWTExJAARWTExMAApXUklURV9VVUlEAAFaAAJaSQACWkwAA1pMSgADWkxMAANaTFoA"
    "AlpaAAFbAAJbQgAEW0I+OwATW0xqYXZhL2xhbmcvU3RyaW5nOwAKYWNjZXNzJDAwMAAKYWNjZXNzJDEwMAALYWNjZXNzJDEw"
    "MDAAC2FjY2VzcyQxMDAyAAthY2Nlc3MkMTAwOAALYWNjZXNzJDExMDAAC2FjY2VzcyQxMjAwAAthY2Nlc3MkMTMwMgALYWNj"
    "ZXNzJDE0MDIAC2FjY2VzcyQxNTAyAAthY2Nlc3MkMTYwMAALYWNjZXNzJDE2MDIAC2FjY2VzcyQxNjA4AAthY2Nlc3MkMTcw"
    "MAALYWNjZXNzJDE4MDAAC2FjY2VzcyQxOTAyAAphY2Nlc3MkMjAwAAthY2Nlc3MkMjAwMAALYWNjZXNzJDIxMDAAC2FjY2Vz"
    "cyQyMjAwAAthY2Nlc3MkMjMwMgALYWNjZXNzJDI0MDAAC2FjY2VzcyQyNTAwAAphY2Nlc3MkMzAwAAphY2Nlc3MkNDAwAAph"
    "Y2Nlc3MkNTAwAAphY2Nlc3MkNjAwAAphY2Nlc3MkNzAwAAphY2Nlc3MkODAwAAphY2Nlc3MkOTAwAAthY2Nlc3NGbGFncwAH"
    "YWRhcHRlcgAHYWRkTGFzdAAKYXBwQ29udGV4dAAGYXBwZW5kAA1hdHRhY2hDb250ZXh0AAlibHVldG9vdGgABWJ1aWxkAARj"
    "Y2NkAAtjY2NkRGVsYXlNcwALY2NjZFJldHJpZXMABmNoYXJBdAAFY2xlYXIABWNsb3NlAAdjb25uZWN0AAtjb25uZWN0R2F0"
    "dAASZGVzY3JpcHRvckF0dGVtcHRzAAVkaWdpdAAKZGlzY29ubmVjdAAIZGlzY292ZXIAEGRpc2NvdmVyU2VydmljZXMAEWRp"
    "c2NvdmVyeUF0dGVtcHRzABZkb3dufENDQ0Qg5YaZ5YWl5aSx6LSlIHN0YXR1cz0AFmRvd258Q0NDRCDlhpnlhaXooqvmi5Ln"
    "u50gcHJvcHM9ABZkb3dufEdBVFQg54q25oCB6ZSZ6K+vIHN0YXR1cz0AHmRvd258ZGlzY292ZXJTZXJ2aWNlcyDov5Tlm54g"
    "ZmFsc2UAK2Rvd258c2V0Q2hhcmFjdGVyaXN0aWNOb3RpZmljYXRpb24g6L+U5ZueIGZhbHNlABNkb3dufOacjeWKoeWPkeeO"
    "sOWksei0pSBzdGF0dXM9AA1kb3dufOacjeWKoeWPkeeOsOWksei0pTogABhkb3dufOacquaJvuWIsCBGRkEwL0ZGQTEvRkZB"
    "MiAACmRvd2586K6+5aSH5bey5pat5byAAA1kb3dufOmAmuefpeiuoumYheWksei0pTogAAtkcmFpbkxvY2tlZAALZHVtcC1l"
    "cnJvcjoADGR1bXBTZXJ2aWNlcwAIZW1pdFNjYW4AFWVycm9yfGNvbm5lY3RHYXR0IOi/lOWbnuepugAOZXJyb3J85omr5o+P"
    "5ZCv5Yqo5aSx6LSlOiAADGVycm9yfOaJvuS4jeWIsOiuvuWkhyAAD2Vycm9yfOacrOacuuayoeacieiTneeJmemAgumFjeWZ"
    "qAANZXJyb3J86JOd54mZ5omr5o+P5LiN5Y+v55SoAAtlcnJvcnzok53niZnmnKrlvIDlkK8ADGVycm9yfOi/nuaOpeWksei0"
    "pTogAApldmVudFF1ZXVlAAhmb3JEaWdpdAAKZnJvbVN0cmluZwAEZ2F0dAAKZ2F0dCBjbG9zZQAMZ2F0dENhbGxiYWNrAANn"
    "ZXQACmdldEFkYXB0ZXIACmdldEFkZHJlc3MAFWdldEFwcGxpY2F0aW9uQ29udGV4dAAVZ2V0Qmx1ZXRvb3RoTGVTY2FubmVy"
    "AAhnZXRCeXRlcwARZ2V0Q2hhcmFjdGVyaXN0aWMADWdldERlc2NyaXB0b3IACWdldERldmljZQANZ2V0TWFpbkxvb3BlcgAN"
    "Z2V0UHJvcGVydGllcwAPZ2V0UmVtb3RlRGV2aWNlAAdnZXRSc3NpAA1nZXRTY2FuUmVjb3JkAApnZXRTZXJ2aWNlAAtnZXRT"
    "ZXJ2aWNlcwAQZ2V0U3lzdGVtU2VydmljZQAHZ2V0VXVpZAAIZ2V0VmFsdWUAB2hhc05leHQAA2hleAAHaXNFbXB0eQAJaXNF"
    "bmFibGVkAAhpdGVyYXRvcgAGbGVuZ3RoAAttYWluSGFuZGxlcgAEbmFtZQAEbmV4dAAGbm90aWZ5AApub3RpZnlDaGFyAAtu"
    "b3RpZnlQcm9wcwALbm90aWZ5UXVldWUABW9mZmVyABJvbkJhdGNoU2NhblJlc3VsdHMAF29uQ2hhcmFjdGVyaXN0aWNDaGFu"
    "Z2VkABVvbkNoYXJhY3RlcmlzdGljV3JpdGUAF29uQ29ubmVjdGlvblN0YXRlQ2hhbmdlABFvbkRlc2NyaXB0b3JXcml0ZQAM"
    "b25NdHVDaGFuZ2VkAAxvblNjYW5GYWlsZWQADG9uU2NhblJlc3VsdAAUb25TZXJ2aWNlc0Rpc2NvdmVyZWQACHBhcnNlSW50"
    "AARwb2xsAAlwb2xsRXZlbnQAEHBvbGxOb3RpZmljYXRpb24ACHBvbGxTY2FuAAtwb3N0RGVsYXllZAAMcHJlZmVycmVkTXR1"
    "AApwcm9wZXJ0aWVzAAlwdXNoRXZlbnQABnJlYWR5fAALcmVtb3ZlRmlyc3QACnJlcXVlc3RNdHUAA3J1bgALc2NhbiByZXN1"
    "bHQADHNjYW5DYWxsYmFjawAJc2NhblF1ZXVlAAlzY2FuZmFpbHwAB3NjYW5uZXIADHNjaGVkdWxlQ2NjZAAdc2V0Q2hhcmFj"
    "dGVyaXN0aWNOb3RpZmljYXRpb24ACnNldE9wdGlvbnMAC3NldFNjYW5Nb2RlAAhzZXRWYWx1ZQAMc2V0V3JpdGVUeXBlAARz"
    "aXplAAVzcGxpdAAJc3RhcnRTY2FuAAVzdGF0ZQAGc3RhdHVzAAhzdG9wU2NhbgAGdGhpcyQwAAh0b1N0cmluZwAEdHJpbQAF"
    "dW5oZXgAC3ZhbCRjdXJyZW50AAp2YWwkdGFyZ2V0AAV2YWx1ZQAHdmFsdWVPZgABdwAJd3JpdGVDY2NkAAl3cml0ZUNoYXIA"
    "E3dyaXRlQ2hhcmFjdGVyaXN0aWMAD3dyaXRlRGVzY3JpcHRvcgAId3JpdGVIZXgADXdyaXRlSW5GbGlnaHQACndyaXRlUXVl"
    "dWUABndyaXRlfAABfABrfn5EOHsiYmFja2VuZCI6ImRleCIsImNvbXBpbGF0aW9uLW1vZGUiOiJkZWJ1ZyIsImhhcy1jaGVj"
    "a3N1bXMiOmZhbHNlLCJtaW4tYXBpIjoyNywidmVyc2lvbiI6IjMuMC40MS1zYzAzIn0AAh4BggIcBBcCF0QXKBcMAhwBggIa"
    "aQIdAoMBBAjOAR4CHAGCAho2Ah0CgwEEAM4BHgIbAYICGBoCHAGCAhpnAh4BggIcBhcCF0cXPRcLFz0XAwIeAYICHAMXRxc9"
    "FwsCHgGCAhwCF0EXYwAAAgMpgIAEoB4BArgeKwHwHwEBsCABAewgAAIBAQGQIAGQIC6AgASEIS8BpCEAAAEGMICABMAhMQHY"
    "IQEBuCIBAawjAQHYJAEBoCYBAbgmAAEBAQOQIDeAgATkKTgBgCocADYABBoBGgEaARoBGgEaARoBCgEKAQoBCgEKAQoBCgEa"
    "AQoBGgEaAQoBGgEKAQoBGgEKAUoBCgEKARo5iIAEuDkBgYAEkDsBiCCoOwGIIIg5AYggnDIBiCC0MgGIIMwyAYgg3CsBiCDU"
    "NAGIIJQrAYggrCsBiCDEKwGIIOwyAYgghDMBiCCcMwGIIMA7AYggvDMBiCDUMwGIIPA0AYggkDgBiCDYOwGIIKA5AYgg9CsB"
    "iCD8KgGIIPA7AYggiDwBiCDsMwGIIKA8AYggqDgBiCDAOAGIINg4AYgg8DgBCrQqAQq4PAEJ3DwBCYwsAQqAPgEK/D4BCow1"
    "AQqwNgEJhDQBCphAAQmkNwEJyDcBCew3AQrIQAEK5EABCZxBAQm4LgEJvDQBCcBCAQqgMQEKkEMBCcgwBh4kkAEeJPcAHhdJ"
    "AQAAAAs3AAACAAAAGjcAACE3AAACAAAAKzcAADI3AAACAAAAPDcAACE3AAACAAAAQzcAACE3AAABAAAASjcAAAEAAABdNwAA"
    "AQAAAGo3AAAgOQAAAAAAAAEAAAAAAAAAKwAAABg5AAAsOQAAAAAAAAAAAAAAAAAAODkAAAAAAAAAAAAAAAAAAEQ5AAAAAAAA"
    "AAAAAAAAAAAAAAAABAAAAAEAAAAAAAAAEgAAAFg5AAAXAAAAWDkAABoAAABYOQAAHwAAAGA5AABiAAAAUDkAABEAAAAAAAAA"
    "AQAAAAAAAAABAAAADwEAAHAAAAACAAAALwAAAKwEAAADAAAATAAAAGgFAAAEAAAAIAAAAPgIAAAFAAAAkQAAAPgJAAAGAAAA"
    "BQAAAIAOAAABIAAARgAAACAPAAADIAAAKgAAAKkiAAABEAAAIQAAABAlAAACIAAADwEAADImAAAEIAAACgAAAAs3AAAAIAAA"
    "BQAAAHU3AAAFIAAAAQAAAAw5AAADEAAACAAAABg5AAAGIAAABQAAAGg5AAAAEAAAAQAAAOg5AAA="
)


def _bridge_dex_lock(path):
    """Android 14+ 不允许加载“可写” dex：落地后改成只读（失败只记日志）。"""
    try:
        if _sdk_int() >= 34:
            os.chmod(path, 0o444)
    except Exception as error:
        _log("chmod dex", error)
    return path


def _bridge_dex_path():
    """确保 midea_bridge.dex 落地：优先用已存在且 md5 一致的文件，否则从内嵌 base64 写出。"""
    import base64
    import hashlib
    data = base64.b64decode(_BRIDGE_DEX_B64 or "")
    if not data:
        raise RuntimeError("midea_bridge.dex 为空")
    digest = hashlib.md5(data).hexdigest()
    candidates = []
    try:
        import runtime_pip
        base = runtime_pip.FILES_DIR
        candidates.append(os.path.join(base, "midea_bridge.dex"))
        candidates.append(os.path.join(base, "site-packages", "midea_bridge.dex"))
    except Exception:
        pass
    try:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "midea_bridge.dex"))
    except Exception:
        pass
    for path in candidates:
        try:
            if os.path.exists(path) and hashlib.md5(open(path, "rb").read()).hexdigest() == digest:
                return _bridge_dex_lock(path)
        except Exception:
            continue
    for path in candidates:
        try:
            with open(path, "wb") as handle:
                handle.write(data)
            return _bridge_dex_lock(path)
        except Exception:
            continue
    return None


_BRIDGE = {}
_BRIDGE_SIG = {
    "startScan": ("android.content.Context",),
    "connect": ("android.content.Context", "java.lang.String"),
    "writeHex": ("java.lang.String",),
    "setOptions": ("java.lang.String",),
}


def _bridge_loaded():
    """桥是否已经载入：reload 后 Class 句柄在持久模块里，不在本模块字典里。"""
    if _ble is not None and _ble.BRIDGE.get("cls") is not None:
        return True
    return _BRIDGE.get("cls") is not None


def _bridge_class():
    """用 DexClassLoader 载入 Java 桥（Chaquopy 无法继承抽象回调类，只能走 dex）。

    Class 句柄存到 feature_midea_ble.BRIDGE：reload 后新模块能复用同一个 Class，
    旧 GATT 才有句柄可关（否则只能手动关开蓝牙才能恢复连接）。
    """
    if _ble is not None:
        cls = _ble.BRIDGE.get("cls")
    else:
        cls = _BRIDGE.get("cls")
    if cls is not None:
        # reload 后 Class 从句柄持久模块复用，本模块的 _BRIDGE 是新字典：
        # 少了这个开箱键，所有 _bridge 调用都会抛 KeyError('methods')，蓝牙全废。
        _BRIDGE.setdefault("methods", {})
        return cls
    path = _bridge_dex_path()
    if not path:
        raise RuntimeError("缺少 midea_bridge.dex")
    from java import jclass
    from java.lang import Thread
    loader_cls = jclass("dalvik.system.DexClassLoader")
    parent = Thread.currentThread().getContextClassLoader()
    loader = loader_cls(path, os.path.dirname(path), None, parent)
    cls = loader.loadClass("com.qgb.midea.MideaBleBridge")
    if _ble is not None:
        _ble.BRIDGE["cls"] = cls
        _ble.BRIDGE["loader"] = loader
    else:
        _BRIDGE["cls"] = cls
        _BRIDGE["loader"] = loader
    _BRIDGE["methods"] = {}
    return cls


def _bridge(name, *args):
    """调用桥的静态方法（只用到 String/boolean/int/Context 参数）。"""
    cls = _bridge_class()
    methods = _BRIDGE.setdefault("methods", {})
    method = methods.get(name)
    if method is None:
        from java import jclass
        names = _BRIDGE_SIG.get(name) or ()
        if names:
            method = cls.getMethod(name, *[jclass(item) for item in names])
        else:
            method = cls.getMethod(name)
        methods[name] = method
    return method.invoke(None, *args)


class BleLink:
    """扫描 + GATT 连接：Android 回调在 Java 桥里，这里轮询字符串事件。"""

    def __init__(self, context, engine):
        self.context = context
        self.engine = engine
        self.devices = {}
        self.ready = False
        self.scanning = False
        self.closed = False
        self._lock = threading.RLock()
        self._bridge_ok = None
        self._poll_stop = False
        self._poller = None
        self._scan_deadline = 0.0
        self._scan_publish = 0.0

    # ---------------- 权限
    def missing_permissions(self):
        wanted = []
        if _sdk_int() >= 31:
            wanted = ["android.permission.BLUETOOTH_SCAN", "android.permission.BLUETOOTH_CONNECT"]
        else:
            wanted = ["android.permission.ACCESS_FINE_LOCATION"]
        missing = []
        for name in wanted:
            try:
                if int(self.context.checkSelfPermission(name)) != 0:
                    missing.append(name)
            except Exception as error:
                _log("checkSelfPermission", error)
        return missing

    def request_permissions(self):
        missing = self.missing_permissions()
        if not missing:
            return True
        try:
            self.context.requestPermissions(missing, 0x4D42)
        except Exception as error:
            _log("requestPermissions", error)
        return False

    # ---------------- Java 桥
    def _ensure_bridge(self):
        if self._bridge_ok is None:
            try:
                _bridge_class()
                self._bridge_ok = True
            except Exception as error:
                _log("load midea_bridge", error)
                self._bridge_ok = False
                self.engine.set_error("BLE 桥加载失败: %s" % error)
        return bool(self._bridge_ok)

    def _ensure_poller(self):
        """轮询线程放在 feature_midea_ble 里：reload 后不再多开线程，事件只给当前实例。"""
        if _ble is not None:
            _ble.bind(self)
            _ble.ensure_poller()
            return
        if self._poller is not None and self._poller.is_alive():
            return
        self._poll_stop = False
        self._poller = threading.Thread(target=self._poll_loop, daemon=True)
        self._poller.start()

    def _poll_loop(self):
        while not self._poll_stop:
            self.poll_tick()
            time.sleep(0.05)

    def poll_tick(self):
        """搬空扫描/事件/通知队列并推进扫描倒计时（由持久线程每 50ms 调一次）。"""
        try:
            for _ in range(80):
                line = _bridge("pollScan")
                if not line:
                    break
                self._on_scan_line(str(line))
            for _ in range(80):
                line = _bridge("pollEvent")
                if not line:
                    break
                self._on_event_line(str(line))
            for _ in range(80):
                line = _bridge("pollNotification")
                if not line:
                    break
                self.engine.feed(bytes.fromhex(str(line)))
            self._scan_tick()
        except Exception as error:
            _log("ble poll", error)

    # ---------------- 扫描
    def start_scan(self):
        if not self._ensure_bridge():
            return False
        if not self.request_permissions():
            self.engine.set_error("正在申请蓝牙/定位权限，授权后再点扫描")
            return False
        self.stop_scan()
        self.devices.clear()
        self.engine.set_devices(self.device_list())
        self.engine.set_scanning(True)
        try:
            accepted = bool(_bridge("startScan", self.context))
        except Exception as error:
            _log("startScan", error)
            accepted = False
        if not accepted:
            self.engine.set_scanning(False)
            return False
        self.scanning = True
        self.closed = False
        self._scan_deadline = time.time() + _SCAN_SECONDS
        self._scan_publish = 0.0
        self.engine.set_scan_left(_SCAN_SECONDS)
        self.engine.note("开始扫描（%d 秒）" % int(_SCAN_SECONDS))
        self._ensure_poller()
        return True

    def _scan_tick(self):
        """扫描倒计时：每 0.5 秒把剩余秒数推到界面，到点自动停止，避免长扫描被系统降频。"""
        if not self.scanning:
            return
        now = time.time()
        left = self._scan_deadline - now
        if left <= 0:
            self.scanning = False
            self.engine.set_scanning(False)
            self.engine.set_scan_left(0)
            try:
                _bridge("stopScan")
            except Exception as error:
                _log("stopScan", error)
            self.engine.note("扫描结束：发现 %d 台设备" % len(self.devices))
            return
        if now - self._scan_publish >= 0.5:
            self._scan_publish = now
            self.engine.set_scan_left(int(left + 0.999))

    def stop_scan(self):
        self.scanning = False
        self._scan_deadline = 0.0
        self.engine.set_scanning(False)
        self.engine.set_scan_left(0)
        if not _bridge_loaded():
            return
        try:
            _bridge("stopScan")
        except Exception as error:
            _log("stopScan", error)

    def _on_scan_line(self, line):
        try:
            parts = line.split("|")
            if len(parts) < 3:
                return
            address = parts[0]
            rssi = int(parts[1])
            raw_hex = parts[2]
            raw = bytes.fromhex(raw_hex) if raw_hex else b""
            payload = _longest_manufacturer(raw, _MIDEA_COMPANY_ID)
            if not payload or payload[0] != 0x01:
                return
            previous = self.devices.get(address)
            if previous is not None and len(previous["payload"]) >= len(payload):
                return
            self.devices[address] = {
                "address": address,
                "name": "",
                "rssi": rssi,
                "payload": payload,
                "advertisData": _build_advertis_data(payload, address),
            }
            self.engine.set_devices(self.device_list())
            self.engine.offer_auto_connect(address)
        except Exception as error:
            _log("scan parse", error)

    def _on_event_line(self, line):
        kind, _, detail = line.partition("|")
        if kind == "ready":
            self.ready = True
            self.engine.link_ready()
            return
        if kind == "scanfail":
            self.engine.set_error("扫描失败 code=%s" % detail)
            self.stop_scan()
            return
        if kind == "write":
            self.engine.note("写入失败 status=%s" % detail)
            return
        if kind == "down":
            self.ready = False
            self.engine.link_down(detail or "连接已断开")
            return
        if kind == "error":
            self.ready = False
            self.engine.link_down(detail or "蓝牙错误")
            return

    def device_list(self):
        items = sorted(self.devices.values(), key=lambda item: -item["rssi"])
        return [{"address": item["address"], "name": item["name"], "rssi": item["rssi"],
                 "payload_len": len(item["payload"]),
                 "handshakable": item["advertisData"] is not None} for item in items]

    # ---------------- 连接
    def connect(self, address):
        item = self.devices.get(address)
        if item is None:
            self.engine.set_error("设备不在扫描列表里: %s" % address)
            return False
        if item["advertisData"] is None:
            self.engine.set_error("该设备广播数据不完整，无法握手")
            return False
        if not self._ensure_bridge():
            return False
        self.stop_scan()
        try:
            _bridge("close")
        except Exception as error:
            _log("bridge close", error)
        self.closed = False
        self.ready = False
        self.engine.begin_handshake(item)
        self._ensure_poller()
        try:
            accepted = bool(_bridge("connect", self.context, address))
        except Exception as error:
            _log("bridge connect", error)
            accepted = False
        if not accepted:
            self.engine.set_error("连接失败")
            return False
        return True

    def close(self):
        self.ready = False
        self.scanning = False
        self.closed = True
        self._poll_stop = True
        if _ble is not None:
            _ble.unbind(self)
        if not _bridge_loaded():
            return
        try:
            _bridge("stopScan")
        except Exception as error:
            _log("stopScan", error)
        try:
            _bridge("close")
        except Exception as error:
            _log("bridge close", error)

    # ---------------- 写入
    def write(self, data):
        if not self.ready:
            return False
        try:
            return bool(_bridge("writeHex", bytes(data).hex()))
        except Exception as error:
            _log("bridge write", error)
            return False


def _release_stale_link():
    """reload 后清掉上一份模块留下的 GATT/扫描，避免新连接撞 133。

    早期 reload 会丢掉旧 Class 句柄，旧 GATT 一直占着设备，只能手动关开蓝牙
    才能恢复。Class 句柄迁到持久模块后，这里在模块重新导入时先 stopScan+close，
    新连接就能直接成功。失败只记日志，不影响后续流程。
    """
    if not _bridge_loaded():
        return
    try:
        _bridge("stopScan")
    except Exception as error:
        _log("release stale stopScan", error)
    try:
        _bridge("close")
    except Exception as error:
        _log("release stale close", error)


try:
    _release_stale_link()
except Exception as error:
    _log("release stale", error)


def _shutdown_instance():
    """热更新前收尾上一份实例：停引擎线程、断 GATT、清掉 UI 回调。

    早期 reload 只丢模块对象，旧 Engine 线程和 GATT 回调仍在跑：主线程 Handler
    里的旧 Runnable 会在新模块导入后触发 Chaquopy 的 PyProxy 转换异常把主线程
    直接打崩（logcat: NotImplementedError _chaquopyGetDict is abstract），同时
    没人关闭的链路留在设备侧，只能手动关开蓝牙才能恢复。这里把旧实例彻底收尾。
    任何失败只记日志，不影响主流程。
    """
    engine = globals().get("_ENGINE")
    if engine is None:
        return
    try:
        engine.ui = None
    except Exception:
        pass
    try:
        engine.stop()
    except Exception as error:
        _log("shutdown engine", error)
    try:
        link = getattr(engine, "ble", None)
        if link is not None:
            link.close()
    except Exception as error:
        _log("shutdown ble", error)


def _register_shutdown():
    """把本实例的收尾函数存进持久模块，下一次 reload 先收尾旧实例再初始化。"""
    if _ble is None:
        return
    previous = getattr(_ble, "PREV_SHUTDOWN", None)
    if previous is not None:
        try:
            previous()
        except Exception as error:
            _log("shutdown previous", error)
    _ble.PREV_SHUTDOWN = _shutdown_instance


try:
    _register_shutdown()
except Exception as error:
    _log("register shutdown", error)


def _longest_manufacturer(raw, company_id):
    """从原始 AD 数据里取指定厂商的最长负载（与 APK 的解析等价）。"""
    if not raw:
        return None
    longest = None
    position = 0
    size = len(raw)
    while position + 1 < size:
        length = raw[position]
        if length == 0 or position + length >= size:
            break
        if raw[position + 1] == 0xFF and length >= 3 and position + 4 <= size:
            ident = raw[position + 2] | (raw[position + 3] << 8)
            if ident == company_id:
                end = min(position + 1 + length, size)
                payload = raw[position + 4:end]
                if longest is None or len(payload) > len(longest):
                    longest = payload
        position += length + 1
    return longest


def _build_advertis_data(payload, address):
    """0xAC + SN8 + MAC6，MAC 优先取负载尾部，否则用 Android 扫描地址补齐。"""
    if not payload or len(payload) < 9 or payload[0] != 0x01:
        return None
    result = bytearray(15)
    result[0] = 0xAC
    result[1:9] = payload[1:9]
    if len(payload) >= 25:
        for index in range(6):
            result[9 + index] = payload[24 - index]
        return bytes(result)
    mac = _parse_mac(address)
    if mac is None:
        return None
    result[9:15] = mac
    return bytes(result)


def _parse_mac(address):
    parts = str(address or "").split(":")
    if len(parts) != 6 or any(len(item) != 2 for item in parts):
        return None
    try:
        return bytes(int(item, 16) for item in parts)
    except ValueError:
        return None


# ============================================================ 协议引擎（后台线程）

class Engine:
    """持有 BLE 链路与握手状态，串行执行握手/查询/控制。"""

    def __init__(self):
        self.lock = threading.RLock()
        self.queue = queue.Queue()
        self.thread = None
        self.running = False
        self.ble = None
        self.context = None
        self.ui = None

        self.phase = ""
        self.hs = None
        self.advertis_data = None
        self.open_id6 = None
        self.order = 0
        self.ac = ACState()
        self.status = None
        self.op = None
        self.curve = None
        self.error = None
        self.logs = []
        self.devices = []
        self.scanning = False
        self.scan_left = 0
        self._auto_stamp = 0.0
        self._recv = b""
        self._next_send = 0.0
        self._tries = 0
        self._deadline = 0.0
        self._angle_due = 0.0
        self._angle_props = []
        self._state = {
            "connection": "idle",             # idle / connecting / connected
            "address": "",
            "device": "",
            "power": False,
            "mode": "cool",
            "temperature": 26.0,
            "fan": "auto",
            "up_down": False,
            "left_right": False,
            "wind_ud": 0,
            "wind_lr": 0,
            "indoor": None,
            "outdoor": None,
            "error": None,
            "timing": {"kind": "", "minutes": 0},
            "angle_ud": {"up": None, "down": None, "remember": None},
            "angle_lr": {"up": None, "down": None, "remember": None},
            "sleep": 0,
            "turbo": False,
            "eco": False,
            "elec_heat": False,
            "natural_wind": False,
            "power_save": False,
            "against_cool": False,
            "buzzer": True,
            "screen": None,
            "props": {},
        }

    # ---------------- 生命周期
    def start(self):
        with self.lock:
            if self.running:
                return
            self.running = True
        self.thread = threading.Thread(target=self._run, name="midea-engine", daemon=True)
        self.thread.start()

    def stop(self):
        with self.lock:
            self.running = False
        if self.ble is not None:
            try:
                self.ble.stop_scan()
            except Exception as error:
                _log("stop scan", error)
        self.put(("stop", None))

    def attach(self, context, ui_callback):
        self.context = context
        self.ui = ui_callback
        if self.ble is None and context is not None:
            self.ble = BleLink(context, self)

    def put(self, event):
        self.queue.put(event)

    # ---------------- 状态
    def snapshot(self):
        with self.lock:
            data = dict(self._state)
            data["logs"] = list(self.logs[-14:])
            data["scanning"] = self.scanning
            data["scan_left"] = self.scan_left
            data["devices"] = list(self.devices)
            curve = self.curve
            segments = [list(item) for item in (curve.get("segments") or [])] if curve else []
            total_minutes = sum(int(item[1]) for item in segments) if segments else 0
            info = {
                "running": curve is not None,
                "index": 0,
                "count": len(segments),
                "total": total_minutes,
                "segment_seconds": 0,
                "segment_elapsed": 0,
                "segment_remaining": 0,
                "total_elapsed": 0,
                "total_remaining": int(total_minutes * 60),
                "segments": segments,
                "current_temp": None,
                "position_minutes": 0.0,
                "started_at": float(curve.get("started_at") or 0.0) if curve else None,
            }
            if curve:
                pos = self._curve_position(curve, time.time())
                if pos is not None:
                    info["index"] = int(pos["index"]) + 1
                    info["segment_seconds"] = int(pos["segment_seconds"])
                    info["segment_elapsed"] = int(pos["segment_elapsed"])
                    info["segment_remaining"] = int(pos["segment_remaining"])
                    info["total_elapsed"] = int(pos["elapsed"])
                    info["total_remaining"] = int(max(0.0, float(pos["total_seconds"]) - float(pos["elapsed"])))
                    info["current_temp"] = pos["temp"]
                    info["position_minutes"] = float(pos["elapsed"]) / 60.0
                else:
                    info["total_remaining"] = 0
            data["curve"] = info
            return data

    def _publish(self):
        callback = self.ui
        if callback is not None:
            _post(callback)

    def note(self, message):
        with self.lock:
            self.logs.append("%s %s" % (time.strftime("%H:%M:%S"), message))
            if len(self.logs) > 80:
                del self.logs[:40]
        _trace(message)
        self._publish()

    def set_error(self, message):
        with self.lock:
            self._state["error"] = str(message)
        self.note("错误: %s" % message)

    def set_scanning(self, flag):
        with self.lock:
            self.scanning = bool(flag)
        self._publish()

    def set_scan_left(self, seconds):
        """扫描剩余秒数（界面实时倒计时）。"""
        with self.lock:
            self.scan_left = int(seconds or 0)
        self._publish()

    def set_timing(self, kind, minutes):
        """记录本地下发的定时设定（0xC0 状态帧不回传定时字段）。"""
        with self.lock:
            self._state["timing"] = {"kind": str(kind or ""), "minutes": int(minutes or 0)}

    def set_devices(self, devices):
        with self.lock:
            self.devices = list(devices)
        self._publish()

    def offer_auto_connect(self, address):
        """扫描到“已保存的自动连接设备”时立即发起连接，不用手动点连接。"""
        try:
            with self.lock:
                if self._state["connection"] != "idle":
                    return
                if time.time() - self._auto_stamp < 5.0:
                    return
                auto = _load_auto()
                if not auto or str(auto.get("address") or "").upper() != str(address).upper():
                    return
                self._auto_stamp = time.time()
            self.note("扫描到自动连接设备 %s，立即连接" % address)
            self.put(("connect", address))
        except Exception as error:
            _log("offer auto connect", error)

    def begin_handshake(self, item):
        with self.lock:
            self.phase = ""
            self.hs = None
            self.advertis_data = item["advertisData"]
            self.open_id6 = secrets.token_bytes(6)
            self.ac = ACState()
            self.status = None
            self.op = None
            self.curve = None
            self._recv = b""
            self._state.update({"connection": "connecting", "address": item["address"],
                                "device": item.get("name") or item["address"], "error": None,
                                "timing": {"kind": "", "minutes": 0}})
        self.note("开始连接 %s" % item["address"])

    def link_ready(self):
        self.put(("ready", None))

    def link_down(self, reason):
        self.put(("down", reason))

    def feed(self, payload):
        self.put(("bytes", payload))

    # ---------------- 后台循环
    def _run(self):
        while True:
            with self.lock:
                if not self.running:
                    return
            try:
                event = self.queue.get(timeout=0.05)
            except queue.Empty:
                event = None
            try:
                if event is not None:
                    self._handle(event)
                self._tick()
            except BaseException as error:
                _log("engine loop", error)

    def _handle(self, event):
        kind, payload = event
        if kind == "stop":
            if self.ble is not None:
                self.ble.close()
            with self.lock:
                self.phase = ""
                self.curve = None
                self._state["connection"] = "idle"
            return
        if kind == "ready":
            self._start_handshake()
            return
        if kind == "down":
            with self.lock:
                self.phase = ""
                self.op = None
                self.curve = None
                self._state["connection"] = "idle"
            self.note("链路断开: %s" % payload)
            self._publish()
            return
        if kind == "bytes":
            self._recv += payload
            self._split_frames()
            return
        if kind == "connect":
            self.put(("_connect_now", payload))
            return
        if kind == "_connect_now":
            if self.ble is not None:
                self.ble.connect(payload)
            return
        if kind == "disconnect":
            if self.ble is not None:
                self.ble.stop_scan()
                self.ble.close()
            with self.lock:
                self.phase = ""
                self.op = None
                self.curve = None
                self._state["connection"] = "idle"
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("已断开")
            return
        if kind == "op":
            self._start_op(payload)
            return
        if kind == "curve_update":
            self._apply_curve_update(payload)
            return

    def _start_handshake(self):
        with self.lock:
            if self.advertis_data is None:
                return
            try:
                self.hs = Handshake(self.advertis_data, self.open_id6)
            except Exception as error:
                self.set_error("握手初始化失败: %s" % error)
                return
            self.phase = "c1"
            self._tries = 0
            self._next_send = time.monotonic() + 0.3
            self._deadline = time.monotonic() + 30.0
        self.note("开始握手")

    def _split_frames(self):
        frames = []
        with self.lock:
            buf = self._recv
            while True:
                index = -1
                for pos in range(0, max(0, len(buf) - 1)):
                    if buf[pos] == 0xAA and buf[pos + 1] == 0x55:
                        index = pos
                        break
                if index < 0:
                    self._recv = b""
                    break
                if index > 0:
                    buf = buf[index:]
                if len(buf) < 3:
                    self._recv = buf
                    break
                total = 2 + buf[2]
                if len(buf) < total:
                    self._recv = buf
                    break
                frames.append(buf[:total])
                buf = buf[total:]
            if not frames:
                self._recv = buf
        for frame in frames:
            self._on_frame(frame)

    def _on_frame(self, frame):
        with self.lock:
            hs = self.hs
            phase = self.phase
        if hs is None:
            return
        _trace("RX %s" % _hex(frame))
        try:
            info = hs.on_recv(frame)
        except Exception as error:
            _log("frame decode", error)
            return
        kind = info["kind"]
        if kind == "c1":
            if phase != "c1":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                with self.lock:
                    self.phase = "c2"
                    self._tries = 0
                    self._next_send = time.monotonic()
                    self._c2_frame = hs.build_c2()
                self.note("收到 c1，进入 c2")
        elif kind == "c2":
            if phase != "c2":
                return
            peer = info.get("peer_pub64") or b""
            if len(peer) != 64:
                self.note("c2 公钥长度异常: %d" % len(peer))
                return
            try:
                private, public = create_keypair()
                session_key = derive_session_key(private, peer)
            except Exception as error:
                self.set_error("会话密钥派生失败: %s" % error)
                return
            with self.lock:
                hs.peer_pub64 = peer
                hs.my_pri, hs.my_pub64 = private, public
                hs.session_key = session_key
                self.phase = "c3"
                self._tries = 0
                self._next_send = time.monotonic()
                self._c3_frame = hs.build_c3()
            self.note("收到 c2，进入 c3")
        elif kind == "c3":
            if phase != "c3":
                return
            if info["result"] == 1:
                self._enter_biz()
            else:
                self.set_error("c3 result=0（sessionKey/advertisData 校验未过）")
                with self.lock:
                    self.phase = ""
                    self._state["connection"] = "idle"
        elif kind == "biz":
            body = info.get("biz_body") or b""
            angles = {}
            try:
                angles = parse_property_reply(body) or parse_angle_blocks(body)
            except Exception as error:
                _log("parse angle", error)
            props = {}
            try:
                props = parse_property_values(body)
            except Exception as error:
                _log("parse props", error)
            if props:
                self._apply_props(props)
            if angles:
                self._apply_angle(angles)
            status = None
            try:
                status = parse_status_frame(body)
            except Exception as error:
                if not angles and not props:
                    _log("parse status", error)
                    return
            if status is not None:
                self._apply_status(status)
            with self.lock:
                op = self.op
                if op is not None:
                    self.op = None
            if op is not None:
                self.note("操作完成: %s" % op.get("label", ""))
        elif kind == "sec_error":
            self.note("安全层错误帧")

    def _enter_biz(self):
        with self.lock:
            self.phase = "biz"
            self._state["connection"] = "connected"
            self.op = None
        self.note("握手完成，已连接")
        self._publish()
        # 0xC0 固定状态帧不含角度，握手后逐个属性发 0xB1 查询（失败只降级）
        self.queue_angle_query(2.0)
        self._start_op({"kind": "query", "label": "初始查询"})
        self._try_resume_saved_curve()

    def _apply_status(self, status):
        mode_name = status.get("mode_name") or "cool"
        wind_name = status.get("wind_name") or "auto"
        with self.lock:
            self.status = status
            self.ac.run_status = int(status.get("power") or 0)
            self.ac.mode = int(status.get("mode") or MODE_COOL)
            self.ac.temp_set = float(status.get("temp_set") or 26.0)
            if float(status.get("temp_set2") or 0) > 0:
                self.ac.temp_set2 = float(status["temp_set2"])
            self.ac.wind_speed = int(status.get("wind_speed") or WIND_AUTO)
            self.ac.eco_func = int(status.get("eco") or 0)
            self.ac.strong = int(status.get("strong") or 0)
            self.ac.elec_heat = int(status.get("elec_heat") or 0)
            self.ac.cosy_sleep_mode = int(status.get("sleep") or 0) & 3
            self.ac.natural_wind = int(status.get("natural_wind") or 0)
            self.ac.power_save = int(status.get("power_save") or 0)
            self.ac.against_cool = int(status.get("against_cool") or 0)
            self.ac.temp_mode_switch = 0
            self._state.update({
                "power": bool(status.get("power")),
                "mode": mode_name,
                "temperature": float(status.get("temp_set") or 26.0),
                "fan": wind_name,
                "up_down": bool(status.get("swing_ud")),
                "left_right": bool(status.get("swing_lr")),
                "wind_ud": int(status.get("wind_ud") or 0),
                "wind_lr": int(status.get("wind_lr") or 0),
                "indoor": status.get("temp_in"),
                "outdoor": status.get("temp_out"),
                "sleep": int(status.get("sleep") or 0),
                "turbo": bool(status.get("strong")),
                "eco": bool(status.get("eco")),
                "elec_heat": bool(status.get("elec_heat")),
                "natural_wind": bool(status.get("natural_wind")),
                "power_save": bool(status.get("power_save")),
                "against_cool": bool(status.get("against_cool")),
                "screen": int(status.get("screen") or 0),
                "error": None,
            })
        self._publish()

    def _apply_angle(self, angles):
        """记录设备回传的固定风向角度（0x79/0x7A 范围 + 0x09/0x0A 当前角度）。

        每帧只带一个属性，必须合并到已有字典；直接覆盖会让后到的空范围回包
        把先到的当前角度清空。解析失败不影响主流程。
        """
        with self.lock:
            for key in ("ud", "lr"):
                if key in angles:
                    current = dict(self._state.get("angle_" + key) or {})
                    current.update(angles[key])
                    self._state["angle_" + key] = current
        self._publish()

    def _apply_props(self, values):
        """记录 0xB1 回包里的属性值（防直吹 0x42/无风感 0x18/自清洁 0x39 等）。

        键为 "42/00" 这种 id/sub 形式；值为 None 表示机型不支持该属性（长度 0）。
        解析失败不影响主流程。
        """
        with self.lock:
            props = dict(self._state.get("props") or {})
            for (ident, sub), data in (values or {}).items():
                key = "%02X/%02X" % (int(ident) & 0xFF, int(sub) & 0xFF)
                props[key] = None if not data else int(data[0])
            self._state["props"] = props
        self._publish()

    def set_local(self, key, value):
        """本地乐观更新（0xC0 状态帧不一定回报的开关，如蜂鸣）。"""
        with self.lock:
            self._state[key] = value
        self._publish()

    # ---------------- 业务操作
    def request(self, mutate, label, payload_builder=None, **extra):
        spec = {"mutate": mutate, "label": label, "payload_builder": payload_builder}
        spec.update(extra)
        self.put(("op", spec))

    def _start_op(self, spec):
        with self.lock:
            if self.phase != "biz" or self.hs is None:
                self.set_error("尚未连接")
                return
            # 属性帧是 fire-and-forget（不占 op 槽、不重传），不受“上一个操作还在等回包”限制，
            # 否则握手后的初始查询期间点功能会被整条丢掉。
            if self.op is not None and not spec.get("fire_and_forget"):
                self.note("上一个操作还没结束，忽略: %s" % spec.get("label", ""))
                return
            try:
                if spec.get("kind") == "query":
                    payload = build_query_frame(self._next_order(), 0)
                elif spec.get("payload_builder") is not None:
                    # 属性帧（固定风向角度等）：直接构造 0xB0 帧，不经过 0x40 控制帧
                    payload = spec["payload_builder"](self._next_order())
                else:
                    mutate = spec.get("mutate")
                    if mutate is not None:
                        mutate(self.ac)
                    self.ac.order = self._next_order()
                    payload = build_control_frame(self.ac)
                    # 定时字段只随本次控制帧生效一次；之后重启/快捷方式/曲线等控制帧不能
                    # 再带着旧定时，否则每次开机都会把设备端倒计时重新武装成循环关机。
                    clear_timing_fields(self.ac)
            except Exception as error:
                self.set_error("构造帧失败: %s" % error)
                return
            if spec.get("fire_and_forget"):
                # 0xB0 属性帧空调不回包（实测 0x42 写 1/2 生效但无任何通知），占着 op 槽
                # 会让之后 30 秒内的操作全部被“上一个操作还没结束”挡掉：只写一帧，不建 op，
                # 过一秒用 0xB1 查一次该属性刷新回显。
                hs = self.hs
                ble = self.ble
                frame = None
                try:
                    if hs is not None:
                        frame = hs.build_biz(payload)
                except Exception as error:
                    self.set_error("加密失败: %s" % error)
                    return
                if frame is None or ble is None:
                    self.set_error("链路不可用")
                    return
                _trace("TX(ff) %s" % _hex(frame))
                if not ble.write(frame):
                    self.set_error("写入失败（链路断开）")
                    return
                for prop in spec.get("query_props") or ():
                    if prop not in self._angle_props:
                        self._angle_props.append(prop)
                self._angle_due = time.monotonic() + 1.0
                self.note("已下发: %s" % spec.get("label", ""))
                return
            self.op = {"payload": payload, "label": spec.get("label", ""), "tries": 0,
                       "next": time.monotonic(), "deadline": time.monotonic() + 30.0}
        self._send_op()

    def _next_order(self):
        self.order = self.order % 255 + 1
        return self.order

    def queue_angle_query(self, delay=0.0):
        """把角度属性查询排进发送队列：一次带 4 个属性的 0xB1 设备不回包，只能逐个发。"""
        try:
            with self.lock:
                self._angle_props = list(QUERY_PROPS)
                self._angle_due = time.monotonic() + float(delay or 0.0)
        except Exception as error:
            _log("queue angle query", error)

    # ---------------- 温度曲线
    def _clean_curve_segments(self, segments):
        try:
            cleaned = []
            for item in segments or []:
                temp = _normalize_curve_temp(item[0])
                minutes = int(item[1])
                if temp is None or minutes < 1 or minutes > 99:
                    return None
                cleaned.append([temp, minutes])
            return cleaned or None
        except Exception:
            return None

    def _curve_position(self, curve, now):
        """按墙上时钟计算当前位于哪一段及段内进度；已结束返回 None。"""
        try:
            segments = curve.get("segments") or []
            if not segments:
                return None
            started_at = float(curve.get("started_at") or 0.0)
            elapsed = max(0.0, float(now) - started_at)
            total_seconds = float(sum(int(item[1]) for item in segments) * 60)
            if elapsed >= total_seconds:
                return None
            cum = 0.0
            for index, item in enumerate(segments):
                seg_seconds = float(int(item[1]) * 60)
                if elapsed < cum + seg_seconds or index == len(segments) - 1:
                    seg_elapsed = max(0.0, min(seg_seconds, elapsed - cum))
                    return {
                        "elapsed": elapsed,
                        "index": index,
                        "temp": item[0],
                        "minutes": int(item[1]),
                        "segment_start": cum,
                        "segment_seconds": seg_seconds,
                        "segment_elapsed": seg_elapsed,
                        "segment_remaining": max(0.0, seg_seconds - seg_elapsed),
                        "total_seconds": total_seconds,
                    }
                cum += seg_seconds
        except Exception as error:
            _log("curve position", error)
        return None

    def _curve_run_path(self):
        import os
        base = None
        try:
            import runtime_pip
            base = getattr(runtime_pip, "FILES_DIR", None)
        except Exception:
            pass
        if not base:
            try:
                context = self.context
                if context is not None:
                    base = context.getFilesDir().getAbsolutePath()
            except Exception:
                pass
        if not base:
            try:
                base = os.path.dirname(os.path.abspath(__file__))
            except Exception:
                base = "."
        return os.path.join(str(base), "midea_curve_run.json")

    def _save_curve_run(self):
        try:
            import json, os
            path = self._curve_run_path()
            with self.lock:
                curve = self.curve
                if curve is None:
                    payload = {"running": False}
                else:
                    payload = {
                        "running": True,
                        "segments": [list(item) for item in curve.get("segments") or []],
                        "started_at": float(curve.get("started_at") or 0.0),
                        "mode": int(curve.get("mode") or MODE_COOL),
                        "in_fan": bool(curve.get("in_fan")),
                        "index": int(curve.get("index") or 0),
                        "active": int(curve.get("active") or 0),
                        "device": str(self._state.get("address") or ""),
                        "last_sync": time.time(),
                    }
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            os.replace(tmp, path)
            return True
        except Exception as error:
            _log("save curve run", error)
            return False

    def _clear_curve_run(self):
        try:
            import os
            path = self._curve_run_path()
            if os.path.exists(path):
                os.remove(path)
        except Exception as error:
            _log("clear curve run", error)

    def load_curve_run(self):
        try:
            import json, os
            path = self._curve_run_path()
            if not os.path.exists(path):
                return None
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if not isinstance(data, dict) or not data.get("running"):
                return None
            cleaned = self._clean_curve_segments(data.get("segments") or [])
            started_at = float(data.get("started_at") or 0.0)
            if not cleaned or started_at <= 0:
                return None
            mode = int(data.get("mode") or MODE_COOL)
            if mode <= 0:
                mode = MODE_COOL
            return {
                "segments": cleaned,
                "started_at": started_at,
                "mode": mode,
                "in_fan": bool(data.get("in_fan")),
                "device": str(data.get("device") or ""),
            }
        except Exception as error:
            _log("load curve run", error)
            return None

    def save_curve_run(self):
        self._save_curve_run()
        self._sync_curve_task(True)

    def clear_curve_run(self):
        self._clear_curve_run()
        self._sync_curve_task(False)

    def sync_curve_task(self, enabled):
        self._sync_curve_task(enabled)

    def _sync_curve_task(self, enabled):
        """曲线运行时才登记 10 分钟 watchdog 任务，停止后立即移除，不影响主流程。"""
        try:
            import task_manager
            tid = "midea_curve_watchdog"
            existing = task_manager.list_tasks()
            if enabled:
                if tid not in existing:
                    task_manager.add_task(
                        tid,
                        interval=600,
                        code="import midea_ui\nprint(midea_ui.curve_watchdog())",
                        group="midea",
                        timeout=90,
                        retry=1,
                        catchup=True,
                    )
            else:
                if tid in existing:
                    task_manager.remove_task(tid)
        except Exception as error:
            _log("curve task sync", error)

    def start_curve(self, segments):
        """启动多段温度曲线：88=关机，77=纯吹风，16-30=温度；模式全程保持不变。"""
        cleaned = self._clean_curve_segments(segments)
        if not cleaned:
            self.set_error("曲线为空或格式不合法")
            return False
        with self.lock:
            if self.phase != "biz":
                connected = False
                mode = MODE_COOL
            else:
                connected = True
                mode = int(getattr(self.ac, "mode", MODE_COOL) or MODE_COOL)
                if mode <= 0:
                    mode = MODE_COOL
                self.curve = {
                    "segments": cleaned,
                    "started_at": time.time(),
                    "index": 0,
                    "active": 0,
                    "mode": mode,
                    "in_fan": False,
                    "applied_index": -1,
                    "applied_temp": None,
                    "total": sum(int(item[1]) for item in cleaned),
                }
        if not connected:
            self.set_error("尚未连接")
            return False
        self._save_curve_run()
        self._sync_curve_task(True)
        self._sync_curve_timing(sum(int(item[1]) for item in cleaned))
        self.note("曲线开始：共 %d 段，%d 分钟" % (
            len(cleaned), sum(int(item[1]) for item in cleaned)))
        self._publish()
        return True

    def _sync_curve_timing(self, minutes):
        """曲线兼底定时：取消设备端旧定时，再把曲线总长度设成定时关机。

        这样即使手机中途失联，空调也会自己关（不靠 App 活着）。
        """
        try:
            minutes = int(minutes or 0)
            if minutes <= 0:
                return False

            def mutate(ac):
                _apply_timing(ac, "off", min(1440, minutes))

            self.request(mutate, "曲线兼底定时 %d 分钟" % minutes)
            return True
        except Exception as error:
            _log("curve timing", error)
            return False

    def _clear_curve_timing(self):
        """手动停曲线/关机时撤掉兼底定时，避免过一会儿又自动关机。"""
        try:

            def mutate(ac):
                _apply_timing(ac, "clear", 0)

            self.request(mutate, "取消定时")
            return True
        except Exception as error:
            _log("curve timing clear", error)
            return False

    def stop_curve(self, message=None):
        """停止当前温度曲线并清理持久化/watchdog；没有曲线在跑时返回 False。"""
        with self.lock:
            active = self.curve is not None
            self.curve = None
        self._clear_curve_run()
        self._sync_curve_task(False)
        if active:
            self._clear_curve_timing()
            self.note(message or "温度曲线已停止")
            self._publish()
        return active

    def update_curve(self, segments):
        """运行中动态修改曲线；由引擎线程按红点之后的时间重新映射并实时生效。"""
        try:
            self.put(("curve_update", [list(item) for item in segments or []]))
            return True
        except Exception as error:
            _log("update curve queue", error)
            return False

    def _apply_curve_update(self, segments):
        cleaned = self._clean_curve_segments(segments)
        if not cleaned:
            return False
        finish = False
        with self.lock:
            curve = self.curve
            if curve is None or self.phase != "biz":
                return False
            curve["segments"] = cleaned
            curve["total"] = sum(int(item[1]) for item in cleaned)
            pos = self._curve_position(curve, time.time())
            if pos is None:
                self.curve = None
                finish = True
            else:
                if (int(curve.get("applied_index", -1)) != int(pos["index"])
                        or curve.get("applied_temp") != pos["temp"]):
                    curve["applied_index"] = -1
                    curve["applied_temp"] = None
                curve["index"] = int(pos["index"])
                curve["active"] = int(pos["index"]) + 1
        if finish:
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("温度曲线已结束（缩短后越过当前进度）")
            self._publish()
            return True
        self._save_curve_run()
        self._sync_curve_task(True)
        return True

    def resume_curve(self, state):
        """进程重启/断线重连后按持久化状态恢复曲线；已过期则清理。"""
        try:
            if not isinstance(state, dict):
                return False
            cleaned = self._clean_curve_segments(state.get("segments") or [])
            started_at = float(state.get("started_at") or 0.0)
            if not cleaned or started_at <= 0:
                return False
            now = time.time()
            total_seconds = sum(int(item[1]) for item in cleaned) * 60.0
            if now - started_at >= total_seconds:
                self._clear_curve_run()
                self._sync_curve_task(False)
                return False
            mode = int(state.get("mode") or MODE_COOL)
            if mode <= 0:
                mode = MODE_COOL
            with self.lock:
                if self.phase != "biz":
                    return False
                self.curve = {
                    "segments": cleaned,
                    "started_at": started_at,
                    "mode": mode,
                    "in_fan": bool(state.get("in_fan")),
                    "index": 0,
                    "active": 0,
                    "applied_index": -1,
                    "applied_temp": None,
                    "total": sum(int(item[1]) for item in cleaned),
                }
            self._sync_curve_task(True)
            self._save_curve_run()
            self.note("恢复温度曲线：共 %d 段" % len(cleaned))
            self._publish()
            return True
        except Exception as error:
            _log("resume curve", error)
            return False

    def _try_resume_saved_curve(self):
        try:
            with self.lock:
                if self.curve is not None:
                    return False
            state = self.load_curve_run()
            if not state:
                return False
            return self.resume_curve(state)
        except Exception as error:
            _log("try resume curve", error)
            return False

    def _tick_curve(self, now=None):
        if now is None:
            now = time.time()
        finished = False
        need_apply = False
        temp = 0
        minutes = 0
        index = 0
        segments = []
        prev_in_fan = False
        need_power = True
        saved_mode = MODE_COOL
        with self.lock:
            curve = self.curve
            if curve is None:
                return
            if self.phase != "biz" or self.op is not None:
                return
            pos = self._curve_position(curve, now)
            if pos is None:
                self.curve = None
                finished = True
            else:
                segments = [list(item) for item in (curve.get("segments") or [])]
                index = int(pos["index"])
                temp = pos["temp"]
                minutes = int(pos["minutes"])
                need_apply = (int(curve.get("applied_index", -1)) != index
                              or curve.get("applied_temp") != temp)
                curve["index"] = index
                curve["active"] = index + 1
                if need_apply:
                    prev_in_fan = bool(curve.get("in_fan"))
                    saved_mode = int(curve.get("mode") or MODE_COOL)
                    # 只有开头一段和“关机段之后那一段”需要发开机；
                    # 纯温度/吹风的连续曲线中间不再反复发开机
                    prev_temp = segments[index - 1][0] if index > 0 else None
                    need_power = bool(index == 0 or prev_temp == CURVE_OFF)
                    curve["in_fan"] = temp == CURVE_FAN
                    curve["applied_index"] = index
                    curve["applied_temp"] = temp
                    curve["segment_seconds"] = int(pos["segment_seconds"])
                    curve["segment_start"] = now - float(pos["segment_elapsed"])
                    curve["elapsed_base"] = int(pos["segment_start"])
        if finished:
            self._clear_curve_run()
            self._sync_curve_task(False)
            self.note("温度曲线已完成")
            self._publish()
            return
        if not need_apply:
            return

        def mutate(ac):
            if prev_in_fan:
                ac.mode = saved_mode
            if temp == CURVE_FAN:
                if need_power:
                    ac.run_status = 1
                ac.mode = MODE_FAN
            elif temp == CURVE_OFF:
                ac.run_status = 0
            else:
                if need_power:
                    ac.run_status = 1
                ac.temp_set = float(temp)
                ac.temp_set2 = float(temp)

        if temp == CURVE_OFF:
            desc = "关"
        elif temp == CURVE_FAN:
            desc = "风"
        else:
            desc = "%d℃" % temp
        label = "曲线 %d/%d %s %d分" % (index + 1, len(segments), desc, minutes)
        self._start_op({"mutate": mutate, "label": label, "payload_builder": None})
        self._save_curve_run()
        self._sync_curve_task(True)

    def send_raw(self, payload):
        """直接写一帧业务数据：不进 op 队列、不重传，失败只记日志（不污染主流程）。"""
        try:
            with self.lock:
                hs = self.hs
                phase = self.phase
            if hs is None or phase != "biz" or self.ble is None:
                return False
            frame = hs.build_biz(payload)
            _trace("TX(raw) %s" % _hex(frame))
            return bool(self.ble.write(frame))
        except Exception as error:
            _log("send raw", error)
            return False

    def _send_op(self):
        with self.lock:
            op = self.op
            hs = self.hs
        if op is None or hs is None or self.ble is None:
            return
        try:
            frame = hs.build_biz(op["payload"])
        except Exception as error:
            self.set_error("加密失败: %s" % error)
            return
        _trace("TX %s" % _hex(frame))
        if not self.ble.write(frame):
            self.set_error("写入失败（链路断开）")
            return
        with self.lock:
            op["tries"] += 1
            op["next"] = time.monotonic() + 3.0

    # ---------------- 定时重发
    def _tick(self):
        now = time.monotonic()
        with self.lock:
            phase = self.phase
            due = now >= self._next_send
            op = self.op
        if phase == "c1" and due:
            with self.lock:
                if self._tries >= 15:
                    self.set_error("握手超时（c1 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.5
                hs = self.hs
            if hs is not None and self.ble is not None:
                self.ble.write(hs.build_c1())
        elif phase == "c2" and due:
            with self.lock:
                if self._tries >= 8:
                    self.set_error("握手超时（c2 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.2
                frame = getattr(self, "_c2_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        elif phase == "c3" and due:
            with self.lock:
                if self._tries >= 8:
                    self.set_error("握手超时（c3 无响应）")
                    self.phase = ""
                    self._state["connection"] = "idle"
                    return
                self._tries += 1
                self._next_send = now + 1.2
                frame = getattr(self, "_c3_frame", None)
            if frame is not None and self.ble is not None:
                self.ble.write(frame)
        if phase == "biz" and self._angle_props and now >= self._angle_due:
            with self.lock:
                props = self._angle_props.pop(0)
                self._angle_due = now + 0.35
            self.send_raw(build_property_query([props]))
        if op is not None and now >= op["next"]:
            if op["tries"] >= 4 or now >= op["deadline"]:
                with self.lock:
                    self.op = None
                self.set_error("业务无回包: %s" % op.get("label", ""))
            else:
                self._send_op()
        if self.curve is not None:
            self._tick_curve()


# ============================================================ 界面

_PAGE_BG = "#F5F6F8"
_BAR_BG = "#FFFFFF"
_INK = "#1F2937"
_MUTED = "#6B7280"
_ACCENT = "#1A73E8"
_LINE = "#E8EBF0"
_SOFT = "#F1F3F5"
_OK = "#0F9D58"
_WARN = "#D93025"

_ENGINE = Engine()


def _apply_timing(ac, kind, minutes):
    """把“N 分钟后开/关机”写进控制帧状态（timing_type=0 为相对分钟模式）。"""
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    ac.timing_type = 0
    ac.timing_on_switch = 0
    ac.timing_off_switch = 0
    ac.timing_on_minute = 0
    ac.timing_off_minute = 0
    ac.timing_is_valid = 0 if kind == "clear" else 1
    if kind == "off":
        ac.timing_off_switch = 1
        ac.timing_off_minute = minutes
    elif kind == "on":
        ac.timing_on_switch = 1
        ac.timing_on_minute = minutes
    _ENGINE.set_timing("" if kind == "clear" else kind, minutes)


def _proxy_cache():
    """进程级代理类缓存：模块热更新后仍复用同一批 dynamic_proxy 类。

    Chaquopy 的 jclass_cache 对同一组 Java 接口只记住最近创建的 Python 类；
    每次 reload 都重新生成代理类时，旧页面/待执行 Runnable 回传会被错配到
    抽象方法上，抛 NotImplementedError: _chaquopyGetType is abstract。
    """
    try:
        import sys
        import types
        module = sys.modules.get(_PROXY_CACHE_NAME)
        if module is None:
            module = types.ModuleType(_PROXY_CACHE_NAME)
            sys.modules[_PROXY_CACHE_NAME] = module
        return module
    except Exception:
        return None


def _proxy_class(key, factory):
    """按 key 复用代理类；缓存不可用时退回本模块字典（仅降级）。"""
    cache = _proxy_cache()
    if cache is not None:
        cls = getattr(cache, key, None)
        if cls is not None:
            return cls
    cls = _PROXIES.get(key)
    if cls is None:
        cls = factory()
        _PROXIES[key] = cls
    if cache is not None:
        setattr(cache, key, cls)
    return cls


def _runnable_class():
    return _proxy_class("midea.runnable", _make_runnable_class)


def _make_runnable_class():
    from java import dynamic_proxy
    from java.lang import Runnable

    class RunnableProxy(dynamic_proxy(Runnable)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def run(self):
            if self.fn is not None:
                try:
                    self.fn()
                except BaseException as error:
                    _log("runnable", error)

    return RunnableProxy


def _click_class():
    return _proxy_class("midea.click", _make_click_class)


def _touch_class():
    return _proxy_class("midea.touch", _make_touch_class)


def _seek_class():
    # 键名带 v2：代理类会被 _BRIDGE 跨 reload 复用，改了构造签名必须换键才拿得到新类
    return _proxy_class("midea.seek.v2", _make_seek_class)


def _make_seek_class():
    """SeekBar 拖动回调代理：拖动时刷新右侧数字，松手时回调下发。"""
    from android.widget import SeekBar
    from java import dynamic_proxy

    class SeekProxy(dynamic_proxy(SeekBar.OnSeekBarChangeListener)):
        def __init__(self, fn=None, fn_stop=None):
            super().__init__()
            self.fn = fn
            self.fn_stop = fn_stop

        def onProgressChanged(self, _bar, progress, _from_user):
            if self.fn is not None:
                try:
                    self.fn(int(progress))
                except BaseException as error:
                    _log("seek", error)

        def onStartTrackingTouch(self, _bar):
            return None

        def onStopTrackingTouch(self, bar):
            if self.fn_stop is None:
                return None
            try:
                self.fn_stop(int(bar.getProgress()))
            except BaseException as error:
                _log("seek stop", error)
            return None

    return SeekProxy


def _dialog_click_class():
    return _proxy_class("midea.dialogclick.v1", _make_dialog_click_class)


def _make_dialog_click_class():
    from android.content import DialogInterface
    from java import dynamic_proxy

    class DialogClickProxy(dynamic_proxy(DialogInterface.OnClickListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onClick(self, dialog, which):
            if self.fn is not None:
                try:
                    self.fn(dialog, int(which))
                except BaseException as error:
                    _log("dialog click", error)

    return DialogClickProxy


def _text_watch_class():
    return _proxy_class("midea.textwatch.v1", _make_text_watch_class)


def _make_text_watch_class():
    """EditText 文本变化代理：曲线数字框输入时实时同步上方曲线。"""
    from android.text import TextWatcher
    from java import dynamic_proxy

    class TextWatchProxy(dynamic_proxy(TextWatcher)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def afterTextChanged(self, s):
            if self.fn is not None:
                try:
                    text = s.toString() if hasattr(s, "toString") else str(s)
                    self.fn(str(text))
                except BaseException as error:
                    _log("text watch", error)

        def beforeTextChanged(self, s, start, count, after):
            return None

        def onTextChanged(self, s, start, before, count):
            return None

    return TextWatchProxy


def _make_click_class():
    from android.view import View
    from java import dynamic_proxy

    class OnClickProxy(dynamic_proxy(View.OnClickListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onClick(self, _view):
            if self.fn is not None:
                try:
                    self.fn()
                except BaseException as error:
                    _log("click", error)

    return OnClickProxy


def _make_touch_class():
    """触摸回调代理：只用一个 fn(view, event)，长按重复由页面自己用 Handler 驱动。"""
    from android.view import View
    from java import dynamic_proxy

    class OnTouchProxy(dynamic_proxy(View.OnTouchListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onTouch(self, view, event):
            if self.fn is not None:
                try:
                    return bool(self.fn(view, event))
                except BaseException as error:
                    _log("touch", error)
            return False

    return OnTouchProxy


def _key_class():
    return _proxy_class("midea.key", _make_key_class)


def _make_key_class():
    from android.view import View
    from java import dynamic_proxy

    class OnKeyProxy(dynamic_proxy(View.OnKeyListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onKey(self, view, key_code, event):
            if self.fn is not None:
                try:
                    return bool(self.fn(view, key_code, event))
                except BaseException as error:
                    _log("key", error)
            return False

    return OnKeyProxy


def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    return drawable



_TEMP_LONG_PRESS_MS = 500   # 与系统长按阈值接近：短按一步，按住半秒后开始连续变化
_TEMP_REPEAT_MS = 110       # 长按后的初始连发间隔
_TEMP_REPEAT_FAST_MS = 60   # 持续按住后加速
_TEMP_REPEAT_ACCEL_AFTER = 8
_CURVE_LONG_PRESS_MS = 600
_CURVE_MIN_ZOOM = 0.12
_CURVE_MAX_ZOOM = 3.0
_DEFAULT_CURVE = [[28, 10], [27, 10], [26, 30]]


def _fmt_seconds(seconds):
    seconds = max(0, int(seconds or 0))
    minutes, sec = divmod(seconds, 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return "%d时%02d分%02d秒" % (hours, minutes, sec)
    return "%d分%02d秒" % (minutes, sec)


def _fmt_temp_label(temp):
    value = float(temp)
    if abs(value - CURVE_OFF) < 1e-6:
        return "关"
    if abs(value - CURVE_FAN) < 1e-6:
        return "风"
    if abs(value - round(value)) < 1e-6:
        return str(int(round(value)))
    return "%.1f" % value


def _focus_class():
    from android.view import View
    from java import dynamic_proxy

    class FocusProxy(dynamic_proxy(View.OnFocusChangeListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onFocusChange(self, view, has_focus):
            if self.fn is not None:
                try:
                    self.fn(view, bool(has_focus))
                except BaseException as error:
                    _log("focus", error)

    return FocusProxy


class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self._last_back = 0.0
        self._buttons = {}
        self._repeat_states = []
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_drag_offset = (0.0, 0.0)
        self._curve_long_runnable = None
        self._curve_undo = []
        self._curve_tick_proxy = None
        self._curve_scroll_end_proxy = None
        self._curve_down = (0.0, 0.0)
        self._saved_curves = []
        self._curve_current_name = ""
        self._curve_name_is_default = False
        self._curve_autosave_proxy = None
        self._curve_reveal_proxy = None
        self._curve_zoom = 1.0
        self._curve_pinch_active = False
        self._curve_pinch_start_dist = 0.0
        self._curve_pinch_start_zoom = 1.0
        self._curve_zoom_scroll_proxy = None
        self._curve_zoom_target_x = None
        self._curve_ticker_active = False
        self._curve_last_running = False
        self.scroll = None
        self._build()

    # ---------------- 视图
    def _text(self, text, size, color, bold=False):
        from android.widget import TextView
        view = TextView(self.context)
        view.setText(str(text))
        view.setTextSize(float(size))
        view.setTextColor(_color(color))
        if bold:
            try:
                view.setTypeface(None, 1)  # Typeface.BOLD
            except Exception as error:
                _log("typeface", error)
        return view

    def _button(self, text, on_click, fill=_SOFT, fg=_INK, size=14, height=36, radius=10):
        from android.view import Gravity
        from android.widget import LinearLayout
        view = self._text(text, size, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, radius))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, height), 1.0))
        return view

    def _temp_button(self, text, delta):
        """温度加减按钮：短按 ±0.5℃；按住 0.5 秒后连续变化并加速，松手只下发最终值。"""
        from android.view import Gravity
        from android.widget import LinearLayout

        context = self.context
        view = self._text(text, 18, _INK, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(context, _SOFT, 10))
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(context, 40), 1.0))
        view.setClickable(True)

        state = {
            "pressed": False,
            "holding": False,
            "active": False,
            "start": 0.0,
            "target": 0.0,
            "ticks": 0,
            "long_runnable": None,
            "tick_runnable": None,
        }
        handler = _handler()

        def remove_callbacks():
            for key in ("long_runnable", "tick_runnable"):
                runnable = state.get(key)
                if runnable is not None:
                    try:
                        handler.removeCallbacks(runnable)
                    except Exception as error:
                        _log("temp remove callback", error)
                state[key] = None

        def set_pressed(down):
            try:
                view.setAlpha(0.55 if down else 1.0)
            except Exception as error:
                _log("temp pressed", error)

        def preview(value):
            try:
                label = "%.1f ℃" % float(value)
                self.temp_set_view.setText(label)
                self.temp_view.setText(label)
            except Exception as error:
                _log("temp preview", error)

        def apply_step():
            current = float(state["target"])
            nxt = max(16.0, min(30.0, current + float(delta)))
            if abs(nxt - current) < 1e-6:
                state["active"] = False
                return False
            state["target"] = nxt
            preview(nxt)
            return True

        def schedule_tick(delay):
            runnable = state.get("tick_proxy")
            if runnable is None:
                runnable = _runnable_class()(tick)
                state["tick_proxy"] = runnable
            state["tick_runnable"] = runnable
            handler.postDelayed(runnable, int(delay))

        def tick():
            state["tick_runnable"] = None
            if self._closed or not state["active"] or not state["holding"]:
                return
            if not apply_step():
                return
            state["ticks"] += 1
            delay = (_TEMP_REPEAT_FAST_MS
                     if state["ticks"] >= _TEMP_REPEAT_ACCEL_AFTER
                     else _TEMP_REPEAT_MS)
            try:
                schedule_tick(delay)
            except Exception as error:
                _log("temp repeat", error)
                state["active"] = False

        def start_hold():
            state["long_runnable"] = None
            if self._closed or not state["pressed"]:
                return
            state["holding"] = True
            state["active"] = True
            state["ticks"] = 0
            if not apply_step():
                return
            try:
                schedule_tick(_TEMP_REPEAT_MS)
            except Exception as error:
                _log("temp hold start", error)
                state["active"] = False

        def on_down():
            remove_callbacks()
            state["pressed"] = True
            state["holding"] = False
            state["active"] = False
            state["ticks"] = 0
            state["start"] = float(_ENGINE.snapshot().get("temperature") or 26.0)
            state["target"] = state["start"]
            set_pressed(True)
            proxy = state.get("long_proxy")
            if proxy is None:
                proxy = _runnable_class()(start_hold)
                state["long_proxy"] = proxy
            state["long_runnable"] = proxy
            try:
                handler.postDelayed(proxy, _TEMP_LONG_PRESS_MS)
            except Exception as error:
                _log("temp long press", error)

        def on_up():
            was_holding = state["holding"]
            start = float(state["start"])
            final = float(state["target"])
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            set_pressed(False)
            if was_holding:
                if abs(final - start) > 1e-6:
                    self._send_temp(final)
                else:
                    preview(start)
                return
            target = max(16.0, min(30.0, start + float(delta)))
            if abs(target - start) > 1e-6:
                self._send_temp(target)

        def cancel_hold():
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            set_pressed(False)
            preview(state["start"])

        def cleanup():
            state["pressed"] = False
            state["holding"] = False
            state["active"] = False
            remove_callbacks()
            try:
                view.setAlpha(1.0)
            except Exception:
                pass

        def inside(event):
            try:
                x = float(event.getX())
                y = float(event.getY())
                width = max(1, int(view.getWidth()))
                height = max(1, int(view.getHeight()))
                return 0 <= x < width and 0 <= y < height
            except Exception:
                return True

        def on_touch(_view, event):
            try:
                from android.view import MotionEvent
                action = int(event.getActionMasked())
                if action == int(MotionEvent.ACTION_DOWN):
                    on_down()
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    if state["pressed"] and not inside(event):
                        cancel_hold()
                    return True
                if action == int(MotionEvent.ACTION_UP):
                    if state["pressed"]:
                        if inside(event):
                            on_up()
                        else:
                            cancel_hold()
                    return True
                if action == int(MotionEvent.ACTION_CANCEL):
                    if state["pressed"]:
                        cancel_hold()
                    return True
            except Exception as error:
                _log("temp touch", error)
                if state["pressed"]:
                    cancel_hold()
            return True

        state["cleanup"] = cleanup
        self._repeat_states.append(state)
        view.setOnTouchListener(_touch_class()(on_touch))
        return view

    def _card(self):
        from android.widget import LinearLayout
        card = LinearLayout(self.context)
        card.setOrientation(LinearLayout.VERTICAL)
        card.setBackground(_rounded(self.context, _BAR_BG, 14))
        card.setPadding(_dp(self.context, 12), _dp(self.context, 9),
                        _dp(self.context, 12), _dp(self.context, 9))
        params = LinearLayout.LayoutParams(-1, -2)
        params.setMargins(0, _dp(self.context, 8), 0, 0)
        card.setLayoutParams(params)
        return card

    def _row(self, top=4):
        from android.view import Gravity
        from android.widget import LinearLayout
        row = LinearLayout(self.context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        row.setGravity(Gravity.CENTER_VERTICAL)
        params = LinearLayout.LayoutParams(-1, -2)
        params.setMargins(0, _dp(self.context, top), 0, 0)
        row.setLayoutParams(params)
        return row

    def _spacer(self, view):
        from android.widget import LinearLayout
        view.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.0))
        return view

    def _input(self, hint, size=15, weight=1.4):
        """数字输入框（Chaquopy 里直接 new EditText）。"""
        from android.text import InputType
        from android.view import Gravity
        from android.widget import EditText
        from android.widget import LinearLayout
        view = EditText(self.context)
        view.setHint(str(hint))
        view.setTextSize(float(size))
        view.setTextColor(_color(_INK))
        view.setHintTextColor(_color(_MUTED))
        view.setGravity(Gravity.CENTER_VERTICAL)
        view.setSingleLine(True)
        view.setInputType(InputType.TYPE_CLASS_NUMBER)
        view.setBackground(_rounded(self.context, _SOFT, 10))
        view.setPadding(_dp(self.context, 10), _dp(self.context, 4),
                        _dp(self.context, 10), _dp(self.context, 4))
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, 40), weight))
        return view

    def _slider_row(self, text, value, maximum=100, on_commit=None, steps=None):
        """一行滑动条：左侧标签，中间 SeekBar，右侧实时数值。

        传 steps（如固定风向的 5 档）时 SeekBar 的 max 取档位下标，滑到哪就只有
        哪几档、不能无极滑动，右侧显示与回调都用档位实际下发值。
        on_commit 不为空时，松手（onStopTrackingTouch）就带着当前档位回调，用来
        “滑动直接生效”；拖动过程中的 onProgressChanged 只刷新数字，避免拖一次发一串帧。
        返回 (row, seek, value_view)。
        """
        from android.view import Gravity
        from android.widget import LinearLayout, SeekBar
        row = self._row(4)
        label = self._text(text, 12, _MUTED)
        label.setLayoutParams(LinearLayout.LayoutParams(_dp(self.context, 32), -2))
        row.addView(label)
        seek = SeekBar(self.context)
        if steps:
            steps = tuple(int(item) for item in steps)
            seek.setMax(len(steps) - 1)
            index = min(range(len(steps)), key=lambda item: abs(steps[item] - int(value)))
            seek.setProgress(index)
            shown = steps[index]
        else:
            seek.setMax(int(maximum))
            seek.setProgress(int(value))
            shown = int(value)
        seek.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, 34), 1.0))
        row.addView(seek)
        value_view = self._text(str(shown), 14, _INK, True)
        value_view.setGravity(Gravity.CENTER)
        value_view.setMinWidth(_dp(self.context, 40))
        row.addView(value_view)

        def _step_value(progress):
            """SeekBar 进度换成下发值：有档位时取档位值，否则就是进度本身。"""
            if not steps:
                return int(progress)
            return steps[min(max(int(progress), 0), len(steps) - 1)]

        try:
            seek.setOnSeekBarChangeListener(
                _seek_class()(lambda progress: value_view.setText(str(_step_value(progress))),
                              (lambda progress: on_commit(_step_value(progress)))
                              if on_commit is not None else None))
        except Exception as error:
            _log("seek listener", error)
        return row, seek, value_view

    def _sync_angle_bar(self, key, angle, force=False):
        """把设备回报的当前角度写回滑动条位置与右侧数值。

        设备角度变了、或刚点过查询（force）时才写，避免后台状态刷新把用户
        正在拖动的位置拽回去。

        回读值不在 5 档里（最常见是 0：摆风中或从未设过固定角度）时，右侧照实
        显示原值、滑动条位置保持不动。以前用 snap_angle 把 0 吸附成 1 档，看上去
        像“摆风开着 / 停摆之后变成 1 档”，属于错误显示。
        """
        cur = angle.get("cur")
        if cur is None:
            return
        cur = int(cur)
        seen = getattr(self, "_angle_seen", None)
        if seen is None:
            seen = self._angle_seen = {}
        changed = seen.get(key) != cur
        seen[key] = cur
        if not force and not changed:
            return
        bar = self.angle_ud_bar if key == "ud" else self.angle_lr_bar
        view = self.angle_ud_value if key == "ud" else self.angle_lr_value
        try:
            view.setText(str(cur))
            if cur in ANGLE_STEPS:
                bar.setProgress(ANGLE_STEPS.index(cur))
            elif cur <= 0:
                # 设备把固定角度归零（未设置）时把旋钮放回最左，避免数字 0 而旋钮停在旧档位
                bar.setProgress(0)
        except Exception as error:
            _log("angle sync", error)

    def _angle_value_view(self, key):
        return self.angle_ud_value if key == "ud" else self.angle_lr_value

    def _angle_value_text(self, key):
        try:
            return str(self._angle_value_view(key).getText())
        except Exception:
            return ""

    def _set_angle_value(self, key, text):
        """写滑动条右侧数字（摆风时写“摆风”，不再把旧档位当成当前值）。"""
        view = self._angle_value_view(key)
        try:
            if str(view.getText()) != text:
                view.setText(text)
        except Exception as error:
            _log("angle value", error)

    # ---------------- 温度曲线
    def _curve_text(self):
        try:
            editable = self.curve_input.getText()
            return editable.toString() if hasattr(editable, "toString") else str(editable)
        except Exception:
            return ""

    def _curve_set_text(self, text):
        self._curve_syncing = True
        try:
            if self._curve_text() != str(text):
                self.curve_input.setText(str(text))
        except Exception as error:
            _log("curve set text", error)
        finally:
            self._curve_syncing = False

    def _curve_content_width(self):
        count = max(1, len(self.curve_segments))
        zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, float(getattr(self, "_curve_zoom", 1.0))))
        need = _dp(self.context, 42) + count * _dp(self.context, 64) * zoom
        return max(int(self.curve_viewport_w), int(need))

    def _curve_rebuild_canvas(self):
        from android.graphics import Bitmap, Canvas
        from android.widget import FrameLayout as _Frame
        width = self._curve_content_width()
        if getattr(self, "curve_bitmap", None) is None or getattr(self, "curve_w", 0) != width:
            self.curve_w = width
            self.curve_bitmap = Bitmap.createBitmap(self.curve_w, self.curve_h, Bitmap.Config.ARGB_8888)
            self.curve_canvas = Canvas(self.curve_bitmap)
            if getattr(self, "curve_view", None) is not None:
                self.curve_view.setLayoutParams(_Frame.LayoutParams(self.curve_w, self.curve_h))
                self.curve_view.setImageBitmap(self.curve_bitmap)

    def _curve_disallow(self, flag):
        try:
            parent = getattr(self, "curve_scroll", None)
            if parent is not None:
                parent.requestDisallowInterceptTouchEvent(bool(flag))
        except Exception as error:
            _log("curve disallow", error)

    def _curve_pinch_distance(self, event):
        try:
            dx = float(event.getX(0)) - float(event.getX(1))
            dy = float(event.getY(0)) - float(event.getY(1))
            return max(1.0, (dx * dx + dy * dy) ** 0.5)
        except Exception:
            return 1.0

    def _curve_begin_pinch(self, event):
        self._curve_cancel_long()
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._sync_curve_text_from_segments()
        self._curve_pinch_active = True
        self._curve_pinch_start_dist = self._curve_pinch_distance(event)
        self._curve_pinch_start_zoom = float(self._curve_zoom)
        self._curve_disallow(True)
        self._draw_curve()

    def _curve_end_pinch(self):
        if not self._curve_pinch_active:
            return
        self._curve_pinch_active = False
        self._curve_disallow(False)

    def _curve_update_pinch(self, event):
        try:
            distance = self._curve_pinch_distance(event)
            ratio = distance / max(1.0, float(self._curve_pinch_start_dist))
            new_zoom = self._curve_pinch_start_zoom * ratio
            new_zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, new_zoom))
            if abs(new_zoom - float(self._curve_zoom)) < 0.002:
                return
            old_width = max(1, int(getattr(self, "curve_w", 0) or self._curve_content_width()))
            scroll = self.curve_scroll
            viewport = max(1, int(scroll.getWidth()))
            scroll_x = int(scroll.getScrollX())
            center_frac = (scroll_x + viewport * 0.5) / float(old_width)
            self._curve_zoom = new_zoom
            self._curve_rebuild_canvas()
            self._draw_curve()
            new_width = max(1, int(self.curve_w))
            target = int(center_frac * new_width - viewport * 0.5)
            limit = max(0, new_width - viewport)
            self._curve_zoom_target_x = max(0, min(limit, target))
            self._post_curve_zoom_scroll()
        except Exception as error:
            _log("curve pinch", error)

    def _post_curve_zoom_scroll(self):
        try:
            proxy = getattr(self, "_curve_zoom_scroll_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._apply_curve_zoom_scroll)
                self._curve_zoom_scroll_proxy = proxy
            handler = _handler()
            try:
                handler.removeCallbacks(proxy)
            except Exception:
                pass
            handler.postDelayed(proxy, 16)
        except Exception as error:
            _log("curve zoom scroll schedule", error)

    def _apply_curve_zoom_scroll(self):
        try:
            if self._closed:
                return
            target = getattr(self, "_curve_zoom_target_x", None)
            if target is None:
                return
            scroll = self.curve_scroll
            viewport = int(scroll.getWidth())
            width = int(getattr(self, "curve_w", 0))
            limit = max(0, width - viewport)
            scroll.scrollTo(max(0, min(limit, int(target))), 0)
        except Exception as error:
            _log("curve zoom scroll", error)

    def _curve_is_running(self):
        try:
            return bool((_ENGINE.snapshot().get("curve") or {}).get("running"))
        except Exception:
            return False

    def _ensure_curve_tick(self):
        if self._closed or self._curve_tick_proxy is None:
            return
        if not self._curve_is_running():
            self._curve_ticker_active = False
            return
        if self._curve_ticker_active:
            return
        self._curve_ticker_active = True
        self._schedule_curve_tick()

    def _schedule_curve_tick(self):
        if self._closed or self._curve_tick_proxy is None or not self._curve_ticker_active:
            return
        try:
            _handler().postDelayed(self._curve_tick_proxy, 1000)
        except Exception as error:
            _log("curve tick", error)

    def _curve_tick(self):
        if self._closed:
            self._curve_ticker_active = False
            return
        running = self._curve_is_running()
        try:
            self._update_curve_status()
            if running:
                self._draw_curve()
        except Exception as error:
            _log("curve tick update", error)
        if running:
            self._curve_ticker_active = True
            self._schedule_curve_tick()
        else:
            self._curve_ticker_active = False

    def _scroll_curve_end(self):
        if self._closed:
            return
        try:
            from android.view import View
            self.curve_scroll.fullScroll(View.FOCUS_RIGHT)
        except Exception as error:
            _log("curve scroll end run", error)

    def _curve_axis_max(self, total=None):
        if total is None:
            total = sum(float(item[1]) for item in self.curve_segments)
        need = max(10, int(float(total) * 1.25 + 0.999))
        return ((need + 9) // 10) * 10

    def _curve_effective_segments(self):
        result = []
        preview = self._curve_drag_preview
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            result.append((temp, minutes))
        return result

    def _curve_build_xmap(self, layout):
        """按时间比例分配横向宽度，但每段至少保留最小可见宽度，避免短段被圆点完全盖住。"""
        segments = self._curve_effective_segments()
        layout["seg_minutes"] = []
        layout["seg_starts"] = []
        layout["seg_bounds"] = [layout["left"]]
        if not segments:
            return
        span = max(1.0, layout["right"] - layout["left"])
        total = sum(float(m) for _, m in segments)
        used = span * min(0.98, max(0.05, float(total) / max(1.0, layout["max_x"])))
        zoom = max(_CURVE_MIN_ZOOM, min(_CURVE_MAX_ZOOM, float(getattr(self, "_curve_zoom", 1.0))))
        min_w = float(_dp(self.context, 32)) * max(0.5, min(1.0, zoom))
        count = len(segments)
        if min_w * count > used:
            min_w = used / float(count)
        widths = [0.0] * count
        fixed = [False] * count
        remaining = used
        while True:
            free = [i for i in range(count) if not fixed[i]]
            if not free:
                break
            free_minutes = sum(float(segments[i][1]) for i in free)
            if free_minutes <= 0:
                for i in free:
                    widths[i] = min_w
                    fixed[i] = True
                remaining = max(0.0, remaining - min_w * len(free))
                continue
            changed = False
            for i in free:
                raw = remaining * float(segments[i][1]) / free_minutes
                if raw < min_w:
                    widths[i] = min_w
                    fixed[i] = True
                    remaining = max(0.0, remaining - min_w)
                    changed = True
            if not changed:
                for i in free:
                    widths[i] = remaining * float(segments[i][1]) / free_minutes
                    fixed[i] = True
                remaining = 0.0
                break
        bounds = [layout["left"]]
        starts = []
        cum = 0.0
        for index in range(count):
            starts.append(cum)
            cum += float(segments[index][1])
            bounds.append(bounds[-1] + widths[index])
        layout["seg_minutes"] = [float(m) for _, m in segments]
        layout["seg_starts"] = starts
        layout["seg_bounds"] = bounds

    def _curve_layout(self, axis_max=None):
        d = lambda value: _dp(self.context, value)
        left = float(d(34))
        right = float(self.curve_w - d(8))
        layout = {
            "left": left,
            "right": right,
            "y_off": float(d(14)),
            "y_30": float(d(32)),
            "y_16": float(self.curve_h - d(76)),
            "y_fan": float(self.curve_h - d(48)),
            "max_x": float(axis_max if axis_max else self._curve_axis_max()),
        }
        self._curve_build_xmap(layout)
        return layout

    def _curve_x(self, cum, layout):
        bounds = layout.get("seg_bounds") or []
        minutes = layout.get("seg_minutes") or []
        starts = layout.get("seg_starts") or []
        if bounds and minutes and starts and len(bounds) == len(minutes) + 1:
            value = float(cum)
            if value <= 0.0:
                return bounds[0]
            for index, seg_minutes in enumerate(minutes):
                end = starts[index] + seg_minutes
                if value <= end + 1e-9:
                    if seg_minutes <= 0:
                        return bounds[index + 1]
                    frac = max(0.0, min(1.0, (value - starts[index]) / seg_minutes))
                    return bounds[index] + (bounds[index + 1] - bounds[index]) * frac
            return bounds[-1]
        span = max(1.0, layout["right"] - layout["left"])
        return layout["left"] + span * float(cum) / max(1.0, layout["max_x"])

    def _curve_cum_from_x(self, x, layout):
        bounds = layout.get("seg_bounds") or []
        minutes = layout.get("seg_minutes") or []
        starts = layout.get("seg_starts") or []
        if bounds and minutes and starts and len(bounds) == len(minutes) + 1:
            value = max(bounds[0], min(bounds[-1], float(x)))
            for index, seg_minutes in enumerate(minutes):
                if value <= bounds[index + 1] + 1e-9:
                    width = bounds[index + 1] - bounds[index]
                    frac = 0.0 if width <= 0 else max(0.0, min(1.0, (value - bounds[index]) / width))
                    return starts[index] + frac * seg_minutes
            return starts[-1] + minutes[-1]
        span = max(1.0, layout["right"] - layout["left"])
        return (float(x) - layout["left"]) / span * layout["max_x"]

    def _curve_y(self, temp, layout):
        value = float(temp)
        if abs(value - CURVE_OFF) < 1e-6:
            return layout["y_off"]
        if abs(value - CURVE_FAN) < 1e-6:
            return layout["y_fan"]
        value = max(16.0, min(30.0, value))
        ratio = (30.0 - value) / 14.0
        return layout["y_30"] + ratio * (layout["y_16"] - layout["y_30"])

    def _curve_point_xy(self, index, layout):
        cum = 0.0
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            preview = self._curve_drag_preview
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            cum += minutes
            if pos == index:
                return self._curve_x(cum, layout), self._curve_y(temp, layout)
        return layout["left"], layout["y_16"]

    def _curve_temp_from_y(self, y, layout):
        """连续映射 y -> 温度（拖动中不吸附，松手才吸附）。"""
        if y <= (layout["y_off"] + layout["y_30"]) / 2.0:
            return float(CURVE_OFF)
        if y >= (layout["y_16"] + layout["y_fan"]) / 2.0:
            return float(CURVE_FAN)
        value = 30.0 - (y - layout["y_30"]) / max(1.0, layout["y_16"] - layout["y_30"]) * 14.0
        return max(16.0, min(30.0, value))

    def _curve_snap_temp(self, temp):
        value = float(temp)
        if abs(value - CURVE_OFF) < 1e-6:
            return CURVE_OFF
        if abs(value - CURVE_FAN) < 1e-6:
            return CURVE_FAN
        value = max(16.0, min(30.0, value))
        snapped = int(value * 2.0 + 0.5) / 2.0
        if abs(snapped - round(snapped)) < 1e-6:
            return int(round(snapped))
        return snapped

    def _curve_effective_items(self, layout):
        items = []
        cum = 0.0
        preview = self._curve_drag_preview
        for pos, item in enumerate(self.curve_segments):
            temp = item[0]
            minutes = float(item[1])
            if preview is not None and pos == self._curve_drag_index:
                temp, minutes = preview[0], float(preview[1])
            cum += minutes
            items.append((temp, cum))
        return items

    def _curve_paint(self):
        if getattr(self, "_curve_paints", None) is None:
            from android.graphics import Paint, Typeface
            align_center = Paint.Align.CENTER
            align_right = Paint.Align.RIGHT
            align_left = Paint.Align.LEFT

            def make(color, stroke=0.0, text_size=0.0, align=None):
                paint = Paint()
                paint.setAntiAlias(True)
                value = int(_color(color))
                # 不能直接 setColor(int)：Python int 会被 Chaquopy 选成 setColor(long) 重载，
                # 把普通 ARGB 当成 ColorLong 解析而抛 Invalid ID。setARGB 没有重载歧义。
                paint.setARGB((value >> 24) & 0xFF, (value >> 16) & 0xFF,
                              (value >> 8) & 0xFF, value & 0xFF)
                if stroke > 0:
                    paint.setStyle(Paint.Style.STROKE)
                    paint.setStrokeWidth(float(_dp(self.context, stroke)))
                    paint.setStrokeCap(Paint.Cap.ROUND)
                if text_size > 0:
                    paint.setTextSize(float(_dp(self.context, text_size)))
                    try:
                        paint.setTypeface(Typeface.DEFAULT_BOLD)
                    except Exception:
                        pass
                if align is not None:
                    paint.setTextAlign(align)
                return paint

            self._curve_paints = {
                "bg": make(_SOFT),
                "grid": make("#E5E7EB", 1.0),
                "axis_text": make(_MUTED, 0.0, 9.0, align_right),
                "x_text": make(_MUTED, 0.0, 9.0, align_center),
                "label": make(_INK, 0.0, 10.0, align_center),
                "label_left": make(_INK, 0.0, 10.0, align_left),
                "off": make("#6B7280", 2.5),
                "fan": make(_OK, 2.5),
                "line": make(_ACCENT, 2.5),
                "off_fill": make("#6B7280"),
                "fan_fill": make(_OK),
                "fill": make(_ACCENT),
                "ring": make("#FFFFFF"),
                "ring_stroke": make(_ACCENT, 2.0),
                "sel": make(_ACCENT, 1.5),
                "run": make("#D93025"),
                "run_ring": make("#FFFFFF"),
                "run_label": make("#D93025", 0.0, 9.0, align_center),
            }
        return self._curve_paints

    def _draw_curve(self):
        try:
            canvas = self.curve_canvas
            paints = self._curve_paint()
            canvas.drawRect(0.0, 0.0, float(self.curve_w), float(self.curve_h), paints["bg"])
            layout = self._curve_layout(self._curve_drag_axis)
            left, right = layout["left"], layout["right"]
            pad = _dp(self.context, 6)
            for temp in range(30, 15, -1):
                y = self._curve_y(temp, layout)
                if temp % 2 == 0:
                    canvas.drawLine(left, y, right, y, paints["grid"])
                canvas.drawText(str(temp), left - pad, y + _dp(self.context, 3), paints["axis_text"])
            canvas.drawText("关", left - pad, layout["y_off"] + _dp(self.context, 3), paints["axis_text"])
            canvas.drawText("风", left - pad, layout["y_fan"] + _dp(self.context, 3), paints["axis_text"])
            items = self._curve_effective_items(layout)
            if not items:
                self.curve_view.invalidate()
                return
            prev_x = left
            prev_y = None
            coords = []
            for item in items:
                temp = float(item[0])
                cum = float(item[1])
                x = self._curve_x(cum, layout)
                y = self._curve_y(temp, layout)
                is_off = abs(temp - CURVE_OFF) < 1e-6
                is_fan = abs(temp - CURVE_FAN) < 1e-6
                key = "off" if is_off else ("fan" if is_fan else "line")
                paint = paints[key]
                if prev_y is not None:
                    canvas.drawLine(prev_x, prev_y, prev_x, y, paint)
                canvas.drawLine(prev_x, y, x, y, paint)
                coords.append((x, y, temp, cum))
                prev_x = x
                prev_y = y
            last_label_x = None
            for index, (x, y, temp, cum) in enumerate(coords):
                is_off = abs(temp - CURVE_OFF) < 1e-6
                is_fan = abs(temp - CURVE_FAN) < 1e-6
                fill_key = "off_fill" if is_off else ("fan_fill" if is_fan else "fill")
                radius = _dp(self.context, 8 if index == self._curve_drag_index else 6)
                canvas.drawCircle(x, y, float(radius + _dp(self.context, 2)), paints["ring"])
                canvas.drawCircle(x, y, float(radius), paints[fill_key])
                if index == self._curve_drag_index:
                    canvas.drawCircle(x, y, float(radius + _dp(self.context, 4)), paints["sel"])
                label_x = max(left + _dp(self.context, 16), min(right - _dp(self.context, 14), x))
                if is_off:
                    canvas.drawText("关机", min(right - _dp(self.context, 24), x + _dp(self.context, 10)),
                                    y + _dp(self.context, 3), paints["label_left"])
                elif is_fan:
                    canvas.drawText("吹风", min(right - _dp(self.context, 24), x + _dp(self.context, 10)),
                                    y + _dp(self.context, 3), paints["label_left"])
                else:
                    show_temp = self._curve_snap_temp(temp) if index == self._curve_drag_index else temp
                    canvas.drawText("%s°" % _fmt_temp_label(show_temp), label_x,
                                    y - _dp(self.context, 10), paints["label"])
                if last_label_x is None or label_x - last_label_x >= _dp(self.context, 30):
                    canvas.drawText("%d分" % int(round(cum)), label_x, self.curve_h - _dp(self.context, 8), paints["x_text"])
                    last_label_x = label_x
            try:
                curve = _ENGINE.snapshot().get("curve") or {}
                if curve.get("running") and curve.get("current_temp") is not None:
                    position_minutes = float(curve.get("position_minutes") or 0.0)
                    run_x = self._curve_x(position_minutes, layout)
                    run_x = max(left, min(right, run_x))
                    run_y = self._curve_y(curve.get("current_temp"), layout)
                    radius = _dp(self.context, 7)
                    canvas.drawCircle(run_x, run_y, float(radius + _dp(self.context, 3)), paints["run_ring"])
                    canvas.drawCircle(run_x, run_y, float(radius), paints["run"])
            except Exception as error:
                _log("draw curve run", error)
            self.curve_view.invalidate()
        except Exception as error:
            _log("draw curve", error)

    def _curve_hit(self, x, y):
        layout = self._curve_layout()
        limit = _dp(self.context, 26) ** 2
        for index in range(len(self.curve_segments) - 1, -1, -1):
            px, py = self._curve_point_xy(index, layout)
            dx = x - px
            dy = y - py
            if dx * dx + dy * dy <= limit:
                return index
        return None

    def _curve_cancel_long(self):
        runnable = self._curve_long_runnable
        self._curve_long_runnable = None
        if runnable is not None:
            try:
                _handler().removeCallbacks(runnable)
            except Exception as error:
                _log("curve cancel long", error)

    def _curve_push_undo(self, limit=20):
        """修改曲线前压一份快照：调整/删除/新建都能用“撤销”回退。"""
        try:
            snapshot = [[float(item[0]), int(item[1])] for item in (self.curve_segments or [])]
            name = str(self._curve_current_name or "")
            stack = self._curve_undo
            if stack and stack[-1][0] == snapshot and stack[-1][1] == name:
                return
            stack.append((snapshot, name))
            if len(stack) > limit:
                del stack[:len(stack) - limit]
        except Exception as error:
            _log("curve undo push", error)

    def _curve_restore(self, segments, name=""):
        self.curve_segments = [[float(item[0]), int(item[1])] for item in segments]
        if name:
            self._curve_current_name = name
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def on_curve_undo(self):
        """撤销上一次调整/删除/新建。"""
        try:
            stack = self._curve_undo
            if not stack:
                _toast(self.context, "没有可撤销的操作")
                return
            segments, name = stack.pop()
            if not segments:
                _toast(self.context, "没有可撤销的操作")
                return
            self._curve_restore(segments, name)
            _toast(self.context, "已撤销")
        except Exception as error:
            _log("curve undo", error)

    def _curve_show_menu(self, index):
        """长按曲线点弹菜单：点“删除这一段”才真删，防止误触直接丢段。"""
        try:
            from android.app import AlertDialog
            from java import jarray
            segments = self.curve_segments
            if not (0 <= index < len(segments)):
                return
            temp, minutes = segments[index]
            labels = jarray("java.lang.String")(1)
            labels[0] = "删除这一段"

            def on_item(dialog, which):
                try:
                    dialog.dismiss()
                except Exception:
                    pass
                if int(which) == 0:
                    self._curve_delete_index(index)

            builder = AlertDialog.Builder(self.context)
            builder.setTitle("第 %d 段：%s · %d 分钟" % (
                index + 1, _fmt_temp_label(temp), int(minutes)))
            builder.setItems(labels, _dialog_click_class()(on_item))
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            builder.show()
        except Exception as error:
            _log("curve menu", error)

    def _curve_delete_index(self, index):
        if len(self.curve_segments) <= 1:
            _toast(self.context, "至少保留一段")
            return
        if not (0 <= index < len(self.curve_segments)):
            return
        self._curve_push_undo()
        del self.curve_segments[index]
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_disallow(False)
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def _curve_schedule_long(self, index):
        self._curve_cancel_long()

        def fire():
            self._curve_long_runnable = None
            if self._closed or self._curve_drag_index != index:
                return
            # 长按不再直接删除：先弹菜单，点“删除”才真删（避免误触丢一段）
            self._curve_drag_index = None
            self._curve_drag_axis = None
            self._curve_drag_preview = None
            self._curve_disallow(False)
            self._draw_curve()
            self._curve_show_menu(index)

        runnable = _runnable_class()(fire)
        self._curve_long_runnable = runnable
        try:
            _handler().postDelayed(runnable, int(_CURVE_LONG_PRESS_MS))
        except Exception as error:
            _log("curve long press", error)
            self._curve_long_runnable = None

    def _curve_touch(self, view, event):
        try:
            from android.view import MotionEvent
            action = int(event.getActionMasked())
            x = float(event.getX())
            y = float(event.getY())
            count = int(event.getPointerCount())
            if count >= 2:
                if action == int(MotionEvent.ACTION_CANCEL):
                    self._curve_end_pinch()
                    return True
                if not self._curve_pinch_active:
                    self._curve_begin_pinch(event)
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    self._curve_update_pinch(event)
                return True
            if self._curve_pinch_active:
                if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                    self._curve_end_pinch()
                return True
            if action == int(MotionEvent.ACTION_DOWN):
                index = self._curve_hit(x, y)
                if index is None:
                    return False
                layout = self._curve_layout()
                px, py = self._curve_point_xy(index, layout)
                self._curve_cancel_long()
                self._curve_drag_index = index
                self._curve_drag_axis = self._curve_axis_max()
                self._curve_drag_offset = (x - px, y - py)
                item = self.curve_segments[index]
                self._curve_drag_preview = [float(item[0]), float(item[1])]
                self._curve_down = (x, y)
                self._curve_disallow(True)
                self._curve_schedule_long(index)
                self._draw_curve()
                return True
            if action == int(MotionEvent.ACTION_MOVE):
                if self._curve_drag_index is None:
                    return False
                dx = abs(x - self._curve_down[0])
                dy = abs(y - self._curve_down[1])
                if dx > _dp(self.context, 4) or dy > _dp(self.context, 4):
                    self._curve_cancel_long()
                self._curve_update_preview(x, y)
                return True
            if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                self._curve_disallow(False)
                if self._curve_drag_index is None:
                    self._curve_drag_preview = None
                    return False
                self._curve_cancel_long()
                if action == int(MotionEvent.ACTION_UP):
                    self._curve_commit_drag()
                else:
                    self._curve_drag_index = None
                    self._curve_drag_axis = None
                    self._curve_drag_preview = None
                    self._draw_curve()
                return True
        except Exception as error:
            _log("curve touch", error)
        return False

    def _curve_scroll_touch(self, view, event):
        try:
            from android.view import MotionEvent
            action = int(event.getActionMasked())
            count = int(event.getPointerCount())
            if action == int(MotionEvent.ACTION_DOWN):
                return False
            if count >= 2:
                if action == int(MotionEvent.ACTION_CANCEL):
                    self._curve_end_pinch()
                    return True
                if not self._curve_pinch_active:
                    self._curve_begin_pinch(event)
                    return True
                if action == int(MotionEvent.ACTION_MOVE):
                    self._curve_update_pinch(event)
                return True
            if self._curve_pinch_active:
                if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                    self._curve_end_pinch()
                return True
        except Exception as error:
            _log("curve scroll touch", error)
        return False

    def _curve_update_preview(self, x, y):
        index = self._curve_drag_index
        if index is None or not (0 <= index < len(self.curve_segments)):
            return
        layout = self._curve_layout(self._curve_drag_axis)
        adj_x = x - self._curve_drag_offset[0]
        adj_y = y - self._curve_drag_offset[1]
        temp = self._curve_temp_from_y(adj_y, layout)
        prev = sum(float(item[1]) for item in self.curve_segments[:index])
        span = max(1.0, layout["right"] - layout["left"])
        cum = self._curve_cum_from_x(adj_x, layout)
        bounds = layout.get("seg_bounds") or []
        if bounds and adj_x > bounds[-1] + 1.0:
            # 手指越过已绘制末端（最后一段要能拖到 99 分钟）：按坐标轴线性外推，
            # 不够长就把坐标轴放大，否则拖动会被当前总时长卡死。
            axis = max(float(layout["max_x"]), 1.0)
            cum = (adj_x - layout["left"]) / span * axis
            need = prev + max(1.0, min(99.0, cum - prev))
            if need > axis * 0.96:
                self._curve_drag_axis = int(((need * 1.05) + 9) // 10) * 10
                layout = self._curve_layout(self._curve_drag_axis)
                span = max(1.0, layout["right"] - layout["left"])
                cum = (adj_x - layout["left"]) / span * layout["max_x"]
        max_duration = max(1.0, min(99.0, layout["max_x"] - prev))
        duration = max(1.0, min(max_duration, cum - prev))
        preview = self._curve_drag_preview
        if preview is None:
            preview = [float(self.curve_segments[index][0]), float(self.curve_segments[index][1])]
            self._curve_drag_preview = preview
        if abs(preview[0] - temp) < 1e-4 and abs(preview[1] - duration) < 1e-4:
            return
        preview[0] = temp
        preview[1] = duration
        # 拖动过程中同步刷新下方数值框（按 0.5℃/整数分钟预览）
        try:
            snap_temp = self._curve_snap_temp(temp)
            snap_minutes = max(1, min(99, int(duration + 0.5)))
            preview_segments = []
            for pos, item in enumerate(self.curve_segments):
                if pos == index:
                    preview_segments.append([snap_temp, snap_minutes])
                else:
                    preview_segments.append([item[0], int(item[1])])
            self._curve_set_text(format_curve_text(preview_segments))
        except Exception as error:
            _log("curve preview text", error)
        self._draw_curve()

    def _curve_commit_drag(self):
        index = self._curve_drag_index
        preview = self._curve_drag_preview
        if index is not None and preview is not None and 0 <= index < len(self.curve_segments):
            temp = self._curve_snap_temp(preview[0])
            minutes = max(1, min(99, int(float(preview[1]) + 0.5)))
            old = self.curve_segments[index]
            if int(old[1]) != minutes or abs(float(old[0]) - float(temp)) > 1e-6:
                self._curve_push_undo()
                self.curve_segments[index] = [temp, minutes]
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def _sync_curve_text_from_segments(self):
        self._curve_set_text(format_curve_text(self.curve_segments))

    def _curve_push_live_update(self):
        try:
            curve = _ENGINE.snapshot().get("curve") or {}
            if curve.get("running") and self.curve_segments:
                segments = [[float(item[0]), int(item[1])] for item in self.curve_segments]
                _ENGINE.update_curve(segments)
        except Exception as error:
            _log("curve live update", error)

    def _on_curve_text(self, text):
        if self._curve_syncing:
            return
        try:
            text = str(text or "")
            if not text.strip():
                return
            segments, _error = parse_curve_text(text)
            if not segments:
                return
            changed = format_curve_text(self.curve_segments) != format_curve_text(segments)
            if changed:
                self._curve_push_undo()
            self.curve_segments = segments
            self._curve_rebuild_canvas()
            if changed:
                self._update_curve_status()
                self._curve_schedule_autosave()
                self._curve_push_live_update()
                self._draw_curve()
            desired = format_curve_text(segments)
            if desired != text:
                try:
                    sel = int(self.curve_input.getSelectionStart())
                except Exception:
                    sel = len(text)
                content_before = sum(1 for ch in text[:max(0, sel)] if not ch.isspace())
                self._curve_syncing = True
                try:
                    self.curve_input.setText(desired)
                    seen = 0
                    pos = len(desired)
                    if content_before <= 0:
                        pos = 0
                    else:
                        for index, ch in enumerate(desired):
                            if not ch.isspace():
                                seen += 1
                                if seen == content_before:
                                    pos = index + 1
                                    break
                    self.curve_input.setSelection(min(len(desired), max(0, pos)))
                finally:
                    self._curve_syncing = False
        except Exception as error:
            _log("curve text", error)

    def _update_curve_status(self):
        try:
            curve = _ENGINE.snapshot().get("curve") or {}
            running = bool(curve.get("running"))
            if running:
                index = max(1, int(curve.get("index") or 0))
                count = int(curve.get("count") or 0)
                seg_total = int(curve.get("segment_seconds") or 0)
                if seg_total > 0:
                    seg_elapsed = max(0, int(curve.get("segment_elapsed") or 0))
                    seg_remaining = max(0, int(curve.get("segment_remaining") or (seg_total - seg_elapsed)))
                    total_remaining = max(0, int(curve.get("total_remaining") or 0))
                    text = "曲线运行中 %d/%d · 本段已过 %s · 本段剩 %s · 总剩 %s" % (
                        index, count, _fmt_seconds(seg_elapsed),
                        _fmt_seconds(seg_remaining), _fmt_seconds(total_remaining))
                else:
                    text = "曲线运行中 %d/%d · 准备中" % (index, count)
                color = _OK
            else:
                total = sum(int(item[1]) for item in self.curve_segments)
                text = "曲线未运行（共 %d 段，%d 分钟）" % (len(self.curve_segments), total)
                color = _MUTED
            self.curve_status.setText(text)
            self.curve_status.setTextColor(_color(color))
            if running:
                self._ensure_curve_tick()
                if not self._curve_last_running:
                    self._curve_last_running = True
                    self._draw_curve()
            elif self._curve_last_running:
                self._curve_last_running = False
                self._curve_ticker_active = False
                self._draw_curve()
        except Exception as error:
            _log("curve status", error)

    def _curve_store_path(self):
        try:
            import os
            base = self.context.getFilesDir().getAbsolutePath()
            return os.path.join(base, "midea_curves.json")
        except Exception as error:
            _log("curve store path", error)
            return None

    def _curve_load_store(self):
        self._saved_curves = []
        try:
            import json, os
            path = self._curve_store_path()
            if not path or not os.path.isfile(path):
                return
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            items = data.get("items") if isinstance(data, dict) else data
            saved = []
            for item in items or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "").strip()
                text_value = str(item.get("text") or "").strip()
                if name and text_value:
                    saved.append({"name": name, "text": text_value})
            self._saved_curves = saved
            current = data.get("current") if isinstance(data, dict) else None
            if isinstance(current, dict):
                segments, _error = parse_curve_text(current.get("text") or "")
                if segments:
                    self.curve_segments = segments
                    name = str(current.get("name") or "").strip()
                    self._curve_current_name = name
                    self._curve_name_is_default = (name == format_curve_text(segments))
        except Exception as error:
            _log("curve load store", error)

    def _curve_write_store(self):
        try:
            import json
            path = self._curve_store_path()
            if not path:
                return False
            payload = {
                "items": self._saved_curves,
                "current": {
                    "name": self._curve_current_name,
                    "text": format_curve_text(self.curve_segments),
                },
            }
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False)
            return True
        except Exception as error:
            _log("curve write store", error)
            return False

    def _curve_schedule_autosave(self, delay=500):
        if self._closed:
            return
        try:
            if self._curve_autosave_proxy is None:
                self._curve_autosave_proxy = _runnable_class()(self._curve_autosave_now)
            handler = _handler()
            handler.removeCallbacks(self._curve_autosave_proxy)
            handler.postDelayed(self._curve_autosave_proxy, int(delay))
        except Exception as error:
            _log("curve autosave schedule", error)

    def _curve_autosave_now(self):
        try:
            text_value = format_curve_text(self.curve_segments)
            if not text_value:
                return
            name = str(self._curve_current_name or "").strip()
            is_default_name = bool(self._curve_name_is_default or not name or name == text_value)
            if is_default_name:
                new_name = text_value
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if name and name != new_name and item_name == name:
                        continue
                    if item_name == new_name:
                        if not placed:
                            kept.append({"name": new_name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": new_name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = new_name
                self._curve_name_is_default = True
            else:
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": text_value})
                self._saved_curves = kept
                self._curve_name_is_default = False
            self._curve_write_store()
        except Exception as error:
            _log("curve autosave", error)

    def _curve_ask_name(self, title, default_name, on_confirm):
        try:
            from android.app import AlertDialog
            from android.widget import EditText
            context = self.context
            edit = EditText(context)
            edit.setSingleLine(True)
            edit.setTextColor(_color(_INK))
            edit.setTextSize(15.0)
            edit.setHint("不填则用数值框内容作为名字")
            edit.setHintTextColor(_color(_MUTED))
            if default_name:
                edit.setText(str(default_name))
                try:
                    edit.setSelection(len(str(default_name)))
                except Exception:
                    pass
            builder = AlertDialog.Builder(context)
            builder.setTitle(str(title))
            builder.setView(edit)
            builder.setPositiveButton("确定", _dialog_click_class()(
                lambda dialog, which: on_confirm(str(edit.getText().toString()))))
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            builder.show()
        except Exception as error:
            _log("curve dialog", error)

    def on_curve_new(self):
        try:
            self._curve_autosave_now()
            template = [[float(item[0]), int(item[1])] for item in _DEFAULT_CURVE]
            template_text = format_curve_text(template)
            existing_names = set(str(item.get("name") or "") for item in self._saved_curves)
            if template_text and template_text not in existing_names:
                default_name = template_text
            else:
                index = 1
                default_name = "新曲线%d" % index
                while default_name in existing_names:
                    index += 1
                    default_name = "新曲线%d" % index

            def confirm(name):
                name = str(name or "").strip() or default_name
                if not name:
                    return
                new_segments = [[float(item[0]), int(item[1])] for item in _DEFAULT_CURVE]
                new_text = format_curve_text(new_segments)
                self._curve_push_undo()
                self.curve_segments = new_segments
                self._curve_current_name = name
                self._curve_name_is_default = (name == new_text)
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": new_text})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": new_text})
                self._saved_curves = kept
                self._curve_write_store()
                self._curve_rebuild_canvas()
                self._sync_curve_text_from_segments()
                self._update_curve_status()
                self._curve_push_live_update()
                self._draw_curve()
                try:
                    self.curve_scroll.scrollTo(0, 0)
                except Exception:
                    pass
                _toast(self.context, "已新增曲线：%s" % name)

            self._curve_ask_name("新增曲线（重名会覆盖）", default_name, confirm)
        except Exception as error:
            _log("curve new", error)

    def on_curve_save(self):
        try:
            if not self.curve_segments:
                _toast(self.context, "曲线为空")
                return
            self._curve_autosave_now()
            text_value = format_curve_text(self.curve_segments)
            if self._curve_current_name and not self._curve_name_is_default:
                default_name = self._curve_current_name
            else:
                default_name = text_value

            def confirm(name):
                name = str(name or "").strip() or text_value
                if not name:
                    _toast(self.context, "曲线为空")
                    return
                old_name = self._curve_current_name
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if old_name and old_name != name and item_name == old_name:
                        continue
                    if item_name == name:
                        if not placed:
                            kept.append({"name": name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = name
                self._curve_name_is_default = (name == text_value)
                self._curve_write_store()
                _toast(self.context, "已保存曲线：%s" % name)

            self._curve_ask_name("保存曲线（重名会覆盖）", default_name, confirm)
        except Exception as error:
            _log("curve save", error)

    def on_curve_list(self):
        try:
            self._curve_autosave_now()
            if not self._saved_curves:
                _toast(self.context, "还没有保存的曲线")
                return
            from android.app import AlertDialog
            current_text = format_curve_text(self.curve_segments)
            snapshot = _ENGINE.snapshot().get("curve") or {}
            running_text = ""
            if snapshot.get("running"):
                running_text = format_curve_text(snapshot.get("segments") or [])
            entries = []
            for idx, item in enumerate(self._saved_curves):
                entries.append({
                    "name": str(item.get("name") or ""),
                    "text": str(item.get("text") or "").strip(),
                    "saved_index": idx,
                })
            if running_text and not any(entry["text"] == running_text for entry in entries):
                entries.append({"name": running_text, "text": running_text, "saved_index": -1})
            labels = []
            for entry in entries:
                name = entry["name"]
                text_value = entry["text"]
                prefix = ""
                if text_value == current_text:
                    prefix += "(当前)"
                if running_text and text_value == running_text:
                    prefix += "(运行)"
                if name == text_value or not text_value:
                    label = prefix + name
                else:
                    preview = text_value if len(text_value) <= 18 else text_value[:18] + "…"
                    label = "%s%s  %s" % (prefix, name, preview)
                labels.append(label)

            from android.widget import LinearLayout as _ListLayout, ScrollView, TextView
            from android.view import View
            context = self.context
            box = _ListLayout(context)
            box.setOrientation(_ListLayout.VERTICAL)
            box.setPadding(_dp(context, 6), _dp(context, 2), _dp(context, 6), _dp(context, 2))
            holder = {"dialog": None}

            def choose(idx):
                dialog = holder.get("dialog")
                if dialog is not None:
                    try:
                        dialog.dismiss()
                    except Exception:
                        pass
                if not (0 <= idx < len(entries)):
                    return
                entry = entries[idx]
                name = entry["name"]
                text_value = entry["text"]
                segments, error = parse_curve_text(text_value)
                if not segments:
                    _toast(self.context, "曲线数据无效：%s" % (error or ""))
                    return
                self.curve_segments = segments
                self._curve_current_name = name
                canonical = format_curve_text(segments)
                self._curve_name_is_default = (name == canonical)
                self._curve_rebuild_canvas()
                self._curve_set_text(canonical)
                self._update_curve_status()
                self._curve_schedule_autosave()
                self._curve_push_live_update()
                self._draw_curve()
                _toast(self.context, "已恢复曲线：%s" % name)

            for idx, label in enumerate(labels):
                row = TextView(context)
                row.setText(label)
                row.setTextSize(14.0)
                row.setTextColor(_color(_INK))
                row.setPadding(_dp(context, 12), _dp(context, 12), _dp(context, 12), _dp(context, 12))
                row.setBackground(_rounded(context, _SOFT, 8))
                row.setClickable(True)
                row.setOnClickListener(_click_class()(lambda i=idx: choose(i)))
                params = _ListLayout.LayoutParams(-1, -2)
                if idx < len(labels) - 1:
                    params.setMargins(0, 0, 0, _dp(context, 6))
                box.addView(row, params)

            scroller = ScrollView(context)
            scroller.addView(box)
            builder = AlertDialog.Builder(context)
            builder.setTitle("曲线列表（点选恢复）")
            builder.setView(scroller)
            builder.setNegativeButton("取消", _dialog_click_class()(lambda dialog, which: None))
            dialog = builder.create()
            holder["dialog"] = dialog
            dialog.show()
        except Exception as error:
            _log("curve list", error)

    def on_curve_rename(self):
        try:
            self._curve_autosave_now()
            name = self._curve_current_name
            if not name:
                _toast(self.context, "请先在曲线列表选择要重命名的曲线")
                return

            def confirm(new_name):
                new_name = str(new_name or "").strip() or format_curve_text(self.curve_segments)
                if not new_name:
                    return
                old_name = self._curve_current_name
                text_value = format_curve_text(self.curve_segments)
                kept = []
                placed = False
                for item in self._saved_curves:
                    item_name = str(item.get("name") or "")
                    if item_name == old_name and old_name != new_name:
                        continue
                    if item_name == new_name:
                        if not placed:
                            kept.append({"name": new_name, "text": text_value})
                            placed = True
                        continue
                    kept.append(item)
                if not placed:
                    kept.append({"name": new_name, "text": text_value})
                self._saved_curves = kept
                self._curve_current_name = new_name
                self._curve_name_is_default = (new_name == text_value)
                self._curve_write_store()
                _toast(self.context, "已重命名为：%s" % new_name)

            self._curve_ask_name("重命名曲线", name, confirm)
        except Exception as error:
            _log("curve rename", error)

    def on_curve_add(self):
        last = self.curve_segments[-1] if self.curve_segments else [26, 10]
        try:
            temp = float(last[0])
        except Exception:
            temp = 26.0
        if abs(temp - CURVE_OFF) < 1e-6 or abs(temp - CURVE_FAN) < 1e-6:
            temp = 26.0
        self._curve_push_undo()
        self.curve_segments.append([temp, 10])
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()
        try:
            proxy = getattr(self, "_curve_scroll_end_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._scroll_curve_end)
                self._curve_scroll_end_proxy = proxy
            _handler().postDelayed(proxy, 60)
        except Exception as error:
            _log("curve scroll end", error)

    def on_curve_del(self):
        if len(self.curve_segments) <= 1:
            _toast(self.context, "至少保留一段")
            return
        self._curve_push_undo()
        self.curve_segments.pop()
        self._curve_rebuild_canvas()
        self._sync_curve_text_from_segments()
        self._update_curve_status()
        self._curve_schedule_autosave()
        self._curve_push_live_update()
        self._draw_curve()

    def on_curve_start(self):
        segments = [[float(item[0]), int(item[1])] for item in self.curve_segments]
        if not segments:
            _toast(self.context, "曲线为空")
            return
        self._curve_autosave_now()
        if not _ENGINE.start_curve(segments):
            error = _ENGINE.snapshot().get("error") or "启动失败"
            _toast(self.context, "启动失败：%s" % error)
            return
        _toast(self.context, "曲线已启动")
        self._update_curve_status()
        self._draw_curve()

    def on_curve_stop(self):
        active = _ENGINE.stop_curve("已停止温度曲线")
        _toast(self.context, "已停止曲线" if active else "曲线未在运行")
        self._update_curve_status()
        self._draw_curve()

    def _pad_for_ime(self, root):
        """Android 15 强制 edge-to-edge 后 adjustResize 失效，监听 WindowInsets 让出键盘高度。"""
        try:
            from android.os import Build
            if int(Build.VERSION.SDK_INT) < 35:
                return
            from android.view import View, WindowInsets
            from java import dynamic_proxy

            page = self
            ime_type = WindowInsets.Type.ime()
            nav_type = WindowInsets.Type.navigationBars()
            status_type = WindowInsets.Type.statusBars()

            class OnInsetsProxy(dynamic_proxy(View.OnApplyWindowInsetsListener)):
                def __init__(self, fn=None):
                    super().__init__()
                    self.fn = fn

                def onApplyWindowInsets(self, view, insets):
                    if self.fn is not None:
                        try:
                            self.fn(view, insets)
                        except BaseException as error:
                            _log("insets", error)
                    return insets

            def apply_insets(view, insets):
                ime = int(insets.getInsets(ime_type).bottom)
                nav = int(insets.getInsets(nav_type).bottom)
                status = int(insets.getInsets(status_type).top)
                view.setPadding(0, status, 0, max(ime, nav))
                if ime > 0:
                    page._reveal_curve_input(220)

            root.setOnApplyWindowInsetsListener(OnInsetsProxy(apply_insets))
            root.requestApplyInsets()
        except Exception as error:
            _log("pad for ime", error)

    def _on_curve_input_focus(self, view, has_focus):
        if has_focus:
            self._reveal_curve_input(260)

    def _reveal_curve_input(self, delay=220):
        try:
            proxy = getattr(self, "_curve_reveal_proxy", None)
            if proxy is None:
                proxy = _runnable_class()(self._reveal_curve_input_now)
                self._curve_reveal_proxy = proxy
            handler = _handler()
            try:
                handler.removeCallbacks(proxy)
            except Exception:
                pass
            handler.postDelayed(proxy, int(delay))
        except Exception as error:
            _log("curve reveal schedule", error)

    def _reveal_curve_input_now(self):
        try:
            if self._closed:
                return
            view = getattr(self, "curve_input", None)
            scroll = getattr(self, "scroll", None)
            if view is None or scroll is None or not view.hasFocus():
                return
            loc = [0, 0]
            view.getLocationInWindow(loc)
            scroll_loc = [0, 0]
            scroll.getLocationInWindow(scroll_loc)
            top = int(loc[1])
            bottom = top + int(view.getHeight())
            visible_top = int(scroll_loc[1]) + _dp(self.context, 12)
            visible_bottom = int(scroll_loc[1]) + int(scroll.getHeight()) - _dp(self.context, 48)
            if bottom > visible_bottom:
                scroll.smoothScrollBy(0, bottom - visible_bottom)
            elif top < visible_top:
                scroll.smoothScrollBy(0, top - visible_top)
        except Exception as error:
            _log("curve reveal", error)

    def _build(self):
        from android.view import ViewGroup
        from android.widget import LinearLayout, ScrollView, TextView

        context = self.context
        root = LinearLayout(context)
        root.setOrientation(LinearLayout.VERTICAL)
        root.setBackgroundColor(_color(_PAGE_BG))
        root.setLayoutParams(ViewGroup.LayoutParams(-1, -1))
        self.root = root
        self._pad_for_ime(root)

        scroll = ScrollView(context)
        scroll.setLayoutParams(LinearLayout.LayoutParams(-1, -1))
        self.scroll = scroll
        body = LinearLayout(context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 12))
        body.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        try:
            body.setClipChildren(False)
            body.setClipToPadding(False)
        except Exception as error:
            _log("body clip", error)
        scroll.addView(body)
        root.addView(scroll)
        self.body = body

        # 标题跟随整页滚动（不做悬浮标题栏）
        head_bar = self._row(0)
        head_bar.setPadding(_dp(context, 4), _dp(context, 6), _dp(context, 4), 0)
        head_bar.addView(self._text("美的空调 BLE", 18, _INK, True))
        self.status_chip = self._text("未连接", 12, _MUTED)
        self.status_chip.setGravity(17)
        head_bar.addView(self._spacer(self.status_chip))
        body.addView(head_bar)

        # 扫描卡片
        scan_card = self._card()
        head = self._row(0)
        head.addView(self._text("美的设备", 14, _INK, True))
        self.scan_hint = self._text("", 12, _MUTED)
        head.addView(self._spacer(self.scan_hint))
        scan_card.addView(head)

        row = self._row(8)
        self.btn_scan = self._button("扫描设备", self.on_scan, _ACCENT, "#FFFFFF")
        row.addView(self.btn_scan)
        row.addView(self._button("断开", self.on_disconnect, _SOFT, _INK))
        scan_card.addView(row)

        self.auto_hint = self._text("自动连接：未设置", 11, _MUTED)
        self.auto_hint.setPadding(0, _dp(context, 6), 0, 0)
        scan_card.addView(self.auto_hint)

        self.device_box = LinearLayout(context)
        self.device_box.setOrientation(LinearLayout.VERTICAL)
        self.device_box.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        scan_card.addView(self.device_box)
        self.device_hint = self._text("点“扫描设备”，右侧 ☆ 记住下次自动连接", 11, _MUTED)
        self.device_hint.setPadding(0, _dp(context, 6), 0, 0)
        scan_card.addView(self.device_hint)
        body.addView(scan_card)

        # 状态卡片
        state_card = self._card()
        state_card.addView(self._text("状态", 14, _INK, True))
        self.temp_view = self._text("-- ℃", 32, _INK, True)
        self.temp_view.setPadding(0, _dp(context, 2), 0, 0)
        state_card.addView(self.temp_view)
        self.detail_view = self._text("未连接设备", 13, _MUTED)
        self.detail_view.setPadding(0, _dp(context, 2), 0, 0)
        state_card.addView(self.detail_view)
        self.sensor_view = self._text("室内 -- · 室外 --", 12, _MUTED)
        state_card.addView(self.sensor_view)
        body.addView(state_card)

        # 控制卡片
        control = self._card()
        control.addView(self._text("控制", 14, _INK, True))

        row = self._row(8)
        self.btn_power = self._button("开机 / 关机", self.on_power, _SOFT, _INK)
        row.addView(self.btn_power)
        self.btn_refresh = self._button("刷新状态", self.on_refresh, _SOFT, _INK)
        row.addView(self.btn_refresh)
        control.addView(row)

        control.addView(self._text("模式", 12, _MUTED))
        row = self._row(4)
        self._mode_buttons = {}
        for name in ("auto", "cool", "dry", "heat", "fan"):
            button = self._button(MODE_LABELS[name], lambda key=name: self.on_mode(key), _SOFT, _INK, 13, 36)
            self._mode_buttons[name] = button
            row.addView(button)
        control.addView(row)

        control.addView(self._text("温度", 12, _MUTED))
        row = self._row(4)
        row.addView(self._temp_button("－", -0.5))
        self.temp_set_view = self._text("-- ℃", 18, _INK, True)
        self.temp_set_view.setGravity(17)
        self.temp_set_view.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.4))
        row.addView(self.temp_set_view)
        row.addView(self._temp_button("＋", 0.5))
        control.addView(row)

        control.addView(self._text("风速", 12, _MUTED))
        row = self._row(4)
        self._fan_buttons = {}
        for name in ("low", "mid", "high", "auto"):
            button = self._button(WIND_LABELS[name], lambda key=name: self.on_fan(key), _SOFT, _INK, 13, 36)
            self._fan_buttons[name] = button
            row.addView(button)
        control.addView(row)

        control.addView(self._text("摆风", 12, _MUTED))
        row = self._row(4)
        self.btn_swing_ud = self._button("上下摆风", self.on_swing_ud, _SOFT, _INK, 13, 36)
        row.addView(self.btn_swing_ud)
        self.btn_swing_lr = self._button("左右摆风", self.on_swing_lr, _SOFT, _INK, 13, 36)
        row.addView(self.btn_swing_lr)
        control.addView(row)
        body.addView(control)

        # 美居功能卡片：防直吹等属性帧开关 + 0x40 控制帧开关
        feature_card = self._card()
        feature_card.addView(self._text("功能", 14, _INK, True))
        self._feature_buttons = {}
        row = None
        for index, key in enumerate(FEATURE_ORDER):
            if index % 4 == 0:
                row = self._row(6)
                feature_card.addView(row)
            button = self._button(FEATURE_LABELS[key],
                                  lambda name=key: self.on_feature(name), _SOFT, _INK, 12, 34)
            self._feature_buttons[key] = button
            row.addView(button)
        body.addView(feature_card)

        # 固定风向角度卡片（0x09/0x0A 单值下发，0xB1 查询回显）
        angle_card = self._card()
        angle_card.addView(self._text("固定风向角度（设备端）", 14, _INK, True))
        self.angle_view = self._text("未获取到角度回包（点查询角度）", 12, _MUTED)
        self.angle_view.setPadding(0, _dp(context, 4), 0, 0)
        angle_card.addView(self.angle_view)

        self._angle_sync = 0.0
        self._angle_seen = {}
        angle_card.addView(self._text("上下 UD 固定角度（1/25/50/75/100 五档，松手即生效）", 12, _MUTED))
        row, self.angle_ud_bar, self.angle_ud_value = self._slider_row(
            "UD", ANGLE_STEPS[0], 100,
            lambda progress: self._send_angle("ud", progress), steps=ANGLE_STEPS)
        angle_card.addView(row)

        angle_card.addView(self._text("左右 LR 固定角度（1/25/50/75/100 五档，松手即生效）", 12, _MUTED))
        row, self.angle_lr_bar, self.angle_lr_value = self._slider_row(
            "LR", ANGLE_STEPS[0], 100,
            lambda progress: self._send_angle("lr", progress), steps=ANGLE_STEPS)
        angle_card.addView(row)

        row = self._row(1)
        row.addView(self._button("查询角度", self.on_query_angle, _SOFT, _INK, 13, 36))
        angle_card.addView(row)
        body.addView(angle_card)

        # 定时卡片（设备端协议定时：空调自己倒计时）
        timing_card = self._card()
        timing_card.addView(self._text("定时（设备端）", 14, _INK, True))
        self.timing_view = self._text("未设定定时", 12, _MUTED)
        self.timing_view.setPadding(0, _dp(context, 4), 0, 0)
        timing_card.addView(self.timing_view)

        timing_card.addView(self._text("定时关机", 12, _MUTED))
        row = self._row(4)
        for minutes in (30, 60, 120):
            row.addView(self._button("%d 分钟" % minutes,
                                     lambda value=minutes: self.on_timing("off", value),
                                     _SOFT, _INK, 13, 36))
        timing_card.addView(row)

        timing_card.addView(self._text("定时开机", 12, _MUTED))
        row = self._row(4)
        for minutes in (30, 60, 120):
            row.addView(self._button("%d 分钟" % minutes,
                                     lambda value=minutes: self.on_timing("on", value),
                                     _SOFT, _INK, 13, 36))
        timing_card.addView(row)

        row = self._row(8)
        row.addView(self._button("取消定时", lambda: self.on_timing("clear", 0), _SOFT, _INK))
        timing_card.addView(row)

        timing_card.addView(self._text("自定义分钟（1-1440）", 12, _MUTED))
        row = self._row(6)
        self.timing_input = self._input("输入分钟数")
        row.addView(self.timing_input)
        row.addView(self._button("定时关", lambda: self.on_timing_custom("off"), _SOFT, _INK, 13, 36))
        row.addView(self._button("定时开", lambda: self.on_timing_custom("on"), _SOFT, _INK, 13, 36))
        timing_card.addView(row)
        body.addView(timing_card)

        # 温度曲线卡片（多段温度定时，曲线图与数字框双向同步）
        metrics = context.getResources().getDisplayMetrics()
        screen_w = max(360, int(metrics.widthPixels))
        curve_card = self._card()
        # 曲线图和数字框左右顶格：抵消 body 的 10dp 内边距并按屏幕宽度撑满
        card_params = LinearLayout.LayoutParams(screen_w, -2)
        card_params.setMargins(-_dp(context, 10), _dp(context, 8), -_dp(context, 10), 0)
        curve_card.setLayoutParams(card_params)
        curve_card.setPadding(0, _dp(context, 9), 0, _dp(context, 9))
        self.curve_segments = [list(item) for item in _DEFAULT_CURVE]
        self._curve_syncing = False
        self._curve_load_store()

        title = self._text("温度曲线（多段定时）", 14, _INK, True)
        title.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        curve_card.addView(title)
        hint = self._text("拖动圆点调节，松手吸附0.5℃；长按圆点删除；88=关机 77=吹风", 11, _MUTED)
        hint.setPadding(_dp(context, 12), _dp(context, 4), _dp(context, 12), 0)
        curve_card.addView(hint)

        from android.widget import EditText, HorizontalScrollView, ImageView
        self.curve_viewport_w = screen_w
        self.curve_h = _dp(context, 360)
        self.curve_scroll = HorizontalScrollView(context)
        self.curve_scroll.setLayoutParams(LinearLayout.LayoutParams(-1, self.curve_h + _dp(context, 12)))
        self.curve_scroll.setHorizontalScrollBarEnabled(True)
        self.curve_scroll.setScrollbarFadingEnabled(False)
        self.curve_scroll.setOnTouchListener(_touch_class()(self._curve_scroll_touch))
        try:
            self.curve_scroll.setBackgroundColor(_color(_SOFT))
        except Exception as error:
            _log("curve scroll bg", error)
        self.curve_view = ImageView(context)
        self.curve_view.setScaleType(ImageView.ScaleType.FIT_XY)
        self.curve_view.setOnTouchListener(_touch_class()(self._curve_touch))
        self.curve_scroll.addView(self.curve_view)
        curve_card.addView(self.curve_scroll)
        self._curve_rebuild_canvas()

        row = self._row(6)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("＋ 加一段", self.on_curve_add, _SOFT, _INK, 12, 34))
        row.addView(self._button("删除末段", self.on_curve_del, _SOFT, _INK, 12, 34))
        row.addView(self._button("撤销", self.on_curve_undo, _SOFT, _INK, 12, 34))
        curve_card.addView(row)

        self.curve_input = EditText(context)
        self.curve_input.setHint("如 2810 28.5_99（整数4位；小数用 温度_分钟）")
        self.curve_input.setTextSize(15.0)
        self.curve_input.setTextColor(_color(_INK))
        self.curve_input.setHintTextColor(_color(_MUTED))
        self.curve_input.setSingleLine(True)
        self.curve_input.setGravity(17)
        self.curve_input.setPadding(_dp(context, 10), _dp(context, 4),
                                    _dp(context, 10), _dp(context, 4))
        self.curve_input.setBackground(_rounded(context, _SOFT, 0))
        self.curve_input.setLayoutParams(LinearLayout.LayoutParams(-1, _dp(context, 44)))
        try:
            from android.text import InputType
            from android.text.method import DigitsKeyListener
            self.curve_input.setInputType(InputType.TYPE_CLASS_NUMBER)
            self.curve_input.setKeyListener(DigitsKeyListener.getInstance("0123456789 ._"))
        except Exception as error:
            _log("curve input", error)
        self._curve_set_text(format_curve_text(self.curve_segments))
        self.curve_input.addTextChangedListener(_text_watch_class()(self._on_curve_text))
        try:
            self.curve_input.setOnFocusChangeListener(_focus_class()(self._on_curve_input_focus))
        except Exception as error:
            _log("curve input focus", error)
        curve_card.addView(self.curve_input)

        row = self._row(8)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("启动曲线", self.on_curve_start, _ACCENT, "#FFFFFF", 13, 36))
        row.addView(self._button("停止曲线", self.on_curve_stop, _SOFT, _INK, 13, 36))
        curve_card.addView(row)

        row = self._row(8)
        row.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        row.addView(self._button("新增曲线", self.on_curve_new, _SOFT, _INK, 12, 34))
        row.addView(self._button("保存曲线", self.on_curve_save, _SOFT, _INK, 12, 34))
        row.addView(self._button("曲线列表", self.on_curve_list, _SOFT, _INK, 12, 34))
        row.addView(self._button("重命名", self.on_curve_rename, _SOFT, _INK, 12, 34))
        curve_card.addView(row)

        self.curve_status = self._text("", 11, _MUTED)
        self.curve_status.setPadding(_dp(context, 12), _dp(context, 4), _dp(context, 12), 0)
        curve_card.addView(self.curve_status)
        body.addView(curve_card)
        self._curve_tick_proxy = _runnable_class()(self._curve_tick)
        self._draw_curve()
        self._update_curve_status()

        # 日志卡片
        log_card = self._card()
        log_card.addView(self._text("日志", 14, _INK, True))
        self.log_view = self._text("", 11, _MUTED)
        self.log_view.setPadding(0, _dp(context, 4), 0, 0)
        log_card.addView(self.log_view)
        body.addView(log_card)

    # ---------------- 渲染
    def render(self):
        if self._closed:
            return
        try:
            state = _ENGINE.snapshot()
            connection = state["connection"]
            chip = {"idle": "未连接", "connecting": "连接中", "connected": "已连接"}.get(connection, connection)
            self.status_chip.setText(chip)
            self.status_chip.setTextColor(_color(_OK if connection == "connected"
                                                 else (_WARN if connection == "connecting" else _MUTED)))
            if state["devices"]:
                self._render_devices(state["devices"])
            if state["scanning"]:
                self.scan_hint.setText("扫描中… 已发现 %d 台（剩 %d 秒）" % (
                    len(state["devices"]), int(state.get("scan_left") or 0)))
            else:
                self.scan_hint.setText("发现 %d 台" % len(state["devices"]) if state["devices"] else "")
            auto = _load_auto()
            self.auto_hint.setText("自动连接：" + (
                ("%s %s" % (auto.get("name") or "", auto["address"])).strip() if auto else "未设置（点设备 ☆）"))
            if connection == "idle":
                self.temp_view.setText("-- ℃")
                self.detail_view.setText(state["error"] or "未连接设备")
                self.temp_set_view.setText("-- ℃")
            else:
                name = state["device"] or state["address"]
                self.temp_view.setText("%.1f ℃" % float(state["temperature"]))
                self.detail_view.setText("%s · %s · %s" % (
                    "运行中" if state["power"] else "已关机",
                    MODE_LABELS.get(state["mode"], state["mode"]),
                    WIND_LABELS.get(state["fan"], state["fan"])))
                self.temp_set_view.setText("%.1f ℃" % float(state["temperature"]))
                if state["error"]:
                    self.detail_view.setText("%s（%s）" % (name, state["error"]))
            indoor = state["indoor"]
            outdoor = state["outdoor"]
            self.sensor_view.setText("室内 %s · 室外 %s" % (
                "--" if indoor is None else "%.1f℃" % indoor,
                "--" if outdoor is None else "%.1f℃" % outdoor))
            self._highlight(self._mode_buttons, state["mode"])
            self._highlight(self._fan_buttons, state["fan"])
            self.btn_swing_ud.setBackground(_rounded(self.context, _ACCENT if state["up_down"] else _SOFT, 10))
            self.btn_swing_ud.setTextColor(_color("#FFFFFF" if state["up_down"] else _INK))
            self.btn_swing_lr.setBackground(_rounded(self.context, _ACCENT if state["left_right"] else _SOFT, 10))
            self.btn_swing_lr.setTextColor(_color("#FFFFFF" if state["left_right"] else _INK))
            props = state.get("props") or {}
            on_map = {
                "against_cool": bool(props.get("42/00")),
                "auto_against_cool": bool(props.get("26/02")),
                "no_wind_sense": bool(props.get("18/00")),
                "prevent_super_cool": bool(props.get("49/00")),
                "self_clean": bool(props.get("39/00")),
                "sleep": bool(state.get("sleep")),
                "turbo": bool(state.get("turbo")),
                "eco": bool(state.get("eco")),
                "elec_heat": bool(state.get("elec_heat")),
                "natural_wind": bool(state.get("natural_wind")),
                "buzzer": bool(state.get("buzzer", True)),
                "power_save": bool(state.get("power_save")),
            }
            for name, button in (getattr(self, "_feature_buttons", None) or {}).items():
                active = bool(on_map.get(name))
                button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 10))
                button.setTextColor(_color("#FFFFFF" if active else _INK))
                if name == "against_cool":
                    # 0x42 是 1/2 两档枚举：按钮上显示回读值，点一下切到另一档
                    showing = props.get("42/00")
                    button.setText("防直吹 %s" % ("?" if showing is None else showing))
            force_sync = time.monotonic() < getattr(self, "_angle_sync", 0.0)
            angle_parts = []
            for key in ("ud", "lr"):
                angle = state.get("angle_" + key) or {}
                swinging = bool(state.get("up_down") if key == "ud" else state.get("left_right"))
                if angle.get("up") is not None and angle.get("down") is not None:
                    angle_parts.append("%s 范围 %s/%s" % (key.upper(), angle.get("up"), angle.get("down")))
                if swinging:
                    # 摆风优先：此时设备回读的固定角度不是真实停位；拖固定角度会先把摆风关掉，
                    # 关掉后下一帧就自然回到“固定角度”。右侧数字改显“摆风”，不再显示旧档位。
                    self._set_angle_value(key, "摆风")
                    current = angle.get("cur")
                    if current is None:
                        angle_parts.append("%s 自动摆风" % key.upper())
                    else:
                        angle_parts.append("%s 当前 %s（自动摆风）" % (key.upper(), int(current)))
                    continue
                if angle.get("cur") is not None:
                    current = int(angle.get("cur"))
                    if current in ANGLE_STEPS:
                        note = "固定角度"
                    elif current == 0:
                        # 停掉摆风后设备把固定角度归零，不回报导风板实际停在哪
                        note = "未设定固定角度"
                    else:
                        note = "非标准档位"
                    angle_parts.append("%s 当前 %s（%s）" % (key.upper(), current, note))
                    # 刚从“摆风”文案回来时强制刷一次，保证数字跟着回读值恢复
                    self._sync_angle_bar(key, angle, force_sync or self._angle_value_text(key) == "摆风")
                elif self._angle_value_text(key) == "摆风":
                    # 摆风已停但没有回读值时，不要把“摆风”留在数字上
                    self._set_angle_value(key, "0")
            hint = " · ".join(angle_parts) if angle_parts else "未获取到角度回包（点查询角度）"
            self.angle_view.setText(hint)
            timing = state.get("timing") or {}
            kind = timing.get("kind") or ""
            if kind == "off":
                self.timing_view.setText("已发送：%d 分钟后关机" % int(timing.get("minutes") or 0))
            elif kind == "on":
                self.timing_view.setText("已发送：%d 分钟后开机" % int(timing.get("minutes") or 0))
            else:
                self.timing_view.setText("未设定定时")
            self._update_curve_status()
            logs = state.get("logs") or []
            self.log_view.setText("\n".join(logs[-6:]))
        except Exception as error:
            _log("render", error)

    def _highlight(self, buttons, current):
        for key, button in buttons.items():
            active = key == current
            button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 10))
            button.setTextColor(_color("#FFFFFF" if active else _INK))

    def _render_devices(self, devices):
        from android.view import Gravity
        from android.widget import LinearLayout
        self.device_box.removeAllViews()
        for item in devices[:8]:
            row = LinearLayout(self.context)
            row.setOrientation(LinearLayout.HORIZONTAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            params = LinearLayout.LayoutParams(-1, -2)
            params.setMargins(0, _dp(self.context, 8), 0, 0)
            row.setLayoutParams(params)
            title = item["name"] or item["address"]
            label = "%s\n%s · %d dBm · %d 字节" % (title, item["address"], item["rssi"], item["payload_len"])
            text = self._text(label, 12, _INK)
            text.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.0))
            row.addView(text)
            address = item["address"]
            name = item["name"]
            if item["handshakable"]:
                auto = _load_auto()
                marked = bool(auto and auto.get("address") == str(address).upper())
                star = self._text("★" if marked else "☆", 18, _ACCENT if marked else _MUTED, True)
                star.setGravity(Gravity.CENTER)
                star.setClickable(True)
                star.setPadding(_dp(self.context, 8), _dp(self.context, 4),
                                _dp(self.context, 4), _dp(self.context, 4))
                star.setOnClickListener(_click_class()(
                    lambda addr=address, nm=name: self.on_auto(addr, nm)))
                row.addView(star)
                button = self._text("连接", 12, "#FFFFFF", True)
                button.setGravity(Gravity.CENTER)
                button.setBackground(_rounded(self.context, _ACCENT, 10))
                button.setClickable(True)
                button.setPadding(_dp(self.context, 12), _dp(self.context, 6),
                                  _dp(self.context, 12), _dp(self.context, 6))
                button.setOnClickListener(_click_class()(lambda addr=address: self.on_connect(addr)))
                row.addView(button)
            else:
                row.addView(self._text("广播不完整", 11, _WARN))
            self.device_box.addView(row)
        self.device_hint.setVisibility(8)  # GONE

    # ---------------- 交互
    def on_scan(self):
        _start_scan(self.context)

    def on_disconnect(self):
        _ENGINE.put(("disconnect", None))

    def on_connect(self, address):
        _ENGINE.put(("connect", address))

    def on_auto(self, address, name=""):
        """勾选/取消“下次打开自动连接”，保存到设备 JSON。"""
        auto = _load_auto()
        try:
            if auto and auto.get("address") == str(address).upper():
                _save_auto(None)
                _ENGINE.note("已取消自动连接")
            else:
                _save_auto(address, name)
                _ENGINE.note("下次打开自动连接：%s" % (name or address))
        except Exception as error:
            _log("toggle auto", error)
        self.render()

    def _local(self, key, value):
        """本地乐观更新：按钮/数字立刻跟手，设备回包后仍以状态帧为准。"""
        try:
            _ENGINE.set_local(key, value)
        except Exception as error:
            _log("local state", error)

    def on_power(self):
        state = _ENGINE.snapshot()
        target = not bool(state["power"])
        if not target:
            # 主动关机：正在跑的曲线必须一起取消，否则下一段又会把空调开回来
            try:
                if (_ENGINE.snapshot().get("curve") or {}).get("running"):
                    _ENGINE.stop_curve("已关机，温度曲线已取消")
                    self._update_curve_status()
                    self._draw_curve()
                    _toast(self.context, "已关机，曲线已取消")
            except Exception as error:
                _log("power stop curve", error)
        _ENGINE.request(lambda ac: setattr(ac, "run_status", 1 if target else 0),
                        "开机" if target else "关机")
        self._local("power", target)

    def on_mode(self, name):
        code = MODE_BY_NAME.get(name)
        if code is None:
            return
        _ENGINE.request(lambda ac: setattr(ac, "mode", code), "模式 %s" % MODE_LABELS.get(name, name))
        self._local("mode", name)

    def on_fan(self, name):
        code = WIND_BY_NAME.get(name)
        if code is None:
            return
        _ENGINE.request(lambda ac: setattr(ac, "wind_speed", code), "风速 %s" % WIND_LABELS.get(name, name))
        self._local("fan", name)

    def _send_temp(self, target):
        target = round(float(target) * 2.0) / 2.0
        target = max(16.0, min(30.0, target))

        def mutate(ac):
            ac.temp_set = target
            ac.temp_set2 = target

        _ENGINE.request(mutate, "温度 %.1f" % target)
        self._local("temperature", target)
        try:
            label = "%.1f ℃" % target
            self.temp_set_view.setText(label)
            self.temp_view.setText(label)
        except Exception as error:
            _log("temp view", error)

    def on_temp_delta(self, delta):
        state = _ENGINE.snapshot()
        target = max(16.0, min(30.0, float(state["temperature"]) + float(delta)))
        self._send_temp(target)

    def on_swing_ud(self):
        state = _ENGINE.snapshot()
        target = 0 if state["up_down"] else 1
        lr = 1 if state["left_right"] else 0

        def mutate(ac):
            ac.left_up_down = target
            ac.right_up_down = target
            ac.left_left_right = lr
            ac.right_left_right = lr

        _ENGINE.request(mutate, "上下摆风")
        self._local("up_down", bool(target))

    def on_swing_lr(self):
        state = _ENGINE.snapshot()
        target = 0 if state["left_right"] else 1
        ud = 1 if state["up_down"] else 0

        def mutate(ac):
            ac.left_up_down = ud
            ac.right_up_down = ud
            ac.left_left_right = target
            ac.right_left_right = target

        _ENGINE.request(mutate, "左右摆风")
        self._local("left_right", bool(target))

    def on_feature(self, name):
        """点一个美居功能开关；未连接只提示，不影响主流程。"""
        if (_ENGINE.snapshot().get("connection") or "idle") != "connected":
            _toast(self.context, "未连接设备，先点连接空调")
            return
        ok, label = _send_feature(name)
        if not ok:
            _toast(self.context, label)

    def _send_angle(self, kind, value):
        """滑动条松手：下发固定角度（与 RPC wind_angle 共用 api._fixed_angle）。

        该方向正在摆风时，_fixed_angle 先关摆风再写角度，并把摆风状态本地乐观关掉，
        所以上方“上下/左右摆风”按钮会立刻取消选中，角度卡片回到“固定角度”。
        """
        ok, error = _fixed_angle(kind, value)
        if not ok:
            _toast(self.context, "未连接设备，先点连接空调" if "未连接" in str(error) else str(error))
            return
        _toast(self.context, "%s 固定角度 %d" % (kind.upper(), snap_angle(value)))

    def on_query_angle(self):
        """手动发起角度属性查询（逐个属性发 0xB1；未连接只提示，不动主流程）。"""
        connection = _ENGINE.snapshot().get("connection") or "idle"
        if connection != "connected":
            _ENGINE.note("未连接设备（%s），无法查询角度" % connection)
            _toast(self.context, "未连接设备，先点连接空调")
            return
        self._angle_sync = time.monotonic() + 5.0
        _ENGINE.queue_angle_query()
        _ENGINE.note("已发起角度查询")
        # 数值没变化时界面不会有任何动静，给一条 Toast 让“查询”有可见反馈
        _toast(self.context, "已发起角度查询")

    def on_refresh(self):
        _ENGINE.request(None, "查询")

    def on_timing(self, kind, minutes):
        """设备端定时：kind=off 定时关机 / on 定时开机 / clear 取消，分钟数为相对时间。"""
        minutes = int(minutes or 0)

        def mutate(ac):
            _apply_timing(ac, kind, minutes)

        label = {"off": "%d 分钟后关机" % minutes,
                 "on": "%d 分钟后开机" % minutes}.get(kind, "取消定时")
        _ENGINE.request(mutate, label)

    def on_timing_custom(self, kind):
        """读取自定义分钟输入框，按 kind=off/on 下发设备端定时。"""
        try:
            text = str(self.timing_input.getText().toString() or "").strip()
        except Exception as error:
            _log("timing input", error)
            return
        if not text:
            _toast(self.context, "请输入分钟数")
            return
        try:
            minutes = int(float(text))
        except Exception:
            _toast(self.context, "分钟数不合法")
            return
        if minutes < 1:
            _toast(self.context, "分钟数至少 1")
            return
        if minutes > 1440:
            minutes = 1440
        self.on_timing(kind, minutes)

    # ---------------- 返回键
    def _on_key(self, _view, key_code, event):
        from android.view import KeyEvent
        if int(key_code) != int(KeyEvent.KEYCODE_BACK):
            return False
        if int(event.getAction()) == int(KeyEvent.ACTION_DOWN):
            self.handle_back()
        return True

    def handle_back(self):
        now = time.time()
        if now - self._last_back <= 2.0:
            self.context.finish()
        else:
            self._last_back = now
            _toast(self.context, "再按一次返回退出")

    def dispose(self):
        self._closed = True
        self._curve_cancel_long()
        self._curve_drag_index = None
        self._curve_drag_axis = None
        self._curve_drag_preview = None
        self._curve_disallow(False)
        try:
            self._curve_autosave_now()
        except Exception as error:
            _log("curve flush on dispose", error)
        for attr in ("_curve_tick_proxy", "_curve_scroll_end_proxy", "_curve_autosave_proxy", "_curve_reveal_proxy", "_curve_zoom_scroll_proxy"):
            proxy = getattr(self, attr, None)
            if proxy is not None:
                try:
                    _handler().removeCallbacks(proxy)
                except Exception as error:
                    _log("curve cancel proxy", error)
        for state in getattr(self, "_repeat_states", []):
            cleanup = state.get("cleanup")
            if cleanup is not None:
                try:
                    cleanup()
                except Exception as error:
                    _log("repeat cleanup", error)
        self._repeat_states = []


def _install_back_handler(context, page):
    try:
        root = page.root
        listener = _key_class()(page._on_key)
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(listener)
        root.requestFocus()
    except Exception as error:
        _log("install back handler", error)


_AUTO_CONNECT = {"thread": None}
_AUTO_CONF = {"path": None, "value": None, "loaded": False}


def _config_path():
    """自动连接配置持久化位置：runtime_pip.FILES_DIR/midea_auto.json，取不到退回模块目录。"""
    path = _AUTO_CONF.get("path")
    if path:
        return path
    base = None
    try:
        import runtime_pip
        base = getattr(runtime_pip, "FILES_DIR", None)
    except Exception as error:
        _log("runtime_pip", error)
    if not base:
        base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(str(base), "midea_auto.json")
    _AUTO_CONF["path"] = path
    return path


def _load_auto(force=False):
    """读取“下次打开自动连接”的设备；任何异常只返回 None，不影响主流程。"""
    if _AUTO_CONF["loaded"] and not force:
        return _AUTO_CONF["value"]
    value = None
    try:
        path = _config_path()
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as handle:
                data = json.loads(handle.read() or "{}")
            address = str(data.get("address") or "").strip().upper()
            if address:
                value = {"address": address, "name": str(data.get("name") or "")}
    except Exception as error:
        _log("load auto", error)
    _AUTO_CONF["value"] = value
    _AUTO_CONF["loaded"] = True
    return value


def _save_auto(address, name=""):
    """保存/清除自动连接设备；address 为空表示清除，写盘失败只记日志。"""
    address = str(address or "").strip().upper()
    value = {"address": address, "name": str(name or "")} if address else None
    _AUTO_CONF["value"] = value
    _AUTO_CONF["loaded"] = True
    try:
        with open(_config_path(), "w", encoding="utf-8") as handle:
            handle.write(json.dumps(value or {}, ensure_ascii=False))
    except Exception as error:
        _log("save auto", error)
    return value


def _find_device(devices, address):
    address = str(address or "").upper()
    for item in devices or []:
        if str(item.get("address") or "").upper() == address and item.get("handshakable"):
            return item["address"]
    return None


def _auto_connect(context):
    """打开页面后按已保存配置自动扫描并连接；未配置或失败只记日志，不影响手动操作。"""
    auto = _load_auto()
    if not auto:
        _ENGINE.note("未设置自动连接设备（点设备右侧 ☆）")
        return None
    address = auto["address"]
    thread = _AUTO_CONNECT.get("thread")
    if thread is not None and thread.is_alive():
        return thread

    def worker():
        try:
            for attempt in range(3):
                if _ACTIVE.get("page") is None:
                    return
                found = None
                # 每轮重试先停掉上一轮（可能已被系统降频/退化）的扫描，再重新开始：
                # 实测长时间不停的扫描会越来越慢，空调广播会整段漏掉。
                try:
                    if _ENGINE.ble is not None:
                        _ENGINE.ble.stop_scan()
                except Exception as error:
                    _log("auto stop scan", error)
                time.sleep(0.6)
                deadline = time.time() + 20.0
                while time.time() < deadline:
                    snapshot = _ENGINE.snapshot()
                    if snapshot["connection"] != "idle":
                        return
                    found = _find_device(snapshot["devices"], address)
                    if found is not None:
                        break
                    if not snapshot["scanning"]:
                        if not _start_scan(context):
                            time.sleep(1.0)
                    time.sleep(0.3)
                if found is None:
                    _ENGINE.note("自动连接：没扫到 %s（第 %d 次）" % (address, attempt + 1))
                    continue
                _ENGINE.note("自动连接 %s" % found)
                _ENGINE.put(("connect", found))
                deadline = time.time() + 30.0
                while time.time() < deadline:
                    snapshot = _ENGINE.snapshot()
                    if snapshot["connection"] == "connected":
                        _ENGINE.note("空调已连接")
                        return
                    if _ACTIVE.get("page") is None:
                        return
                    time.sleep(0.3)
                _ENGINE.note("自动连接超时（第 %d 次）" % (attempt + 1))
            _ENGINE.note("自动连接未成功，可手动点连接")
        except Exception as error:
            _log("auto connect", error)

    thread = threading.Thread(target=worker, name="midea-auto", daemon=True)
    _AUTO_CONNECT["thread"] = thread
    thread.start()
    return thread


def _start_scan(context):
    if _ENGINE.snapshot()["connection"] != "idle":
        _ENGINE.note("已连接，扫描会打断当前连接；如需重新扫描请先点“断开”")
        return False
    if _ENGINE.ble is None:
        _ENGINE.attach(context, _refresh_page)
    ok = _ENGINE.ble.start_scan() if _ENGINE.ble is not None else False
    if not ok:
        _ENGINE.note("扫描未能启动，请检查蓝牙开关与权限")
    return ok


def _refresh_page():
    page = _ACTIVE.get("page")
    if page is not None:
        page.render()


# ============================================================ 对外入口

def _apply_task_label(context, label="空调"):
    """把最近任务卡片标题固定成页面名（默认“空调”）。

    FeedbackActivity.onCreate 先按已固定的桌面图标反查标签，而旧的“制热27℃/制冷26℃”
    动作图标目标仍是 FeedbackActivity + python_module=midea_ui，也在匹配范围里，
    任务卡就被挂成动作名。这里建完页面直接覆盖标题，不必重编 APK。
    """
    try:
        from android.app import ActivityManager
        context.setTaskDescription(ActivityManager.TaskDescription(str(label)))
    except Exception as error:
        _log("task label", error)


def _apply_orientation(context):
    """把空调页锁定为竖屏（系统开了自动旋转也不跟随）。

    纯 Python 侧调 Activity.setRequestedOrientation，不需要改 Manifest、不重编 APK；
    只作用于本模块自己的 FeedbackActivity 实例，不影响设置页/输入法；失败只记日志。
    """
    try:
        from android.content.pm import ActivityInfo
        context.setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_PORTRAIT)
    except Exception as error:
        _log("orientation", error)


def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，扫描/握手全在后台。"""
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _install_back_handler(context, page)
    _ENGINE.start()
    _ENGINE.attach(context, _refresh_page)
    page.render()
    _apply_task_label(context)   # 旧桌面动作图标会把最近任务标题顶成“制热27℃”，这里改回页面名
    _apply_orientation(context)  # 空调页固定竖屏，不跟随系统自动旋转
    _auto_connect(context)   # 打开即按已配置设备自动扫描并连接（未配置则只提示）
    return page.root


def release_page(context=None):
    """FeedbackActivity.onDestroy 回调：只释放自己那个页面。

    热更新后旧 Activity 的 onDestroy 会晚于新页面 build_view 到达，
    无条件 pop 会把新页面的注册项删掉（RPC 侧误判“页面未打开”），
    所以先比对 context，不是自己的页面就不动。
    """
    page = _ACTIVE.get("page")
    if page is None:
        return
    if context is not None:
        try:
            if page.context is not context and not bool(context.equals(page.context)):
                return
        except Exception:
            return
    _ACTIVE.pop("page", None)
    page.dispose()


def close_page():
    page = _ACTIVE.get("page")
    if page is None:
        return json.dumps({"ok": False})
    page.dispose()
    _post(page.context.finish)
    return json.dumps({"ok": True})


def init(files_dir=None):
    return True


def on_activity_result(context, request_code, result_code, data):
    """权限回调：授权后自动重试扫描。"""
    try:
        if int(request_code) != 0x4D42:
            return None
        _ENGINE.attach(context, _refresh_page)
        if _ENGINE.ble is not None and not _ENGINE.ble.missing_permissions():
            if _ENGINE.ble.start_scan():
                _ENGINE.note("权限已授予，继续扫描")
    except Exception as error:
        _log("on_activity_result", error)
    return None


def _rpc(payload):
    return json.dumps(payload, ensure_ascii=False)


def state():
    return _rpc(_ENGINE.snapshot())


def get_auto():
    """RPC：读取“下次打开自动连接”的设备配置。"""
    try:
        return _rpc({"ok": True, "auto": _load_auto(force=True), "path": _config_path()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def set_auto(address, name=""):
    """RPC：设置自动连接设备（保存到设备 JSON）。"""
    try:
        return _rpc({"ok": True, "auto": _save_auto(address, name), "path": _config_path()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def clear_auto():
    """RPC：清除自动连接设备。"""
    try:
        return _rpc({"ok": True, "auto": _save_auto(None)})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def scan(timeout=6.0):
    """RPC：扫描指定秒数，返回设备列表。"""
    try:
        context = _ACTIVE["page"].context if "page" in _ACTIVE else None
        if context is None:
            return _rpc({"ok": False, "error": "页面未打开，先调用 open_midea"})
        _ENGINE.attach(context, _refresh_page)
        if not _start_scan(context):
            return _rpc({"ok": False, "error": _ENGINE.snapshot().get("error")})
        deadline = time.time() + float(timeout or 6.0)
        while time.time() < deadline:
            time.sleep(0.2)
        devices = _ENGINE.snapshot()["devices"]
        return _rpc({"ok": True, "devices": devices})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def connect(address, wait=20.0):
    """RPC：连接指定 MAC 并等握手完成，返回最终状态。"""
    try:
        _ENGINE.put(("connect", address))
        deadline = time.time() + float(wait or 20.0)
        while time.time() < deadline:
            time.sleep(0.3)
            snapshot = _ENGINE.snapshot()
            if snapshot["connection"] == "connected":
                time.sleep(1.5)
                snapshot = _ENGINE.snapshot()
                return _rpc({"ok": True, "state": snapshot})
            if snapshot["connection"] == "idle" and snapshot["error"]:
                return _rpc({"ok": False, "error": snapshot["error"]})
        return _rpc({"ok": False, "error": "超时未连接", "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def disconnect():
    _ENGINE.put(("disconnect", None))
    return _rpc({"ok": True})


def refresh(wait=10.0):
    """RPC：主动查询一次，等设备回包后返回状态。"""
    _ENGINE.request(None, "查询")
    deadline = time.time() + float(wait or 10.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        logs = snapshot.get("logs") or []
        if logs and ("操作完成" in logs[-1] or "错误" in logs[-1]):
            return _rpc({"ok": "操作完成" in logs[-1], "state": snapshot})
    return _rpc({"ok": False, "error": "等待超时", "state": _ENGINE.snapshot()})


def power(on=True, wait=15.0):
    target = 1 if on else 0
    _ENGINE.request(lambda ac: setattr(ac, "run_status", target), "开机" if target else "关机")
    return _wait_state(wait)


def mode(name, wait=15.0):
    code = MODE_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "未知模式: %s" % name})
    _ENGINE.request(lambda ac: setattr(ac, "mode", code), "模式 %s" % name)
    return _wait_state(wait)


def temperature(value, wait=15.0):
    target = max(16.0, min(30.0, float(value)))

    def mutate(ac):
        ac.temp_set = target
        ac.temp_set2 = target

    _ENGINE.request(mutate, "温度 %.1f" % target)
    return _wait_state(wait)


def fan(name, wait=15.0):
    code = WIND_BY_NAME.get(str(name))
    if code is None:
        return _rpc({"ok": False, "error": "未知风速: %s" % name})
    _ENGINE.request(lambda ac: setattr(ac, "wind_speed", code), "风速 %s" % name)
    return _wait_state(wait)


def swing(up_down=None, left_right=None, wait=15.0):
    snapshot = _ENGINE.snapshot()
    ud = 1 if (snapshot["up_down"] if up_down is None else bool(up_down)) else 0
    lr = 1 if (snapshot["left_right"] if left_right is None else bool(left_right)) else 0

    def mutate(ac):
        ac.left_up_down = ud
        ac.right_up_down = ud
        ac.left_left_right = lr
        ac.right_left_right = lr

    _ENGINE.request(mutate, "摆风 ud=%d lr=%d" % (ud, lr))
    return _wait_state(wait)


def _fixed_angle(kind, value):
    """下发固定角度（UI 滑动条与 RPC wind_angle 共用）。返回 (ok, error)。

    该方向正在摆风时，先发 0x40 控制帧关摆风，并把摆风状态本地乐观关掉（按钮立刻
    取消选中），等 op 清空（0x40 回包）后再发 0xB0 角度帧，避免设备把刚写的角度归零。
    0xB0 属性帧设备不回包（只蜂鸣），所以角度帧只写一帧不重传，再用 0xB1 刷回读。
    """
    kind = str(kind or "").lower()
    if kind not in ("ud", "lr"):
        return False, "未知方向: %s" % kind
    snapshot = _ENGINE.snapshot()
    if (snapshot.get("connection") or "idle") != "connected":
        return False, "未连接设备"
    value = snap_angle(value)
    prop = (0x09, 0x00) if kind == "ud" else (0x0A, 0x00)

    def send():
        _ENGINE.request(None, "固定风向 %s %d" % (kind.upper(), value),
                        lambda order: build_angle_payload(kind, value, order),
                        fire_and_forget=True, query_props=[prop])

    swinging = bool(snapshot.get("up_down") if kind == "ud" else snapshot.get("left_right"))
    if not swinging:
        send()
        return True, ""

    def stop_swing(ac):
        if kind == "ud":
            ac.left_up_down = 0
            ac.right_up_down = 0
        else:
            ac.left_left_right = 0
            ac.right_left_right = 0

    _ENGINE.request(stop_swing, "固定角度：关闭 %s 摆风" % kind.upper())
    try:
        _ENGINE.set_local("up_down" if kind == "ud" else "left_right", False)
    except Exception as error:
        _log("swing local", error)

    def later():
        """等关摆风的 0x40 回包（op 清空）后再写角度，最多等 8 秒。"""
        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                with _ENGINE.lock:
                    if _ENGINE.op is None:
                        break
            except Exception:
                break
            time.sleep(0.15)
        send()

    threading.Thread(target=later, name="midea-angle", daemon=True).start()
    return True, ""


def wind_angle(kind="ud", value=None, wait=15.0):
    """RPC：下发固定风向角度。kind=ud/lr，value 吸附到 1/25/50/75/100 五档。

    该方向正摆风时先关摆风再写角度（与 UI 滑动条同一入口 _fixed_angle），
    0xB0 属性帧设备不回包（只蜂鸣），所以发一帧不重传，再用 0xB1 查回读值确认。
    """
    kind = str(kind or "ud").lower()
    if value is None:
        return _rpc({"ok": False, "error": "必须给角度值 value"})
    ok, error = _fixed_angle(kind, value)
    if not ok:
        return _rpc({"ok": False, "error": error})
    value = snap_angle(value)
    deadline = time.time() + float(wait or 15.0)
    while time.time() < deadline:
        time.sleep(0.3)
        angle = _ENGINE.snapshot().get("angle_" + kind) or {}
        if angle.get("cur") is not None and int(angle["cur"]) == value:
            return _rpc({"ok": True, "angle": value, "state": _ENGINE.snapshot()})
    return _rpc({"ok": False, "error": "下发后没读到角度回包", "angle": value,
                 "state": _ENGINE.snapshot()})

def query_angle(wait=8.0):
    """RPC：主动查询固定风向角度（逐个属性发 0xB1：0x79/0x7A/0x09/0x0A）。"""
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "未连接设备", "state": snapshot})
    _ENGINE.queue_angle_query()
    page = _ACTIVE.get("page")
    if page is not None:
        page._angle_sync = time.monotonic() + 5.0
    deadline = time.time() + float(wait or 6.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        for key in ("ud", "lr"):
            angle = snapshot.get("angle_" + key) or {}
            if angle.get("up") is not None or angle.get("cur") is not None:
                return _rpc({"ok": True, "state": snapshot})
    return _rpc({"ok": False, "error": "等待角度回包超时", "state": _ENGINE.snapshot()})


def screen_led(wait=12.0):
    """RPC：切换空调屏显（LED）开关。

    协议只提供“切换”指令（0x41 C1 …，见 ac.build_screen_toggle），没有绝对值写入，
    所以发一帧后立刻查询一次 0xC0，用回读的 screen 值（0x07 = 熄屏，其余 = 亮屏）判断结果。
    """
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") != "connected":
        return _rpc({"ok": False, "error": "未连接设备", "state": snapshot})
    before = snapshot.get("screen")
    try:
        payload = build_screen_toggle(_ENGINE._next_order(), bool(snapshot.get("buzzer", True)))
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})
    if not _ENGINE.send_raw(payload):
        return _rpc({"ok": False, "error": "写入失败（链路不可用）", "state": _ENGINE.snapshot()})
    time.sleep(0.5)
    _ENGINE.request(None, "查询屏显")
    deadline = time.time() + float(wait or 12.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snap = _ENGINE.snapshot()
        logs = snap.get("logs") or []
        if logs and ("操作完成" in logs[-1] or "错误" in logs[-1]):
            value = snap.get("screen")
            return _rpc({"ok": value is not None, "before": before, "screen": value,
                         "screen_on": None if value is None else int(value) != 7, "state": snap})
    return _rpc({"ok": False, "error": "等待回包超时",
                 "screen": _ENGINE.snapshot().get("screen"), "state": _ENGINE.snapshot()})



def _send_feature(name, on=None):
    """下发一个美居功能开关；返回 (ok, 标签)。

    - 属性类（防直吹 0x42、无风感 0x18、自清洁 0x39、自动防直吹 0x26/02、
      防过冷 0x49）走 0xB0 单属性帧；
    - 其余走 0x40 控制帧（舒睡/强劲/省电/节能/电辅热/自然风/蜂鸣）。
    on 为 None 时按当前状态取反。
    """
    name = str(name or "")
    label = FEATURE_LABELS.get(name, name)
    if name in PROP_FEATURES:
        ident, sub = PROP_FEATURES[name]
        key = "%02X/%02X" % (ident, sub)
        current = (_ENGINE.snapshot().get("props") or {}).get(key)
        if name == "against_cool":
            # 实测 0x42 只接受 1/2（写 0、3 设备直接忽略）；1 和 2 对应哪一档还没定论，
            # 所以 on 传 1/2 就原样下发，不传则在两档之间切换，界面显示回读值。
            value = (2 if int(current or 0) == 1 else 1) if on is None else int(on)
            if value not in (1, 2):
                return False, "防直吹只支持 1/2 两档"
            label = "防直吹=%d" % value
        else:
            value = (0 if int(current or 0) else 1) if on is None else (1 if on else 0)
            label = "%s %s" % (label, "开" if value else "关")
        _ENGINE.request(None, label,
                        lambda order, i=ident, s=sub, v=value: build_prop_payload(i, s, v, order),
                        fire_and_forget=True, query_props=[(ident, sub)])
        # 属性帧不回包，先本地乐观翻转，按钮立刻跟手；0xB1 回读到了再以设备值为准。
        try:
            props = dict(_ENGINE.snapshot().get("props") or {})
            props[key] = int(value)
            _ENGINE.set_local("props", props)
        except Exception as error:
            _log("feature local", error)
        return True, label
    field = FRAME_FEATURES.get(name)
    if field is None:
        return False, "未知功能: %s" % name
    with _ENGINE.lock:
        current = int(getattr(_ENGINE.ac, field) or 0)
    if on is None:
        target = 0 if current else 1
    else:
        target = 1 if on else 0

    def mutate(ac):
        setattr(ac, field, target)

    _ENGINE.request(mutate, "%s %s" % (label, "开" if target else "关"))
    try:
        _ENGINE.set_local(name, bool(target))
    except Exception as error:
        _log("feature local", error)
    return True, label


def feature(name, on=None, wait=0.0):
    """RPC：美居功能开关。name 见 FEATURE_LABELS，on 省略则取反。

    wait>0 时等设备回包再返回；默认 0 直接返回（属性帧设备不一定回包）。
    """
    try:
        ok, label = _send_feature(name, on)
        if not ok:
            return _rpc({"ok": False, "error": label})
        if float(wait or 0) > 0:
            return _wait_state(wait)
        return _rpc({"ok": True, "action": label, "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def timing(kind, minutes=0, wait=15.0):
    """RPC：设备端定时。kind=off/on/clear，minutes 为“N 分钟后”。"""
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    if kind not in ("off", "on", "clear"):
        return _rpc({"ok": False, "error": "未知定时类型: %s" % kind})
    if kind != "clear" and minutes <= 0:
        return _rpc({"ok": False, "error": "分钟数必须大于 0"})

    def mutate(ac):
        _apply_timing(ac, kind, minutes)

    label = {"off": "%d 分钟后关机" % minutes,
             "on": "%d 分钟后开机" % minutes}.get(kind, "取消定时")
    _ENGINE.request(mutate, label)
    return _wait_state(wait)


def curve_start(t="", wait=0.0):
    """RPC：启动温度曲线。t 形如 '2701 2501 2608'（每 4 位：2 位温度/88/77 + 2 位分钟）。"""
    try:
        if isinstance(t, (list, tuple)):
            segments = [[int(item[0]), int(item[1])] for item in t]
            error = ""
        else:
            segments, error = parse_curve_text(t)
        if not segments:
            return _rpc({"ok": False, "error": error or "曲线为空"})
        if not _ENGINE.start_curve(segments):
            snapshot = _ENGINE.snapshot()
            return _rpc({"ok": False, "error": snapshot.get("error") or "启动失败",
                         "state": snapshot})
        if float(wait or 0) > 0:
            time.sleep(float(wait))
        return _rpc({"ok": True, "segments": segments, "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def curve_stop():
    """RPC：停止温度曲线。"""
    try:
        active = _ENGINE.stop_curve("已停止温度曲线")
        return _rpc({"ok": True, "stopped": bool(active), "state": _ENGINE.snapshot()})
    except Exception as error:
        return _rpc({"ok": False, "error": "%s: %s" % (type(error).__name__, error)})


def curve_watchdog():
    """task_manager 每 10 分钟调用：同步运行中曲线；进程重启/断线时自动恢复。

    未开启曲线时由自身清理任务，不产生常驻负担；所有异常只降级。
    """
    try:
        state = _ENGINE.load_curve_run()
        if not state:
            _ENGINE.sync_curve_task(False)
            return "idle"
        started_at = float(state.get("started_at") or 0.0)
        total_seconds = sum(int(item[1]) for item in (state.get("segments") or [])) * 60.0
        if time.time() - started_at >= total_seconds:
            _ENGINE.clear_curve_run()
            _ENGINE.stop_curve("曲线已结束")
            return "finished"
        snapshot = _ENGINE.snapshot()
        if (snapshot.get("curve") or {}).get("running"):
            _ENGINE.save_curve_run()
            return "synced"
        context = None
        page = _ACTIVE.get("page")
        if page is not None:
            context = page.context
        if context is None:
            try:
                from android.app import ActivityThread
                context = ActivityThread.currentApplication()
            except Exception as error:
                _log("watchdog context", error)
        if context is None:
            return "no_context"
        _ENGINE.start()
        _ENGINE.attach(context, _refresh_page)
        error = _shortcut_connect(context)
        if error:
            _ENGINE.note("曲线同步：连接失败 %s" % error)
            return "connect_failed: %s" % error
        snapshot = _ENGINE.snapshot()
        if (snapshot.get("curve") or {}).get("running"):
            _ENGINE.save_curve_run()
            return "synced"
        if time.time() - started_at >= total_seconds:
            _ENGINE.clear_curve_run()
            _ENGINE.stop_curve("曲线已结束")
            return "finished"
        if _ENGINE.resume_curve(state):
            _ENGINE.note("曲线 watchdog 已恢复运行")
            return "resumed"
        return "resume_failed"
    except Exception as error:
        _log("curve watchdog", error)
        return "error: %s" % error


def _wait_state(wait):
    """等到引擎记录“操作完成/错误”，最多 wait 秒。"""
    deadline = time.time() + float(wait or 15.0)
    while time.time() < deadline:
        time.sleep(0.3)
        snapshot = _ENGINE.snapshot()
        if snapshot["connection"] != "connected":
            return _rpc({"ok": False, "state": snapshot})
        logs = snapshot.get("logs") or []
        if logs and "操作完成" in logs[-1]:
            return _rpc({"ok": True, "state": snapshot})
        if logs and "错误" in logs[-1]:
            return _rpc({"ok": False, "error": logs[-1], "state": snapshot})
    return _rpc({"ok": False, "error": "等待超时", "state": _ENGINE.snapshot()})


# ============================================================ 桌面动作快捷方式

_SHORTCUT_MODES = {"heat": ("制热", MODE_HEAT), "cool": ("制冷", MODE_COOL)}


def shortcut_templates():
    """桌面图标模板（约定式依赖注入）：图标管理新建页读取并自动填写配置。

    空调业务参数集中在这里维护，shortcut_ui 不硬编码空调动作；新增常用温度/模式只需加一项。
    """
    return [
        {"key": "midea_off", "label": "空调关机", "icon_text": "关",
         "bg": "#6B7280", "fg": "#FFFFFF",
         "module": "midea_ui", "func": "run_shortcut_action",
         "args": {"action": "off"}},
        {"key": "midea_cool_26", "label": "制冷26℃", "icon_text": "26",
         "bg": "#1A73E8", "fg": "#FFFFFF",
         "module": "midea_ui", "func": "run_shortcut_action",
         "args": {"action": "cool", "temp": 26}},
        {"key": "midea_heat_27", "label": "制热27℃", "icon_text": "27",
         "bg": "#DC2626", "fg": "#FFFFFF",
         "module": "midea_ui", "func": "run_shortcut_action",
         "args": {"action": "heat", "temp": 27}},
        {"key": "midea_cool_24", "label": "制冷24℃", "icon_text": "24",
         "bg": "#1A73E8", "fg": "#FFFFFF",
         "module": "midea_ui", "func": "run_shortcut_action",
         "args": {"action": "cool", "temp": 24}},
        {"key": "midea_heat_20", "label": "制热20℃", "icon_text": "20",
         "bg": "#DC2626", "fg": "#FFFFFF",
         "module": "midea_ui", "func": "run_shortcut_action",
         "args": {"action": "heat", "temp": 20}},
    ]


def _shortcut_target(args):
    """把快捷方式参数翻译成一次控制帧的 mutate；未知动作返回 (None, "")。"""
    action = str(args.get("action") or "").lower()
    if action == "off":
        return (lambda ac: setattr(ac, "run_status", 0)), "关机"
    if action not in _SHORTCUT_MODES:
        return None, ""
    label, mode = _SHORTCUT_MODES[action]
    temp = max(16.0, min(30.0, float(args.get("temp") or 26.0)))
    elec = 1 if args.get("elec_heat") else 0

    def mutate(ac):
        ac.run_status = 1
        ac.mode = mode
        ac.temp_set = temp
        ac.temp_set2 = temp
        ac.elec_heat = elec

    detail = "%s %.1f%s" % (label, temp, " + 电辅热" if elec else "")
    return mutate, detail


def _shortcut_connect(context, wait_scan=20.0, wait_connect=25.0):
    """无页面时的连接流程：已连接直接复用，否则扫描→连接→等握手。返回错误文本。"""
    if _ENGINE.snapshot().get("connection") == "connected":
        return ""
    auto = _load_auto() or {}
    address = str(auto.get("address") or "").strip().upper()
    if not address:
        return "未配置自动连接空调（先打开空调页并点设备右侧 ☆）"
    _ENGINE.attach(context, _refresh_page)
    if _ENGINE.ble is None:
        return "蓝牙不可用"
    try:
        _ENGINE.ble.start_scan()
    except Exception as error:
        return "扫描启动失败: %s: %s" % (type(error).__name__, error)
    found = False
    deadline = time.time() + float(wait_scan)
    while time.time() < deadline:
        time.sleep(0.4)
        snapshot = _ENGINE.snapshot()
        if snapshot.get("connection") != "idle":
            break
        if _find_device(snapshot.get("devices") or [], address):
            found = True
            break
    snapshot = _ENGINE.snapshot()
    if snapshot.get("connection") == "idle":
        if not found:
            try:
                _ENGINE.ble.stop_scan()
            except Exception:
                pass
            return "扫描 %.0f 秒未发现 %s" % (float(wait_scan), address)
        _ENGINE.put(("connect", address))
    if _ENGINE.snapshot().get("connection") != "connected":
        deadline = time.time() + float(wait_connect)
        while time.time() < deadline:
            time.sleep(0.3)
            snapshot = _ENGINE.snapshot()
            if snapshot.get("connection") == "connected":
                break
            if snapshot.get("connection") == "idle" and snapshot.get("error"):
                return str(snapshot.get("error"))
    if _ENGINE.snapshot().get("connection") != "connected":
        return "连接空调超时"
    time.sleep(1.0)
    return ""


def run_shortcut_action(context, args_json="{}"):
    """桌面动作图标入口：ShortcutActionActivity 调用，签名 func(appContext, argsJson)。

    动作：heat=制热（可选电辅热）、cool=制冷、off=关机，均按一次控制帧下发。
    Toast 文案由 Python 自己弹：成功明确到“制热27度”，失败把错误原文一起显示。
    返回值以 "error" 开头时 Kotlin 侧会再记一条“执行失败：<原文>”，保证异常可见。
    边缘功能：任何异常都只返回错误文本，不影响 MQTT/HTTP 主流程。
    """
    message = "快捷动作"
    done = threading.Event()

    def announce(text):
        """动作收尾：先放行慢提示线程，再弹唯一的一条结果 Toast。"""
        done.set()
        _toast(context, text)

    try:
        args = json.loads(args_json or "{}")
        if not isinstance(args, dict):
            args = {}
        action = str(args.get("action") or "").lower()
        message = _shortcut_message(action, args)
        mutate, detail = _shortcut_target(args)
        if mutate is None:
            announce("未知动作: %s" % action)
            return "error\n未知动作: %s" % action
        # 后台应用的 Toast 有系统限流（一个时间窗只放行一条），所以正常只弹最终结果；
        # 连接/回包超过 8 秒才补一条“连接中”，避免吃掉结果吐司的名额。
        threading.Thread(target=_slow_toast, args=(context, done, "%s 连接中…" % message),
                         name="midea-slow-toast", daemon=True).start()
        _ENGINE.start()
        _ENGINE.attach(context, _refresh_page)
        error = _shortcut_connect(context)
        if error:
            _ENGINE.note("快捷动作失败: %s" % error)
            announce("%s 失败：%s" % (message, error))
            return "error\n%s 失败：%s" % (message, error)
        _ENGINE.request(mutate, "快捷: %s" % detail)
        payload = json.loads(_wait_state(15.0))
        if payload.get("ok"):
            announce(message)
            return "ok %s" % message
        reason = payload.get("error") or "等待回包超时"
        announce("%s 失败：%s" % (message, reason))
        return "error\n%s 失败：%s" % (message, reason)
    except Exception as error:
        announce("%s 失败：%s: %s" % (message, type(error).__name__, error))
        return "error\n%s 失败：%s: %s" % (message, type(error).__name__, error)


def _slow_toast(context, done, text, delay=8.0):
    """动作完成前超时才提示一次，正常路径不占用 Toast 限流名额。"""
    try:
        if not done.wait(float(delay)):
            _toast(context, text)
    except Exception as error:
        _log("slow toast", error)


def shortcut_open(application_context, args="{}"):
    """桌面图标目标：拉起 FeedbackActivity 的空调页面（通用 UI 宿主）。"""
    try:
        label = "空调"
        try:
            payload = json.loads(args) if isinstance(args, str) else (args or {})
            if isinstance(payload, dict) and str(payload.get("label") or "").strip():
                label = str(payload.get("label")).strip()
        except Exception:
            pass
        from android.content import Intent
        from android.net import Uri
        from java import jclass

        host = jclass("com.kingzcheung.xime.ui.feedback.FeedbackActivity")
        intent = Intent(application_context, host)
        intent.setData(Uri.parse("xime://feature/midea_ui"))
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.putExtra("python_module", "midea_ui")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


def _shortcut_message(action, args):
    """Toast 用的动作描述：制热27度 / 制冷26度 / 空调已关闭。"""
    if action == "off":
        return "空调已关闭"
    temp = int(round(float(args.get("temp") or 26)))
    if action == "heat":
        return "制热%d度" % temp
    return "制冷%d度" % temp


def open_midea(wait=8.0):
    """RPC：打开空调页面；页面未开时自动启动宿主 Activity。"""
    page = _ACTIVE.get("page")
    if page is not None:
        return _rpc({"ok": True, "launched": False})
    if not _launch_host("midea_ui"):
        return _rpc({"ok": False, "error": "launch_failed"})

    def waiter():
        deadline = time.time() + float(wait or 8.0)
        while time.time() < deadline:
            time.sleep(0.2)
            if _ACTIVE.get("page") is not None:
                return

    threading.Thread(target=waiter, daemon=True).start()
    return _rpc({"ok": True, "launched": True})


def _launch_host(module="midea_ui"):
    """用 Application context 启动 Python 页面宿主，不依赖 Kotlin 侧新增 RPC。"""
    try:
        from android.app import ActivityThread
        from android.content import Intent
        from java import jclass

        application = ActivityThread.currentApplication()
        if application is None:
            return False
        host = jclass("com.kingzcheung.xime.ui.feedback.FeedbackActivity")
        intent = Intent(application, host)
        intent.addFlags(0x10000000)  # FLAG_ACTIVITY_NEW_TASK
        intent.putExtra("python_module", module)
        application.startActivity(intent)
        return True
    except Exception as error:
        _log("launch host", error)
        return False
