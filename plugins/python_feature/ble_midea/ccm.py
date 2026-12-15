# @pkg 模块：AES-128-CCM 封装（L=7、tag=8）
from .aes import _aes_encrypt_block, _aes_expand  # @pkg
from .base import hmac, secrets  # @pkg
# @pkg 分隔线（组装时整行剔除）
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


