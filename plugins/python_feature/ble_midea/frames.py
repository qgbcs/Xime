# @pkg 模块：三层帧编解码（conn/security/biz）与握手状态机
from .base import secrets  # @pkg
from .ccm import cipher_msg, decipher_msg  # @pkg
from .kdf import derive_root_key  # @pkg
# @pkg 分隔线（组装时整行剔除）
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


