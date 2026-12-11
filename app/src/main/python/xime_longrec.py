# -*- coding: utf-8 -*-
"""xime_longrec —— 长期（几十天）插电录音 + 中文识别归档任务。

策略：
  * 只在**插着电**时录音；拔电 1 秒内急停（同时释放 ASR 模型），零消耗；
  * 录音前先查 `/sdcard/msc` 总体积，超过 1GB 预算则**不启动**（已启动则立即停）；
  * VAD 门限：低于 start_db 的环境声不落盘，只保留有声段（raw PCM）；
  * 有声音段识别后按日期分类归档：
        /sdcard/msc/<YYYY-MM-DD>/speech/<HHMMSS_mmm>_<识别文字>.pcm
        /sdcard/msc/<YYYY-MM-DD>/unclear/<HHMMSS_mmm>.pcm   （有声但没识出字）
  * 日志与状态全部放在 /sdcard/msc/_log/ ，方便远程看：
        _log/longrec.log      追加日志（按日期分段）
        _log/longrec_state.json  最近一次状态快照
  * 由 task_manager 定时任务（longrec_charge）周期调 `tick()` 做自愈：
    进程被系统杀掉/重启后，下一次 tick 会重新拉起看门狗。

RPC 入口：start / stop / tick / status / set_budget / purge_staging
"""

import json
import os
import re
import threading
import time

import xime_record
import xime_voice_task as vt

BASE = "/sdcard/msc"
STAGE = os.path.join(BASE, "_staging")
LOGDIR = os.path.join(BASE, "_log")
LOG_PATH = os.path.join(LOGDIR, "longrec.log")
STATE_PATH = os.path.join(LOGDIR, "longrec_state.json")
BUDGET_GB = 1.0
WATCH_S = 1.0
SIZE_REFRESH_S = 60.0
FULL_SCAN_S = 1800.0
STATE_WRITE_S = 600.0
WATCH_S = 1.0
IDLE_WATCH_S = 5.0

VAD_OPTS = {
    "rate": 16000,
    "start_db": -42.0,
    "stop_db": -48.0,
    "hangover_s": 1.2,
    "preroll_s": 1.0,
    "min_len_s": 0.4,
    "max_len_s": 15.0,
    "prefix": "rec",
}

_LOCK = threading.RLock()
_ST = {
    "armed": False,
    "gen": 0,
    "wgen": 0,
    "thread": None,
    "recording": False,
    "paused": "",
    "charging": False,
    "battery": {},
    "budget_bytes": int(BUDGET_GB * 1024 ** 3),
    "used_bytes": 0,
    "used_at": 0.0,
    "full_scan_at": 0.0,
    "segments": 0,
    "finalized": 0,
    "speech": 0,
    "unclear": 0,
    "errors": 0,
    "last_text": "",
    "last_file": "",
    "started_at": 0.0,
    "last_error": "",
    "last_start_try": 0.0,
    "last_fg_log": 0.0,
}

_KEEP = re.compile(u"[^0-9A-Za-z\u4e00-\u9fff]+")


# ============================ 基础工具 ============================

def _app():
    from java import jclass
    return jclass("com.chaquo.python.Python").getPlatform().getApplication()


def _ensure_dirs():
    for d in (BASE, STAGE, LOGDIR):
        try:
            if not os.path.isdir(d):
                os.makedirs(d)
        except Exception:
            pass


def _log(msg, level="I"):
    try:
        _ensure_dirs()
        line = "%s %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), level, msg)
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


def _write_state():
    try:
        _ensure_dirs()
        with _LOCK:
            snap = dict(_ST)
            snap.pop("thread", None)
            snap["ts"] = round(time.time(), 1)
            snap["budget_gb"] = BUDGET_GB
        tmp = STATE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snap, f, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except Exception:
        pass


def _du(path):
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _used_bytes(force=False):
    """默认只返回增量记账值（O(1)）；force=True 才真的走一遍全盘。"""
    if force:
        return _maybe_rescan(interval=0.0)
    with _LOCK:
        return _ST["used_bytes"]


def _add_used(delta):
    """增量记账：归档/删除单个文件时加减，不重复扫盘。"""
    with _LOCK:
        _ST["used_bytes"] = max(0, int(_ST["used_bytes"]) + int(delta))
        _ST["used_at"] = time.time()


def _maybe_rescan(interval=None):
    """全量核对：默认每 30 分钟一次，纠正增量记账的漂移。"""
    if interval is None:
        interval = FULL_SCAN_S
    now = time.time()
    with _LOCK:
        last = float(_ST.get("full_scan_at") or 0.0)
        if now - last < interval:
            return _ST["used_bytes"]
    size = _du(BASE)
    with _LOCK:
        _ST["used_bytes"] = size
        _ST["used_at"] = now
        _ST["full_scan_at"] = now
    return size


def _budget_left():
    with _LOCK:
        return _ST["budget_bytes"] - _used_bytes()


_BC = {}


def _battery_cache():
    """缓存 IntentFilter / BatteryManager / Context：避免每秒重复构造对象做 Python↔Java 转换。"""
    if not _BC:
        from java import jclass
        _BC["filter"] = jclass("android.content.IntentFilter")(
            jclass("android.content.Intent").ACTION_BATTERY_CHANGED
        )
        _BC["bm"] = jclass("android.os.BatteryManager")
        _BC["ctx"] = _app()
    return _BC


def charging():
    """当前是否在充电（插电）。返回 (bool, 信息dict)。只读 EXTRA_PLUGGED。"""
    try:
        c = _battery_cache()
        intent = c["ctx"].registerReceiver(None, c["filter"])
        if intent is None:
            return False, {"error": "no_sticky_broadcast"}
        bm = c["bm"]
        plugged = int(intent.getIntExtra(bm.EXTRA_PLUGGED, 0))
        # 只以 plugged 为准（status 在拔电后会滞后，不能当判据）
        # plugged: 0=未插 1=AC 2=USB 4=WIRELESS
        if not plugged:
            return False, {"plugged": 0}
        return True, {
            "plugged": plugged,
            "level": int(intent.getIntExtra(bm.EXTRA_LEVEL, -1)),
            "temp": int(intent.getIntExtra(bm.EXTRA_TEMPERATURE, 0)) / 10.0,
        }
    except Exception as exc:
        return False, {"error": "%s: %s" % (type(exc).__name__, str(exc)[:100])}


# ============================ 归档 ============================

def _safe_name(text, limit=40):
    s = _KEEP.sub("", str(text or ""))[:limit]
    return s or ""


def _target_dir(category, when):
    day = time.strftime("%Y-%m-%d", time.localtime(when))
    return os.path.join(BASE, day, category)


def _finalize(stage_path, text, when):
    """把一个有声段识别后按 日期/类别 归档，文件名带识别文字。"""
    category = "speech" if text else "unclear"
    outdir = _target_dir(category, when)
    try:
        if not os.path.isdir(outdir):
            os.makedirs(outdir)
    except Exception:
        pass
    stamp = time.strftime("%H%M%S", time.localtime(when)) + "_%03d" % int((when % 1) * 1000)
    name = _safe_name(text)
    base = "%s_%s" % (stamp, name) if name else stamp
    dst = os.path.join(outdir, base + ".pcm")
    n = 1
    while os.path.exists(dst):
        dst = os.path.join(outdir, "%s_%d.pcm" % (base, n))
        n += 1
    try:
        os.replace(stage_path, dst)
    except Exception:
        try:
            with open(stage_path, "rb") as src, open(dst, "wb") as out:
                out.write(src.read())
            os.remove(stage_path)
        except Exception as exc:
            with _LOCK:
                _ST["errors"] += 1
                _ST["last_error"] = "move: %s" % str(exc)[:120]
            return ""
    with _LOCK:
        _ST["finalized"] += 1
        _ST[category] += 1
        _ST["last_file"] = dst
        _ST["last_text"] = text
    try:
        _add_used(os.path.getsize(dst))
    except Exception:
        pass
    return dst


# ============================ 录音会话 ============================

def _start_recording(why):
    left = _budget_left()
    if left <= 0:
        _log("拒绝启动：msc 已达 %.2fGB 预算" % BUDGET_GB, "W")
        with _LOCK:
            _ST["paused"] = "budget_exceeded"
        return False
    try:
        if vt.status().get("enabled"):
            _log("拒绝启动：xime_voice_task 正在占用麦克风", "W")
            with _LOCK:
                _ST["paused"] = "voice_task_busy"
            return False
    except Exception:
        pass
    try:
        _ensure_dirs()
        # 优先走 resume（前台服务已存在，后台也能恢复）；服务不在时内部会自动降级为前台启动
        st = xime_record.resume(dir=STAGE, raw=True, **VAD_OPTS)
        if not st.get("running"):
            st = xime_record.start(dir=STAGE, raw=True, **VAD_OPTS)
    except Exception as exc:
        with _LOCK:
            _ST["errors"] += 1
            _ST["last_error"] = "vad: %s" % str(exc)[:120]
        _log("启动失败：%s" % str(exc)[:160], "E")
        return False
    if not st.get("running"):
        msg = str(st.get("last_error") or "vad_start_failed")
        need_fg = bool(st.get("need_foreground")) or not str(st.get("last_error") or "")
        now = time.time()
        with _LOCK:
            _ST["last_error"] = msg
            if need_fg:
                _ST["paused"] = "need_foreground"
            quiet = need_fg and (now - float(_ST.get("last_fg_log") or 0.0) < 300.0)
            if need_fg and not quiet:
                _ST["last_fg_log"] = now
        if need_fg:
            if not quiet:
                _log("启动失败：%s（需应用回到前台一次；之后后台插电可自动恢复）" % msg, "W")
        else:
            _log("启动失败：%s" % msg, "E")
        return False
    with _LOCK:
        _ST["recording"] = True
        _ST["paused"] = ""
        _ST["last_error"] = ""
        _ST["started_at"] = time.time()
        gen = _ST["gen"]
    _log("开始录音（%s）预算剩余 %.2fGB" % (why, max(0.0, left) / 1024.0 ** 3))
    t = threading.Thread(target=_worker, args=(gen,), name="longrec", daemon=True)
    t.start()
    _write_state()
    return True


def _stop_recording(why, keep_service=False):
    """停止采集并释放 ASR。keep_service=True 时只暂停（保留前台服务，后台也能恢复）。"""
    try:
        if keep_service:
            xime_record.pause()
        else:
            xime_record.stop()
    except Exception:
        pass
    try:
        from java import jclass
        jclass("com.kingzcheung.xime.service.AsrStream").release()
    except Exception:
        pass
    with _LOCK:
        was = _ST["recording"]
        _ST["recording"] = False
        _ST["gen"] += 1
    if was:
        _log("停止录音（%s）" % why)
    _write_state()


def _worker(gen):
    seen = ""
    while True:
        with _LOCK:
            if not _ST["armed"] or _ST["gen"] != gen:
                return
        try:
            st = xime_record.status()
        except Exception:
            time.sleep(0.5)
            continue
        lf = str(st.get("last_file") or "")
        if lf and lf != seen:
            seen = lf
            with _LOCK:
                _ST["segments"] += 1
            when = time.time()
            try:
                if os.path.exists(lf):
                    text = vt.transcribe_file(lf, keep_alive=True).strip()
                    _finalize(lf, text, when)
                    _log("段 %s → %s" % (os.path.basename(lf), text[:40] or "(未识别)"))
            except Exception as exc:
                with _LOCK:
                    _ST["errors"] += 1
                    _ST["last_error"] = "seg: %s" % str(exc)[:120]
            _write_state()
        if _budget_left() <= 0:
            _log("预算已满 %.2fGB，自动停止" % BUDGET_GB, "W")
            with _LOCK:
                _ST["paused"] = "budget_exceeded"
            _stop_recording("budget")
            return
        time.sleep(0.3)


# ============================ 看门狗 ============================

def _watchdog(gen):
    last_state_write = 0.0
    prev = None
    while True:
        with _LOCK:
            if not _ST["armed"] or _ST["wgen"] != gen:
                return
            recording = _ST["recording"]
            paused = _ST["paused"]
        ch, info = charging()
        with _LOCK:
            _ST["charging"] = ch
            _ST["battery"] = info
        if ch != prev:
            prev = ch
            _log("充电状态 → %s %s" % (ch, json.dumps(info, ensure_ascii=False)))
        if recording and _budget_left() <= 0:
            _log("预算已满，立刻停止", "W")
            with _LOCK:
                _ST["paused"] = "budget_exceeded"
            _stop_recording("budget")
            recording = False
        if not ch:
            if recording:
                _log("拔电急停", "W")
                _stop_recording("unplug", keep_service=True)
        elif not recording:
            now2 = time.time()
            with _LOCK:
                paused_now = _ST["paused"]
                last_try = float(_ST.get("last_start_try") or 0.0)
            backoff = 30.0 if paused_now == "need_foreground" else 0.0
            if now2 - last_try >= backoff and _budget_left() > 0:
                with _LOCK:
                    _ST["last_start_try"] = now2
                    if paused_now == "budget_exceeded":
                        _ST["paused"] = ""   # 用户清理了文件，预算重新够用
                _start_recording("plug")
        now = time.time()
        if now - last_state_write >= STATE_WRITE_S:
            last_state_write = now
            _maybe_rescan()
            _write_state()
        with _LOCK:
            alive_rec = _ST["recording"]
        # 录音中 1s 一看（拔电急停快）；未录音时 5s 一看，降低常驻开销
        time.sleep(WATCH_S if alive_rec else IDLE_WATCH_S)


# ============================ RPC 入口 ============================

def start():
    with _LOCK:
        if _ST["armed"]:
            return status()
    _ensure_dirs()
    used = _used_bytes(force=True)
    with _LOCK:
        budget = _ST["budget_bytes"]
    if used >= budget:
        _log("拒绝启动：已用 %.2fGB ≥ 预算 %.2fGB" % (used / 1024.0 ** 3, budget / 1024.0 ** 3), "W")
        with _LOCK:
            _ST["paused"] = "budget_exceeded"
        _write_state()
        return {"ok": False, "reason": "budget_exceeded", "used_bytes": used, "budget_bytes": budget}
    with _LOCK:
        _ST["armed"] = True
        _ST["gen"] += 1
        _ST["wgen"] += 1
        gen = _ST["wgen"]
        _ST["paused"] = ""
        _ST["started_at"] = time.time()
        t = threading.Thread(target=_watchdog, args=(gen,), name="longrec-wd", daemon=True)
        _ST["thread"] = t
    t.start()
    _log("任务启动（看门狗 1s，预算 %.2fGB）" % BUDGET_GB)
    _write_state()
    return status()


def stop():
    with _LOCK:
        was = _ST["armed"]
        _ST["armed"] = False
        _ST["gen"] += 1
        _ST["wgen"] += 1
        t = _ST["thread"]
        _ST["thread"] = None
    if t is not None and t is not threading.current_thread():
        try:
            t.join(3.0)
        except Exception:
            pass
    _stop_recording("stop")
    if was:
        _log("任务停止")
    return status()


def tick():
    """task_manager 定时任务调用的自愈/巡检入口（必须快速返回）。"""
    with _LOCK:
        armed = _ST["armed"]
        alive = _ST["thread"] is not None and _ST["thread"].is_alive()
    if not armed:
        r = start()
        _log("tick：未运行 → 自动拉起 %s" % ("成功" if _ST.get("armed") else "失败"))
        return {"ok": True, "action": "start", "result_ok": bool(r.get("armed", True))}
    if not alive:
        with _LOCK:
            _ST["armed"] = False
        _log("tick：看门狗已死 → 重启", "W")
        start()
        return {"ok": True, "action": "restart"}
    used = _maybe_rescan()
    with _LOCK:
        rec = _ST["recording"]
        paused = _ST["paused"]
        seg = _ST["segments"]
    return {"ok": True, "action": "none", "recording": rec, "paused": paused,
            "used_gb": round(used / 1024.0 ** 3, 3), "segments": seg}


def status():
    used = _used_bytes()
    with _LOCK:
        out = {
            "ok": not _ST["last_error"],
            "armed": _ST["armed"],
            "recording": _ST["recording"],
            "charging": _ST["charging"],
            "battery": dict(_ST["battery"]),
            "paused": _ST["paused"],
            "budget_gb": round(_ST["budget_bytes"] / 1024.0 ** 3, 3),
            "used_gb": round(used / 1024.0 ** 3, 3),
            "left_gb": round((_ST["budget_bytes"] - used) / 1024.0 ** 3, 3),
            "segments": _ST["segments"],
            "finalized": _ST["finalized"],
            "speech": _ST["speech"],
            "unclear": _ST["unclear"],
            "errors": _ST["errors"],
            "last_text": _ST["last_text"],
            "last_file": _ST["last_file"],
            "last_error": _ST["last_error"],
            "uptime_s": round(time.time() - _ST["started_at"], 1) if _ST["armed"] else 0.0,
        }
    try:
        out["vad"] = {k: v for k, v in xime_record.status().items()
                      if k in ("running", "active", "last_db", "files", "last_error")}
    except Exception:
        out["vad"] = {}
    return out


def set_budget(gb):
    with _LOCK:
        _ST["budget_bytes"] = max(0, int(float(gb) * 1024 ** 3))
    _log("预算改为 %.2fGB" % float(gb))
    return status()


def purge_staging():
    """清空 _staging 下未归档的残留（异常退出后的碎文件）。"""
    removed = 0
    freed = 0
    try:
        for name in os.listdir(STAGE):
            if name.endswith(".pcm"):
                fp = os.path.join(STAGE, name)
                try:
                    sz = os.path.getsize(fp)
                except Exception:
                    sz = 0
                try:
                    os.remove(fp)
                    freed += sz
                    removed += 1
                except Exception:
                    pass
    except Exception:
        pass
    if removed:
        _add_used(-freed)
        _log("清理残留 %d 个（%.1fMB）" % (removed, freed / 1048576.0))
    return {"ok": True, "removed": removed}
