# -*- coding: utf-8 -*-
"""xime_voice_task —— 环境声 VAD 门控 + 离线 ASR + 关键词/中文句子任务。

链路：MicVadService（VAD 只把「有声段」写成 16k/mono/s16le 裸 PCM）
→ 本模块 worker 发现新段落 → AsrStream（:asr 进程流式识别）→ 文本
→ 归一化 + 模糊匹配 → task_manager 事件/任务。

    import xime_voice_task as vt
    vt.add_phrase("我到家了", aliases=["回来了", "到家啦"], event="home_arrived")
    vt.enable()                  # 开始监听（只在调用后才会开麦克风、加载模型）
    vt.status()                  # 监听/识别/命中情况
    vt.match("我到家啦")          # 纯文本匹配测试（不开麦、不加载模型）
    vt.disable()

耗电：未调用 enable() 时本模块不建线程、不开麦克风、不加载模型；
匹配算法是纯 Python（无模型、无依赖），单句耗时约几十微秒。
"""

import json
import os
import re
import threading
import time
import unicodedata

import xime_record

DIR_DEFAULT = "/sdcard/msc"
STATE_PATH = "/sdcard/msc/voice_tasks.json"
ASR_CLASS = "com.kingzcheung.xime.service.AsrStream"
POLL_S = 0.3
IDLE_RELEASE_S = 90.0
MAX_PENDING = 3

# 标点 / 空白 / 叠字符：匹配前全部剔除（中日韩标点 + ASCII 标点）
_PUNCT = re.compile(
    u"[\\s\u3000-\u303f\uff01-\uff0f\uff1a-\uff20\uff3b-\uff40\uff5b-\uff65"
    u"!-/:-@\\[-`{-~\u200b-\u200f\u2028\u2029\ufeff]+"
)

_LOCK = threading.RLock()

_ST = {
    "enabled": False,
    "phrases": [],
    "seq": 0,
    "thread": None,
    "stop": False,
    "gen": 0,
    "opts": {},
    "last_file": "",
    "last_active": False,
    "last_text": "",
    "last_match": None,
    "last_speech_at": 0.0,
    "asr_released": True,
    "pending": [],
    "counters": {"segments": 0, "transcribed": 0, "matched": 0, "errors": 0},
    "recent": [],
    "last_error": "",
}


# ============================ 小工具 ============================

def _app():
    from java import jclass
    return jclass("com.chaquo.python.Python").getPlatform().getApplication()


def _norm(text):
    """归一化：全角→半角、去标点空白、统一小写。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).lower()
    return _PUNCT.sub("", s)


def _lev(a, b):
    """Levenshtein 编辑距离（单行 DP，零依赖）。"""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def _bigrams(s):
    if len(s) < 2:
        return set(s)
    return set(s[i:i + 2] for i in range(len(s) - 1))


def _dice(a, b):
    """字符 bigram Dice 系数，对语序不敏感。"""
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    return 2.0 * len(ga & gb) / (len(ga) + len(gb))


def _score(text, phrase):
    """相似度 0~1：包含 > 被包含 > 编辑距离 > bigram Dice，均乘长度比惩罚。

    长句/重复话术时再做一次滑动窗口，取与短语等长片段的最优分，
    避开 ASR 多吐/少吐字导致的整句打分偏低。
    """
    t, p = _norm(text), _norm(phrase)
    if not t or not p:
        return 0.0
    best = _score_once(t, p)
    lp = len(p)
    if best < 0.999 and len(t) > lp + 1:
        for w in (lp, lp + 1, lp + 2):
            for i in range(0, len(t) - w + 1):
                s = _score_once(t[i:i + w], p)
                if s > best:
                    best = s
                    if best >= 0.999:
                        return 1.0
    return best


def _score_once(t, p):
    if not t or not p:
        return 0.0
    if p in t:
        return 1.0
    if t in p:
        return 0.95
    ratio = float(min(len(t), len(p))) / max(len(t), len(p))
    edit = (1.0 - float(_lev(t, p)) / max(len(t), len(p))) * ratio
    dice = _dice(t, p) * ratio
    return max(edit, dice)


def _save_phrases():
    try:
        with _LOCK:
            data = {"seq": _ST["seq"], "phrases": _ST["phrases"]}
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
        return True
    except Exception as exc:
        _ST["last_error"] = "save: %s: %s" % (type(exc).__name__, str(exc)[:120])
        return False


def _load_phrases():
    try:
        if not os.path.exists(STATE_PATH):
            return
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        with _LOCK:
            _ST["seq"] = int(data.get("seq") or 0)
            _ST["phrases"] = list(data.get("phrases") or [])
    except Exception:
        pass


# ============================ 短语配置 ============================

def add_phrase(phrase, task_id=None, aliases=None, threshold=0.72,
               event="voice_phrase", note=None):
    """任意中文短语/句子都可以配成任务。

    :param phrase: 触发词或整句，如 "我到家了" / "开灯"
    :param task_id: 命中后直接触发的任务 id（manual），为空则发事件 event
    :param aliases: 同义说法列表（解决 "回来了" ≈ "我到家了" 这类同义词）
    :param threshold: 0~1，默认 0.72；短词建议 0.8，长句可到 0.6
    :param event: 未指定 task_id 时发出的事件名
    """
    text = (phrase or "").strip()
    if not text:
        return {"ok": False, "reason": "empty_phrase"}
    with _LOCK:
        _ST["seq"] += 1
        pid = "p%d" % _ST["seq"]
        item = {
            "id": pid,
            "phrase": text,
            "aliases": [a.strip() for a in (aliases or []) if str(a).strip()],
            "task_id": str(task_id) if task_id else None,
            "event": (event or "voice_phrase").strip(),
            "threshold": float(threshold),
            "note": note,
            "enabled": True,
            "hits": 0,
        }
        _ST["phrases"].append(item)
    _save_phrases()
    return {"ok": True, "item": item, "count": len(_ST["phrases"])}


def remove_phrase(target):
    """按 id 或短语文本删除。"""
    t = str(target or "").strip()
    with _LOCK:
        before = len(_ST["phrases"])
        _ST["phrases"] = [p for p in _ST["phrases"]
                          if p.get("id") != t and p.get("phrase") != t]
        removed = before - len(_ST["phrases"])
    _save_phrases()
    return {"ok": removed > 0, "removed": removed, "count": len(_ST["phrases"])}


def list_phrases():
    with _LOCK:
        return {"ok": True, "count": len(_ST["phrases"]),
                "phrases": [dict(p) for p in _ST["phrases"]]}


# ============================ 匹配 ============================

def match(text, threshold=None):
    """纯文本匹配（不开麦、不加载模型），返回按得分降序的命中列表。"""
    with _LOCK:
        phrases = [dict(p) for p in _ST["phrases"]]
    hits = []
    for p in phrases:
        if not p.get("enabled", True):
            continue
        best, best_q = 0.0, ""
        for cand in [p.get("phrase")] + list(p.get("aliases") or []):
            s = _score(text, cand)
            if s > best:
                best, best_q = s, cand
        th = float(threshold if threshold is not None else p.get("threshold", 0.72))
        if best >= th:
            hits.append({
                "id": p.get("id"),
                "phrase": p.get("phrase"),
                "matched": best_q,
                "score": round(best, 4),
                "task_id": p.get("task_id"),
                "event": p.get("event"),
            })
    hits.sort(key=lambda h: -h["score"])
    return hits


def _fire(event, payload, record=True):
    try:
        import task_manager
        task_manager.fire_event(event, payload, source="voice", record=record)
        return True
    except Exception as exc:
        _ST["last_error"] = "fire_event: %s: %s" % (type(exc).__name__, str(exc)[:120])
        return False


def _dispatch(text, extra=None):
    """一段识别文本的完整分发：speech_text 事件 + 短语命中（事件或直触发任务）。"""
    text = (text or "").strip()
    if not text:
        return {"ok": True, "text": "", "hits": []}
    hits = match(text)
    payload = {"text": text, "hits": hits}
    if extra:
        payload.update(extra)
    _fire("speech_text", payload)

    fired = []
    for h in hits:
        with _LOCK:
            for p in _ST["phrases"]:
                if p.get("id") == h["id"]:
                    p["hits"] = int(p.get("hits") or 0) + 1
        item_payload = dict(payload)
        item_payload.update({"phrase": h["phrase"], "matched": h["matched"],
                             "score": h["score"], "phrase_id": h["id"]})
        if h.get("task_id"):
            try:
                import task_manager
                task_manager.trigger(h["task_id"], h.get("event") or "voice_phrase",
                                     item_payload, source="voice", mode="manual")
                fired.append({"type": "task", "task_id": h["task_id"],
                              "event": h.get("event")})
            except Exception as exc:
                _ST["last_error"] = "trigger: %s: %s" % (type(exc).__name__, str(exc)[:120])
        else:
            _fire(h.get("event") or "voice_phrase", item_payload)
            fired.append({"type": "event", "event": h.get("event")})

    with _LOCK:
        _ST["last_text"] = text
        _ST["last_match"] = hits[0] if hits else None
        c = _ST["counters"]
        c["transcribed"] += 1
        if hits:
            c["matched"] += 1
        _ST["recent"].append({"ts": round(time.time(), 1), "text": text[:120],
                              "hits": [h["id"] for h in hits]})
        if len(_ST["recent"]) > 20:
            del _ST["recent"][:-20]
    return {"ok": True, "text": text, "hits": hits, "fired": fired}


def feed_text(text):
    """手工喂文字（测试命中链路，不开麦克风、不用模型）。"""
    return _dispatch(text, {"source": "feed_text"})


# ============================ ASR ============================

def transcribe_file(path, model_dir="", keep_alive=True, skip_header=True):
    """把一段 16k/mono/s16le PCM（或 wav）交给 :asr 识别，返回文本。"""
    from java import jclass
    cls = jclass(ASR_CLASS)
    if not cls.start(_app(), model_dir or "", bool(keep_alive)):
        with _LOCK:
            _ST["last_error"] = "asr_start: " + str(cls.status())[:200]
        return ""
    sent = 0
    try:
        with open(path, "rb") as f:
            data = f.read()
        off = 0
        if skip_header and data[:4] == b"RIFF":
            i = data.find(b"data", 12)
            off = (i + 8) if i > 0 else 44
        while off < len(data):
            chunk = data[off:off + 3200]
            off += len(chunk)
            if not chunk:
                break
            if not cls.push(chunk):
                break
            sent += len(chunk)
        return str(cls.finish(8000)).strip()
    except Exception as exc:
        with _LOCK:
            _ST["last_error"] = "asr: %s: %s" % (type(exc).__name__, str(exc)[:120])
        return ""
    finally:
        with _LOCK:
            _ST["asr_released"] = False
            if sent:
                _ST["last_speech_at"] = time.time()


# ============================ worker ============================

def _handle_status(st):
    active = bool(st.get("active"))
    with _LOCK:
        prev = _ST["last_active"]
        _ST["last_active"] = active
    if active != prev:
        _fire("audio_loud" if active else "audio_silent",
              {"db": st.get("last_db"), "file": st.get("file")})
    lf = str(st.get("last_file") or "")
    if lf:
        with _LOCK:
            seen = _ST["last_file"]
            if lf != seen:
                _ST["last_file"] = lf
                _ST["counters"]["segments"] += 1
                pending = _ST["pending"]
                pending.append(lf)
                if len(pending) > MAX_PENDING:
                    del pending[:-MAX_PENDING]


def _worker(gen):
    while True:
        with _LOCK:
            if _ST["stop"] or _ST["gen"] != gen:
                return
            opts = dict(_ST["opts"])
            pending = list(_ST["pending"])
        try:
            _handle_status(xime_record.status())
        except Exception:
            pass
        with _LOCK:
            pending = list(_ST["pending"])
        for path in pending:
            with _LOCK:
                if path in _ST["pending"]:
                    _ST["pending"].remove(path)
                stop = _ST["stop"] or _ST["gen"] != gen
            if stop:
                return
            try:
                if not os.path.exists(path):
                    continue
                text = transcribe_file(path, opts.get("model_dir", ""),
                                       bool(opts.get("keep_alive", True)))
                _dispatch(text, {"file": path, "source": "vad"})
                if not opts.get("keep_audio", False):
                    try:
                        os.remove(path)
                    except Exception:
                        pass
            except Exception as exc:
                with _LOCK:
                    _ST["counters"]["errors"] += 1
                    _ST["last_error"] = "worker: %s: %s" % (type(exc).__name__, str(exc)[:120])
        # 长时间无语音：释放模型（不 unbound 也能省内存；下次识别自动重载）
        with _LOCK:
            idle = time.time() - (_ST["last_speech_at"] or 0)
            need_release = (not opts.get("keep_alive", True)) and not _ST["asr_released"] \
                and idle > IDLE_RELEASE_S and not _ST["pending"]
        if need_release:
            try:
                from java import jclass
                jclass(ASR_CLASS).release()
                with _LOCK:
                    _ST["asr_released"] = True
            except Exception:
                pass
        time.sleep(POLL_S)


# ============================ 开关 / 状态 ============================

def enable(start_db=-42.0, hangover_s=1.5, min_len_s=0.5, preroll_s=1.0,
           dir=DIR_DEFAULT, prefix="vt", keep_audio=False, keep_alive=True,
           model_dir="", max_len_s=8.0):
    """开启监听：VAD 只落有声段（raw PCM），识别后按需删文件。

    max_len_s 把长时段强制切段，保证单段识别延迟可控（默认 8s）。
    """
    with _LOCK:
        if _ST["enabled"]:
            return status()
        _ST["opts"] = {
            "start_db": float(start_db), "hangover_s": float(hangover_s),
            "min_len_s": float(min_len_s), "preroll_s": float(preroll_s),
            "dir": dir, "prefix": prefix, "keep_audio": bool(keep_audio),
            "keep_alive": bool(keep_alive), "model_dir": model_dir or "",
            "max_len_s": float(max_len_s),
        }
        _ST["stop"] = False
        _ST["last_file"] = ""
        _ST["last_active"] = False
        _ST["pending"] = []
        _ST["last_error"] = ""
    st = {}
    for _attempt in range(3):
        st = xime_record.start(dir=dir, raw=True, prefix=prefix, rate=16000,
                               start_db=float(start_db), hangover_s=float(hangover_s),
                               min_len_s=float(min_len_s), preroll_s=float(preroll_s),
                               max_len_s=float(max_len_s))
        if st.get("running"):
            break
        # 刚 disable 过时前台服务还在销毁阶段，等一会重试（最多 3 次）
        time.sleep(0.8)
    if not st.get("running"):
        with _LOCK:
            _ST["enabled"] = False
            _ST["last_error"] = str(st.get("last_error") or "vad_start_failed")
        return {"ok": False, "reason": "vad_start_failed", "vad": st, "enabled": False}
    with _LOCK:
        _ST["enabled"] = True
        _ST["gen"] += 1
        gen = _ST["gen"]
        t = threading.Thread(target=_worker, args=(gen,), name="voice-task", daemon=True)
        _ST["thread"] = t
        t.start()
    return status()


def disable():
    with _LOCK:
        _ST["stop"] = True
        _ST["gen"] += 1
        _ST["enabled"] = False
        t = _ST["thread"]
        _ST["thread"] = None
    if t is not None and t is not threading.current_thread():
        try:
            t.join(2.0)
        except Exception:
            pass
    try:
        vad = xime_record.stop()
    except Exception as exc:
        vad = {"ok": False, "last_error": str(exc)[:120]}
    try:
        from java import jclass
        jclass(ASR_CLASS).release()
        with _LOCK:
            _ST["asr_released"] = True
    except Exception:
        pass
    return {"ok": True, "enabled": False, "vad": vad}


def status():
    try:
        vad = xime_record.status()
    except Exception as exc:
        vad = {"ok": False, "last_error": str(exc)[:120]}
    asr = {}
    try:
        from java import jclass
        asr = json.loads(str(jclass(ASR_CLASS).status()))
    except Exception:
        asr = {}
    with _LOCK:
        return {
            "ok": not _ST["last_error"],
            "enabled": _ST["enabled"],
            "phrases": len(_ST["phrases"]),
            "last_text": _ST["last_text"],
            "last_match": _ST["last_match"],
            "last_error": _ST["last_error"],
            "counters": dict(_ST["counters"]),
            "recent": list(_ST["recent"]),
            "pending": len(_ST["pending"]),
            "opts": dict(_ST["opts"]),
            "vad": vad,
            "asr": asr,
        }


_load_phrases()
