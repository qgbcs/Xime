#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""百度输入法 files/ 词库解析器（com.baidu.input 13.3.23.30）

用法:
    python3 baidu.py <files_dir>            # 解析目录下全部词库文件并打印摘要
    python3 baidu.py <files_dir> --json out.json
    python3 baidu.py <files_dir> --only sylian.bin

设计:
    * 同一类结构 -> 统一容器函数:
        parse_paged_cell      分页 cell 存储（usr3*/phrase3/xhy2/kwd/...）
        parse_biptemoj        "biptemoj" 词表容器（.kwd/.idm）
        parse_hw7_package     hw7 打包资源（TOC）
        parse_char_table      排序字符表（fanti3/blind_assistance/wb*）
        parse_utf16_text      UTF-16 文本配置
        parse_utf8_text       UTF-8/JSON 文本配置
        parse_encrypted       高熵（压缩/加密）词表
        parse_generic         兜底
    * 独立结构 -> 以文件名命名的函数，如 parse_cz5_bin() / parse_llr1_bin()
"""
import argparse
import hashlib
import json
import math
import os
import re
import struct
import sys

# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------

def _u32(data, off=0, n=1):
    try:
        fmt = "<%dI" % n
        vals = struct.unpack_from(fmt, data, off)
        return vals[0] if n == 1 else vals
    except Exception:
        return None


def md5_of(data):
    return hashlib.md5(data).hexdigest()


def ascii_strings(data, minlen=4, limit=10):
    out = []
    for m in re.finditer(rb"[\x20-\x7e]{%d,}" % minlen, data):
        s = m.group().decode("latin1")
        out.append(s[:60])
        if len(out) >= limit:
            break
    return out


COMMON_CHARS = set(
    "的一是不了在人有我他这为之大来以个中上们到说国和地也子时道出而要于就下得可你年生自会那后能"
    "对着事其里所去行过家十用发天如然作方成者多日都三小军二无同么经法当起与好看学进种将还分此"
    "心前面又定见只主没公从很给最呢吗吧啊哦嗯她它们作为因为所以但是而且如果就是可以没有问题现在"
    "知道觉得应该什么怎么为什么东西时候地方事情工作生活学习手机电脑网络软件")


def utf16_strings(data, minlen=2, limit=20, step=2, require_common=False):
    """扫描 UTF-16LE 可读串（汉字/ASCII/全角标点）

    require_common=True 时只保留“像真实文本”的串（含高频汉字或标点），
    用于二进制容器里过滤随机字节被误读成的生僻字。
    """
    out = []
    i = 0
    n = len(data)
    while i < n - 1 and len(out) < limit:
        cp = data[i] | (data[i + 1] << 8)
        if _u16_readable(cp):
            chars = []
            j = i
            while j < n - 1:
                c = data[j] | (data[j + 1] << 8)
                if not _u16_readable(c):
                    break
                chars.append(chr(c))
                j += 2
            if len(chars) >= minlen:
                s = "".join(chars)
                if require_common:
                    if any(ch in COMMON_CHARS for ch in s) or \
                       any(ch in "，。！？、；：…" for ch in s):
                        out.append(s[:40])
                else:
                    out.append(s[:40])
            i = j
        else:
            i += step
    return out


def _u16_readable(cp):
    return (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF) or \
           (0x20 <= cp <= 0x7E) or (0xFF00 <= cp <= 0xFFEF)


def entropy(data, limit=65536):
    chunk = data[:limit]
    if not chunk:
        return 0.0
    freq = {}
    for b in chunk:
        freq[b] = freq.get(b, 0) + 1
    n = float(len(chunk))
    return -sum((c / n) * math.log(c / n, 2) for c in freq.values())


def is_high_entropy(data):
    # 正常 UTF-16/文本 < 6；压缩/加密 ~7.9
    return entropy(data) > 7.2


def _base(path, name, data):
    return {
        "file": name,
        "size": len(data),
        "md5": md5_of(data),
        "status": "ok",
    }


# --------------------------------------------------------------------------
# 公共容器：分页 cell 存储
# --------------------------------------------------------------------------
def parse_paged_cell(data, name=""):
    """旧版 flags=0x01000000 / 新版 0x02000000，32B 文件头 + 32B 页0头。"""
    info = _base(None, name, data)
    hdr = _u32(data, 0, 8) or ()
    info["format"] = "paged_cell_store"
    if len(hdr) >= 6:
        info.update({
            "page_size": hdr[0],
            "flags": "0x%08X" % hdr[1],
            "used_bytes": hdr[2],
            "file_size": hdr[3],
            "file_size2": hdr[4],
            "page_half": hdr[5],
        })
    if len(data) >= 0x40:
        tag = data[0x20:0x30].split(b"\x00")[0].decode("latin1", "ignore")
        info["tag"] = tag
        info["mtime"] = _u32(data, 0x30, 3)
    j = data.find(b"biptemoj")
    if j >= 0 and j + 20 <= len(data):
        info["biptemoj_offset"] = j
        info["dict_id"] = _u32(data, j + 16)
    info["ascii_samples"] = ascii_strings(data[:0x200], 5, 6)
    info["utf16_samples"] = utf16_strings(data[0x40:], 2, 8, require_common=True)
    info["note"] = "页0=元信息页(名称/mtime)，后续页存 cell；空库时数据页接近全 0"
    return info


# --------------------------------------------------------------------------
# 公共容器：biptemoj 词表（.kwd / idm）
# --------------------------------------------------------------------------
DICT_ID_NAMES = {
    1001: "基础表情",
    1005: "快捷输入",
    1009: "颜文字",
    1010: "二次元",
    1012: "语音表情",
    1013: "语音颜文字",
    10001: "id 映射表",
}


def _biptemoj_records(data, max_records=200):
    """记录: [u16 n][u16 flags][u16 emoji_id][UTF-16 文本][u16 0xE001]"""
    recs = []
    i = 0
    n = len(data)
    while i < n - 8 and len(recs) < max_records:
        if data[i] == 0x01 and data[i + 1] == 0xE0:
            j = i
            chars = []
            while j - 2 >= 0:
                c = data[j - 2] | (data[j - 1] << 8)
                if not _u16_readable(c):
                    break
                chars.append(chr(c))
                j -= 2
            chars.reverse()
            if chars:
                head = j - 6
                rn = _u32(data, head) if head >= 0 else None
                recs.append({
                    "offset": head,
                    "n": (rn & 0xFFFF) if rn else None,
                    "flags": (rn >> 16) if rn else None,
                    "emoji_id": _u16(data, head + 4) if head >= 0 else None,
                    "text": "".join(chars)[:40],
                })
                i += 2
                continue
        i += 2
    return recs


def _u16(data, off):
    try:
        return struct.unpack_from("<H", data, off)[0]
    except Exception:
        return None


def parse_biptemoj(data, name=""):
    info = _base(None, name, data)
    info["format"] = "biptemoj_container"
    magic = data[:8].decode("latin1", "ignore")
    info["magic"] = magic
    info["hash"] = "0x%08X" % (_u32(data, 12) or 0)
    did = _u32(data, 16)
    info["dict_id"] = did
    info["dict_name"] = DICT_ID_NAMES.get(did, "未知")
    info["records"] = _biptemoj_records(data)[:10]
    return info


# --------------------------------------------------------------------------
# 公共容器：hw7 打包（TOC）
# --------------------------------------------------------------------------
def parse_hw7_package(data, name=""):
    info = _base(None, name, data)
    info["format"] = "packed_archive_hw7"
    hdr = _u32(data, 0, 5) or ()
    info["header"] = list(hdr)
    toc = []
    for m in re.finditer(rb"([a-z0-9_\-]+) (\d+) (\d+)", data[:4096]):
        toc.append({"name": m.group(1).decode(), "offset": int(m.group(2)),
                    "size": int(m.group(3))})
    info["sections"] = toc
    info["section_count"] = len(toc)
    return info


# --------------------------------------------------------------------------
# 公共容器：排序字符表（简繁/五笔/盲打）
# --------------------------------------------------------------------------
def parse_char_table(data, name="", count_idx=4, size_idx=5):
    info = _base(None, name, data)
    info["format"] = "sorted_char_table"
    u = _u32(data, 0, 16) or ()
    info["header_u32"] = list(u)
    if len(u) > max(count_idx, size_idx):
        info["declared_count"] = u[count_idx]
        info["declared_size"] = u[size_idx]
    chars = []
    seen = set()
    for s in utf16_strings(data[0x20:], 1, 4000):
        for ch in s:
            if 0x4E00 <= ord(ch) <= 0x9FFF and ch not in seen:
                seen.add(ch)
                chars.append(ch)
    info["unique_cjk"] = len(chars)
    info["cjk_sample"] = "".join(chars[:40])
    info["ascii_samples"] = ascii_strings(data, 6, 6)
    return info


# --------------------------------------------------------------------------
# 公共容器：文本
# --------------------------------------------------------------------------
def parse_utf16_text(data, name=""):
    info = _base(None, name, data)
    info["format"] = "utf16_text"
    if data[:2] == b"\xff\xfe":
        info["bom"] = "UTF-16LE"
        text = data[2:].decode("utf-16-le", "ignore")
    else:
        text = data.decode("utf-16-le", "ignore")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    info["line_count"] = len(lines)
    info["lines_sample"] = lines[:12]
    info["section_headers"] = re.findall(r"\[[^\]]+\]", text)[:10]
    return info


def parse_utf8_text(data, name=""):
    info = _base(None, name, data)
    info["format"] = "utf8_text"
    text = data.decode("utf-8", "ignore")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    info["line_count"] = len(lines)
    info["lines_sample"] = lines[:12]
    info["json_like"] = text.lstrip()[:1] in "[{"
    return info


# --------------------------------------------------------------------------
# 公共容器：加密/压缩词表
# --------------------------------------------------------------------------
def parse_encrypted(data, name=""):
    info = _base(None, name, data)
    info["format"] = "opaque_binary(encrypted/compressed)"
    info["entropy"] = round(entropy(data), 3)
    info["prefix_hex"] = data[:16].hex()
    info["ascii_samples"] = ascii_strings(data, 6, 4)
    info["note"] = "前缀相同且高熵，判定为加密或压缩词表"
    return info


# --------------------------------------------------------------------------
# 独立结构：按文件名命名的函数
# --------------------------------------------------------------------------
def parse_cz5_bin(data):
    """主中文词库 cz5 格式"""
    info = _base(None, "cz5.bin", data)
    info["format"] = "cz5_main_dict"
    info["magic"] = data[:4].decode("latin1")
    u = _u32(data, 0, 24) or ()
    info["header_u32"] = list(u)
    info["version"] = u[7] if len(u) > 7 else None
    info["declared_size"] = u[6] if len(u) > 6 else None
    info["section_offsets"] = [x for x in u[9:] if 0 < x < len(data)][:10]
    info["ascii_samples"] = ascii_strings(data[:200], 4, 4)
    info["utf16_samples"] = utf16_strings(data[200:], 2, 6)
    info["note"] = "拼音索引/词条/词频多段；段表后可读词条，具体段语义未完全还原"
    return info


def parse_sylian_bin(data):
    """联想短语库（见 docs: 记录 = 6~8B 头 + UTF-16 + 标点 + 0000）"""
    info = _base(None, "sylian.bin", data)
    info["format"] = "sylian_association"
    info["declared_count"] = _u32(data, 20)
    info["declared_size"] = _u32(data, 24)
    PUNCT = {0x3002, 0xFF01, 0xFF0C, 0xFF1F, 0x3001, 0xFF1B, 0xFF1A, 0x2026, 0xFF0E}
    entries = []
    i = 1184
    n = len(data)
    while i < n - 4:
        cp = data[i] | (data[i + 1] << 8)
        if cp in PUNCT and data[i + 2:i + 4] == b"\x00\x00":
            j = i
            chars = []
            while j - 2 >= 1184:
                c = data[j - 2] | (data[j - 1] << 8)
                if c == 0 or not _u16_readable(c):
                    break
                chars.append(chr(c))
                j -= 2
            chars.reverse()
            while chars and chars[0] == " ":
                chars.pop(0)
            if len(chars) >= 2 and 0x9000 <= ord(chars[0]) <= 0xA0FF:
                chars = chars[1:]  # 剥 tag 伪字符
            if chars and any(0x4E00 <= ord(c) <= 0x9FFF for c in chars):
                entries.append({"word": "".join(chars), "ending": chr(cp), "offset": j})
            i += 4
            continue
        i += 2
    uniq, seen = [], set()
    for e in entries:
        k = (e["word"], e["ending"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(e)
    info["entry_count"] = len(uniq)
    info["entries_sample"] = uniq[:10]
    info["length_hist"] = {}
    for e in uniq:
        k = len(e["word"])
        info["length_hist"][k] = info["length_hist"].get(k, 0) + 1
    return info


def parse_bayesian_sylian_bin(data):
    """联想排序的贝叶斯模型"""
    info = _base(None, "bayesian_sylian.bin", data)
    info["format"] = "bayesian_association_model"
    u = _u32(data, 0, 12) or ()
    info["version"] = u[0] if u else None
    info["train_date"] = u[3] if len(u) > 3 else None
    info["declared_size"] = u[4] if len(u) > 4 else None
    info["section_count"] = u[5] if len(u) > 5 else None
    triples = []
    off = 0x18
    for _ in range(min(12, (info["section_count"] or 0))):
        a, b, c = _u32(data, off, 3) or (None, None, None)
        triples.append({"offset": a, "size": b, "flags": "0x%08X" % c})
        off += 12
    info["sections_sample"] = triples
    info["note"] = "候选联想排序权重；空载时不加载，输入时按需 mmap"
    return info


def parse_en5_bin(data):
    info = _base(None, "en5.bin", data)
    info["format"] = "en_lexicon"
    info["header_u32"] = list(_u32(data, 0, 8) or ())
    info["ascii_samples"] = ascii_strings(data, 8, 8)
    info["utf16_samples"] = utf16_strings(data, 2, 4, require_common=True)
    info["note"] = "自带索引的英文词库，含例句；记录编码未完全还原"
    return info


def parse_hw7_bin(data):
    info = parse_hw7_package(data, "hw7.bin")
    info["purpose"] = "手写识别 + OCR 模型打包（verify-resource/config/id2word/id2wubi/wubi2word/ocr_model）"
    return info


def parse_hw7_dz_bin(data):
    info = _base(None, "hw7_dz.bin", data)
    info["format"] = "hw_single_char_model"
    u = _u32(data, 0, 8) or ()
    info["header_u32"] = list(u)
    info["version"] = u[0] if u else None
    info["declared_size"] = u[1] if len(u) > 1 else None
    info["data_size"] = u[2] if len(u) > 2 else None
    info["entry_count"] = u[3] if len(u) > 3 else None
    info["record_size"] = u[4] if len(u) > 4 else None
    info["note"] = "单字手写模型：索引(48000×32B) + 分段特征/模板"
    return info


def parse_bh4_bin(data):
    info = parse_generic(data, "bh4.bin")
    info["format"] = "bihua_dict(?)"
    info["magic"] = "0x%08X" % (_u32(data, 4) or 0)
    info["note"] = "笔画输入词库，头部含 0x7FFF 上限表；记录编码未解"
    return info


def parse_fanti3_bin(data):
    info = parse_char_table(data, "fanti3.bin")
    info["purpose"] = "简繁对照表"
    info["note"] = "大概率成对存储（简体,繁体），3147 组；段偏移 112/6296/6408/12588/…"
    return info


def parse_blind_assistance_bin(data):
    info = parse_char_table(data, "blind_assistance.bin")
    info["purpose"] = "盲打/形近字辅助表"
    info["note"] = "18940 条；ASCII 段呈现字符×变体矩阵"
    return info


def parse_wb486_bin(data):
    info = parse_char_table(data, "wb486.bin")
    info["purpose"] = "五笔 86 词库"
    info["note"] = "42304 条排序字符编码"
    return info


def parse_wb498_bin(data):
    info = parse_char_table(data, "wb498.bin")
    info["purpose"] = "五笔 98 词库"
    info["note"] = "42260 条排序字符编码"
    return info


def parse_wb4new_bin(data):
    info = parse_char_table(data, "wb4new.bin")
    info["purpose"] = "新版五笔词库"
    info["note"] = "41394 条排序字符编码"
    return info


def parse_py3transprob_bin(data):
    info = parse_generic(data, "py3transprob.bin")
    info["format"] = "pinyin_transition_prob"
    u = _u32(data, 0, 12) or ()
    info["header_u32"] = list(u)
    info["note"] = "拼音转移概率表（段 91316/17268）"
    return info


def parse_py3corr2_tone_bin(data):
    info = parse_generic(data, "py3corr2_tone.bin")
    info["format"] = "pinyin_tone_correction"
    info["declared_count"] = _u32(data, 4)
    info["note"] = "带调拼音纠错表"
    return info


def parse_num_lian2_bin(data):
    info = parse_generic(data, "num_lian2.bin")
    info["format"] = "number_association"
    info["header_u32"] = list(_u32(data, 0, 16) or ())
    info["note"] = "数字/符号联想表，段表 1909/828/143/128/4968/…"
    return info


def parse_sens_bin(data):
    info = parse_generic(data, "sens.bin")
    info["format"] = "sensitive_words"
    info["magic"] = "0x%08X" % (_u32(data, 0) or 0)
    info["declared_count"] = _u32(data, 7)
    info["note"] = "敏感词库（magic 0x239E694E）"
    return info


def parse_vuf1_bin(data):
    info = parse_generic(data, "vuf1.bin")
    info["format"] = "voice_user_model(?)"
    info["header_u32"] = list(_u32(data, 0, 12) or ())
    info["note"] = "语音用户模型/词表，段头含 0x80000001 标记"
    return info


def parse_name_mode_bin(data):
    info = parse_generic(data, "name_mode.bin")
    info["format"] = "name_mode_dict(encoded)"
    info["magic"] = "0x%08X" % (_u32(data, 0) or 0)
    info["note"] = "姓名模式词库；压缩/私有编码未解"
    return info


def parse_iec3dict_bin(data):
    info = parse_generic(data, "iec3dict.bin")
    info["format"] = "error_correction_dict(?)"
    info["section_offsets"] = [144, 95240, 95384, 148172]
    info["note"] = "智能纠错/编码词典，记录编码未解"
    return info


def parse_ipt3sym_sys_bin(data):
    info = _base(None, "ipt3sym_sys.bin", data)
    info["format"] = "symbol_shortcut_dict"
    info["declared_count"] = _u32(data, 5)
    info["header_u32"] = list(_u32(data, 0, 16) or ())
    info["utf16_samples"] = utf16_strings(data[0x40:], 2, 8)
    info["note"] = "系统符号/快捷短语（最近/中文/英文/表情…）"
    return info


def parse_ta_special_word_bin(data):
    info = _base(None, "ta_special_word.bin", data)
    info["format"] = "special_word(TASW)"
    info["magic"] = data[4:8].decode("latin1", "ignore")
    info["entry_count"] = _u32(data, 5)
    info["header_u32"] = list(_u32(data, 0, 10) or ())
    info["note"] = "TA 特殊词表，204 条"
    return info


def parse_sent_pre_bin(data):
    info = _base(None, "sent_pre.bin", data)
    info["format"] = "sentence_recommend"
    info["header_u32"] = list(_u32(data, 0, 8) or ())
    ss = utf16_strings(data[0x40:], 4, 5000)
    pairs = [s for s in ss if "|" in s]
    info["record_count"] = len(pairs)
    info["separator_count"] = data.count("|".encode("utf-16-le"))
    info["pairs_sample"] = pairs[:6]
    info["note"] = "句子推荐：UTF-16 `提示语|句子`"
    return info


def parse_llr1_bin(data):
    info = _base(None, "llr1.bin", data)
    info["format"] = "lru_recent_words"
    u = _u32(data, 0, 8) or ()
    info["magic"] = "1RLL"
    info["version"] = u[1] if len(u) > 1 else None
    info["timestamp"] = u[2] if len(u) > 2 else None
    info["record_size"] = u[3] if len(u) > 3 else None
    info["count"] = u[5] if len(u) > 5 else None
    info["raw"] = data[0x1C:0x1C + (info["record_size"] or 48)].hex()
    info["note"] = "LRU 最近使用词表，运行时会更新"
    return info


def parse_app_map2_bin(data):
    info = _base(None, "app_map2.bin", data)
    info["format"] = "package_name_map"
    pkgs = re.findall(rb"(?:com|cn|org|net|io|me|tv)\.[a-zA-Z0-9_]+(?:\.[a-zA-Z0-9_]+)+", data)
    info["package_count"] = len(pkgs)
    info["packages_sample"] = [p.decode() for p in pkgs[:10]]
    info["utf16_samples"] = utf16_strings(data, 2, 6, require_common=True)
    info["note"] = "应用包名→应用名/别名映射"
    return info


def parse_black_white_list_bin(data):
    info = parse_generic(data, "black_white_list.bin")
    info["format"] = "pinyin_blacklist"
    info["entries"] = ascii_strings(data, 3, 20)
    return info


def parse_cloud_black_list_bin(data):
    info = parse_generic(data, "cloud_black_list.bin")
    info["format"] = "pinyin_blacklist_cloud"
    info["entries"] = ascii_strings(data, 3, 20)
    return info


def parse_black_white_dict3_bin(data):
    info = parse_encrypted(data, "black_white_dict3.bin")
    info["purpose"] = "黑白名单词表（加密/压缩）"
    return info


def parse_cloud_black_dict2_bin(data):
    info = parse_encrypted(data, "cloud_black_dict2.bin")
    info["purpose"] = "云端黑名单词表（加密/压缩）"
    return info


def parse_hw_lic7_bin(data):
    info = _base(None, "hw_lic7.bin", data)
    info["format"] = "handwriting_license"
    info["license_hex"] = data[:80].decode("latin1", "ignore").strip("\x00")
    info["note"] = "手写模块授权/校验串（40 字节 hex）"
    return info


def parse_libcuid_so(data):
    info = _base(None, "libcuid.so", data)
    info["format"] = "cuid_text"
    info["text"] = data.decode("latin1", "ignore")[:200]
    info["note"] = "设备 cuid 字符串（伪 .so，非 ELF）"
    return info


def parse_logomenu_order_new(data):
    info = _base(None, "logomenu_order_new", data)
    info["format"] = "java_serialization"
    info["magic"] = data[:4].hex()
    info["strings"] = ascii_strings(data, 6, 12)
    info["note"] = "菜单顺序（Java ObjectStream: MenuBean/HashMap/ArrayList）"
    return info


def parse_setting(data):
    info = parse_generic(data, "setting")
    info["format"] = "engine_config_binary"
    info["prefix_hex"] = data[:32].hex()
    info["note"] = "引擎二进制配置项（键值/位域），未解"
    return info


def parse_log(data):
    info = parse_generic(data, "log")
    info["format"] = "engine_log_binary"
    info["ascii_samples"] = ascii_strings(data, 4, 8)
    info["note"] = "引擎二进制日志（时间/事件编码），未解"
    return info


def parse_cfrom(data):
    info = parse_utf8_text(data, "cfrom")
    info["format"] = "channel_source"
    info["value"] = data.decode("latin1", "ignore").strip()
    return info


def parse_channel(data):
    info = parse_utf8_text(data, "channel")
    info["format"] = "channel_id"
    info["value"] = data.decode("latin1", "ignore").strip()
    return info


def parse_sym_cell_id(data):
    info = parse_utf8_text(data, "sym_cell_id")
    info["format"] = "symbol_cell_id"
    info["value"] = data.decode("latin1", "ignore").strip()
    return info


def parse_emoji_invert_id(data):
    info = parse_utf8_text(data, "emoji_invert_id")
    info["format"] = "emoji_invert_id"
    info["value"] = data.decode("latin1", "ignore").strip()
    return info


def parse_usr3quote_bin(data):
    info = parse_utf16_text(data, "usr3quote.bin")
    info["format"] = "empty_utf16_quote"
    return info


def parse_utrc_log(data):
    info = parse_utf8_text(data, "utrc.log")
    info["format"] = "trace_log"
    return info


def parse_utrc_fb_log(data):
    info = parse_generic(data, "utrc_fb.log")
    info["format"] = "trace_fb_log"
    info["prefix_hex"] = data[:16].hex()
    return info


def parse_generic(data, name=""):
    """兜底：头字段 + 字符串样本 + 熵"""
    info = _base(None, name, data)
    info["format"] = "generic_binary"
    info["header_u32"] = list(_u32(data, 0, min(10, len(data) // 4)) or ())
    info["entropy"] = round(entropy(data), 3)
    info["ascii_samples"] = ascii_strings(data, 5, 8)
    info["utf16_samples"] = utf16_strings(data, 2, 6, require_common=True)
    return info


# --------------------------------------------------------------------------
# 注册表
# --------------------------------------------------------------------------
# 同一类结构：统一函数
PAGED_CELL_FILES = {
    "usr3user.bin", "usr3cell.bin", "usr3phrase.bin", "usr3phrase_quote.bin",
    "en_user.bin", "phrase3.bin", "xhy2.bin", "kwd_keyword.bin",
    "cloud_black.bin", "idmap.bin", "cj2dict.bin",
}
BIPTEMOJ_FILES = {
    "emoji.kwd", "emojiextend.kwd", "emoticon.kwd", "emoticon_voice.kwd",
    "emoji_voice.kwd", "fast_input.kwd", "nijigen.kwd", "idmap.idm",
}
UTF16_TEXT_FILES = {
    "otherword.txt", "ttffilter.ini", "scene_data", "phrase_plus.ini",
}
UTF8_TEXT_FILES = {"voice_input_mode"}
ENCRYPTED_FILES = {"black_white_dict3.bin", "cloud_black_dict2.bin"}

NAMED_PARSERS = {
    "cz5.bin": parse_cz5_bin,
    "sylian.bin": parse_sylian_bin,
    "bayesian_sylian.bin": parse_bayesian_sylian_bin,
    "en5.bin": parse_en5_bin,
    "hw7.bin": parse_hw7_bin,
    "hw7_dz.bin": parse_hw7_dz_bin,
    "bh4.bin": parse_bh4_bin,
    "fanti3.bin": parse_fanti3_bin,
    "blind_assistance.bin": parse_blind_assistance_bin,
    "wb486.bin": parse_wb486_bin,
    "wb498.bin": parse_wb498_bin,
    "wb4new.bin": parse_wb4new_bin,
    "py3transprob.bin": parse_py3transprob_bin,
    "py3corr2_tone.bin": parse_py3corr2_tone_bin,
    "num_lian2.bin": parse_num_lian2_bin,
    "sens.bin": parse_sens_bin,
    "vuf1.bin": parse_vuf1_bin,
    "name_mode.bin": parse_name_mode_bin,
    "iec3dict.bin": parse_iec3dict_bin,
    "ipt3sym_sys.bin": parse_ipt3sym_sys_bin,
    "ta_special_word.bin": parse_ta_special_word_bin,
    "sent_pre.bin": parse_sent_pre_bin,
    "llr1.bin": parse_llr1_bin,
    "app_map2.bin": parse_app_map2_bin,
    "black_white_list.bin": parse_black_white_list_bin,
    "cloud_black_list.bin": parse_cloud_black_list_bin,
    "hw_lic7.bin": parse_hw_lic7_bin,
    "libcuid.so": parse_libcuid_so,
    "logomenu_order_new": parse_logomenu_order_new,
    "setting": parse_setting,
    "log": parse_log,
    "sp26.ini": lambda d: parse_utf8_text(d, "sp26.ini"),
    "cfrom": parse_cfrom,
    "channel": parse_channel,
    "sym_cell_id": parse_sym_cell_id,
    "emoji_invert_id": parse_emoji_invert_id,
    "usr3quote.bin": parse_usr3quote_bin,
    "utrc.log": parse_utrc_log,
    "utrc_fb.log": parse_utrc_fb_log,
}


def parse_file(path):
    name = os.path.basename(path)
    data = open(path, "rb").read()
    try:
        if name in NAMED_PARSERS:
            info = NAMED_PARSERS[name](data)
        elif name in PAGED_CELL_FILES:
            info = parse_paged_cell(data, name)
        elif name in BIPTEMOJ_FILES:
            info = parse_biptemoj(data, name)
        elif name in UTF16_TEXT_FILES:
            info = parse_utf16_text(data, name)
        elif name in UTF8_TEXT_FILES:
            info = parse_utf8_text(data, name)
        elif name in ENCRYPTED_FILES:
            info = parse_encrypted(data, name)
        elif data[:8] == b"biptemoj":
            info = parse_biptemoj(data, name)
        elif is_high_entropy(data) and len(data) > 2048:
            info = parse_encrypted(data, name)
        else:
            info = parse_generic(data, name)
    except Exception as e:  # 单文件失败不影响整体
        info = {"file": name, "size": len(data), "status": "error",
                "error": "%s: %s" % (type(e).__name__, e)}
    info.setdefault("file", name)
    return info


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------
SKIP_KEYS = {"file", "size", "md5", "format", "status"}


def print_info(info):
    head = "=== %s  (%d B, md5=%s)  format=%s status=%s" % (
        info.get("file"), info.get("size", 0), info.get("md5", "")[:12],
        info.get("format", "?"), info.get("status", "?"))
    print(head)
    for k, v in info.items():
        if k in SKIP_KEYS:
            continue
        if isinstance(v, (list, dict)):
            s = json.dumps(v, ensure_ascii=False)
            if len(s) > 240:
                s = s[:240] + " …"
        else:
            s = str(v)
        print("    %-18s %s" % (k + ":", s))


def main(argv=None):
    ap = argparse.ArgumentParser(description="百度输入法词库解析器")
    ap.add_argument("dir", help="files/ 目录")
    ap.add_argument("--json", help="把解析结果写入 JSON 文件")
    ap.add_argument("--only", help="只解析指定文件名（可重复用逗号分隔）")
    args = ap.parse_args(argv)

    if not os.path.isdir(args.dir):
        ap.error("目录不存在: %s" % args.dir)

    names = sorted(os.listdir(args.dir))
    if args.only:
        want = {x.strip() for x in args.only.split(",")}
        names = [n for n in names if n in want]

    results = []
    for n in names:
        p = os.path.join(args.dir, n)
        if not os.path.isfile(p):
            continue
        info = parse_file(p)
        results.append(info)
        print_info(info)
        print()

    ok = sum(1 for r in results if r.get("status") == "ok")
    print("---- 共 %d 个文件，解析成功 %d ----" % (len(results), ok))
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(results, f, ensure_ascii=False, indent=1)
        print("JSON ->", args.json)
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
