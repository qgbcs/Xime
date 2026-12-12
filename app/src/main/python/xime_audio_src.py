# -*- coding: utf-8 -*-
"""xime_audio_src —— 录音段「声源上下文」采样与判定（非 root）。

用途：插电长录音（xime_longrec）会把抖音/快手这类 App 自己外放的声音也录进
麦克风。非 root、无系统签名时**拿不到「哪个 UID 在放音」**：系统会把
AudioPlaybackConfiguration 的 uid/pid 匿名化成 -1（实测 Android 15 / ColorOS）。
可用且已验证的手段只有三样：

    AudioManager.isMusicActive()                     免权限，媒体流在播 → True
    AudioManager.getActivePlaybackConfigurations()   免权限（匿名），可数播放器个数
    UsageStatsManager.queryEvents()                  需一次 adb 授权：
        adb shell appops set com.qgb.xime GET_USAGE_STATS allow
        → 任意时刻的前台包名（用来归因到具体 App）

本模块按 SAMPLE_S 低频采样，把 (是否在放媒体音, 播放器数, 前台包名) 存进环形
缓冲；录音段落盘后按时间窗聚合出 tag：

    ambient  窗口内设备没有外放（人声/环境声）
    device   窗口内设备在放媒体音（很可能就是某个 App 的声音）
    unknown  采样缺失或接口异常

铁律：全部接口都可能失败，所有异常只降级，绝不阻塞录音主流程。

RPC:
    import xime_audio_src as s
    s.snapshot()              # 立刻采一次
    s.status()                # 线程/计数/权限
    s.classify(t0, t1)        # 指定时间窗聚合
"""

import json
import os
import threading
import time
from collections import deque

SAMPLE_S = 1.0            # 采样周期（秒）
WINDOW_S = 180.0          # 环形缓冲覆盖时长（远大于 VAD 最大段长 15s）
DEVICE_RATIO = 0.25       # 窗口内 ≥25% 采样在放媒体音 → 判 device
FG_REFRESH_S = 2.0        # 前台包名刷新周期（queryEvents 是 binder 调用，别太频繁）

_LOCK = threading.RLock()
_BUF = deque(maxlen=int(WINDOW_S / SAMPLE_S) + 30)
_FG = {"pkg": "", "at": 0.0}
_EDGE = {"t": 0.0, "fg": "", "label": ""}   # 外放起点（music False→True 那一刻）的前台
_LAST_MUSIC = {"v": None}
_PROBE_LOG = "/sdcard/msc/_log/audio_probe.jsonl"
_J = {}

_ST = {
    "running": False,
    "gen": 0,
    "thread": None,
    "samples": 0,
    "errors": 0,
    "last_error": "",
    "usage": "unknown",   # ok / denied / error / unknown
    "last": {},
    "tag_counts": {"ambient": 0, "device": 0, "unknown": 0},
}


# ============================ Java 桥（全量容错） ============================

def _ctx():
    if "ctx" not in _J:
        from java import jclass
        _J["jclass"] = jclass
        _J["ctx_cls"] = jclass("android.content.Context")
        _J["ctx"] = jclass("com.chaquo.python.Python").getPlatform().getApplication()
    return _J["ctx"]


def _am():
    if "am" not in _J:
        _J["am"] = _ctx().getSystemService(_J["ctx_cls"].AUDIO_SERVICE)
    return _J["am"]


def _usm():
    if "usm" not in _J:
        _J["usm"] = _ctx().getSystemService(_J["ctx_cls"].USAGE_STATS_SERVICE)
    return _J["usm"]


def _usage_allowed():
    """GET_USAGE_STATS appop 是否放行；拿不到结论就返回 unknown。"""
    if _ST["usage"] in ("ok", "denied"):
        return _ST["usage"]
    try:
        jclass = _J["jclass"]
        ctx = _ctx()
        ops = ctx.getSystemService(_J["ctx_cls"].APP_OPS_SERVICE)
        uid = int(jclass("android.os.Process").myUid())
        mode = int(ops.checkOpNoThrow("android:get_usage_stats", uid, str(ctx.getPackageName())))
        _ST["usage"] = "ok" if mode == 0 else "denied"
    except Exception:
        return _ST["usage"]
    return _ST["usage"]


def _foreground():
    """最近一次 ACTIVITY_RESUMED 的包名；2s 内复用缓存，失败不抛。"""
    now = time.time()
    if _FG["pkg"] and (now - _FG["at"]) < FG_REFRESH_S:
        return _FG["pkg"]
    if _usage_allowed() == "denied":
        return _FG["pkg"]
    try:
        usm = _usm()
        now_ms = int(now * 1000)
        # 首次初始化用 1h 回溯：当前前台可能已经稳定几分钟、没有新的 RESUMED 事件
        lkb = 3600000 if not _FG["pkg"] else 5000
        ev = usm.queryEvents(now_ms - lkb, now_ms)
        if "Ev" not in _J:
            _J["Ev"] = _J["jclass"]("android.app.usage.UsageEvents$Event")
        e = _J["Ev"]()
        pkg = ""
        while ev.hasNextEvent():
            ev.getNextEvent(e)
            if int(e.getEventType()) == 1:  # ACTIVITY_RESUMED
                pkg = str(e.getPackageName())
        if pkg:
            _FG["pkg"] = pkg
            _FG["at"] = now
            _ST["usage"] = "ok"
        return _FG["pkg"]
    except Exception as exc:
        msg = "%s: %s" % (type(exc).__name__, str(exc)[:100])
        # SecurityException 说明 appop 没给，记一次就行，别刷
        if "Security" in msg or "Permission" in msg:
            _ST["usage"] = "denied"
        with _LOCK:
            _ST["errors"] += 1
            _ST["last_error"] = "fg: " + msg
        return _FG["pkg"]


def sample():
    """采一次声源上下文。返回 dict，永不抛异常。"""
    d = {"t": round(time.time(), 3)}
    try:
        am = _am()
        d["music"] = bool(am.isMusicActive())
        try:
            cfgs = am.getActivePlaybackConfigurations()
            n = int(cfgs.size())
            d["players"] = n
            # 匿名副本里始终有一条基线（uid=-1/usage=MEDIA/content=UNKNOWN），
            # 这里只统计带真实 contentType 的播放器，做辅助信号。
            media = 0
            for i in range(n):
                c = cfgs.get(i)
                try:
                    aa = c.getAudioAttributes()
                    if aa is not None and bool(c.isActive()) and int(aa.getContentType()) != 0:
                        media += 1
                except Exception:
                    pass
            d["media"] = media
        except Exception as exc:
            d["players"] = -1
            d["cfg_err"] = type(exc).__name__
    except Exception as exc:
        with _LOCK:
            _ST["errors"] += 1
            _ST["last_error"] = "sample: %s: %s" % (type(exc).__name__, str(exc)[:100])
        d["err"] = _ST["last_error"]
    try:
        d["fg"] = _foreground()
    except Exception:
        d["fg"] = ""
    try:
        prev = _LAST_MUSIC.get("v")
        cur = d.get("music")
        if cur and prev is False:
            p = str(d.get("fg") or "")
            _EDGE.update({"t": d.get("t"), "fg": p,
                          "label": _app_name(p) if p else ""})
        _LAST_MUSIC["v"] = cur
    except Exception:
        pass
    return d


# ============================ 聚合判定 ============================

def _app_name(pkg):
    """包名 → 应用名（失败回空串，只用于日志可读性）。"""
    if not pkg:
        return ""
    cache = _J.setdefault("app_name", {})
    if pkg in cache:
        return cache[pkg]
    name = ""
    try:
        ctx = _ctx()
        pm = ctx.getPackageManager()
        info = pm.getApplicationInfo(pkg, 0)
        name = str(pm.getApplicationLabel(info))
    except Exception:
        pass
    if len(cache) < 200:
        cache[pkg] = name
    return name


def duration_of(path, rate=16000):
    """裸 PCM 段时长：16bit 单声道，字节数 / (rate*2)。"""
    try:
        return max(0.0, float(os.path.getsize(path)) / float(rate * 2))
    except Exception:
        return 0.0


def classify(t0=None, t1=None):
    """按时间窗聚合采样，返回 tag=device/ambient/unknown 及明细。"""
    t1 = float(t1 if t1 is not None else time.time())
    t0 = float(t0 if t0 is not None else t1 - 5.0)
    with _LOCK:
        rows = [r for r in _BUF if t0 <= float(r.get("t") or 0.0) <= t1]
    out = {"t0": round(t0, 3), "t1": round(t1, 3), "samples": len(rows),
           "tag": "unknown", "usage": _ST["usage"]}
    if rows:
        music = sum(1 for r in rows if r.get("music")) / float(len(rows))
        apps = []
        for r in rows:
            p = str(r.get("fg") or "")
            if p and p not in apps:
                apps.append(p)
        out["music_ratio"] = round(music, 3)
        out["players_max"] = max([int(r.get("players") or 0) for r in rows] or [0])
        out["apps"] = apps[:6]
        out["apps_label"] = {p: _app_name(p) for p in apps[:6]}
        out["tag"] = "device" if music >= DEVICE_RATIO else "ambient"
    with _LOCK:
        _ST["tag_counts"][out["tag"]] = int(_ST["tag_counts"].get(out["tag"], 0)) + 1
    return out


# ============================ 采样线程 ============================

def _loop(gen):
    while True:
        with _LOCK:
            if _ST["gen"] != gen or not _ST["running"]:
                return
        d = sample()
        with _LOCK:
            _BUF.append(d)
            _ST["samples"] += 1
            _ST["last"] = d
        time.sleep(SAMPLE_S)


def start():
    """开始后台采样（只在录音会话期间调用；重复调用幂等）。"""
    with _LOCK:
        if _ST["running"]:
            return status()
        _ST["running"] = True
        _ST["gen"] += 1
        gen = _ST["gen"]
        _BUF.clear()
        t = threading.Thread(target=_loop, args=(gen,), name="audio-src", daemon=True)
        _ST["thread"] = t
    t.start()
    _usage_allowed()
    return status()


def stop():
    with _LOCK:
        _ST["running"] = False
        _ST["gen"] += 1
        _ST["thread"] = None
    return status()


def status():
    with _LOCK:
        return {
            "ok": True,
            "running": _ST["running"],
            "samples": _ST["samples"],
            "buffered": len(_BUF),
            "errors": _ST["errors"],
            "last_error": _ST["last_error"],
            "usage": _ST["usage"],
            "tag_counts": dict(_ST["tag_counts"]),
            "last": dict(_ST["last"]),
        }


def music_now():
    """当前是否有媒体外放；失败返回 None（未知）。供 longrec 门控用。"""
    try:
        return bool(_am().isMusicActive())
    except Exception:
        return None


def recent_apps(minutes=10.0, limit=8):
    """最近 N 分钟内进过前台的应用（UsageStats），按最后活跃倒序。"""
    out = []
    if _usage_allowed() == "denied":
        return out
    try:
        usm = _usm()
        now_ms = int(time.time() * 1000)
        ev = usm.queryEvents(now_ms - int(minutes * 60000), now_ms)
        if "Ev" not in _J:
            _J["Ev"] = _J["jclass"]("android.app.usage.UsageEvents$Event")
        e = _J["Ev"]()
        last = {}
        while ev.hasNextEvent():
            ev.getNextEvent(e)
            if int(e.getEventType()) in (1, 2):
                p = str(e.getPackageName() or "")
                if p:
                    last[p] = max(last.get(p, 0), int(e.getTimeStamp()))
        for p, ms in sorted(last.items(), key=lambda kv: -kv[1])[:limit]:
            out.append({"pkg": p, "label": _app_name(p), "ts_ms": ms,
                        "ago_s": round((now_ms - ms) / 1000.0, 1)})
    except Exception:
        pass
    return out


def sounding(log=True):
    """探测「现在手机在发声的 App」——非 root 下的最优解，带置信度与依据。"""
    d = sample()
    out = {"t": d.get("t"), "music": d.get("music"), "players": d.get("players"),
           "media": d.get("media"), "fg": d.get("fg", ""),
           "fg_label": _app_name(d.get("fg") or ""),
           "usage": _ST["usage"], "edge": dict(_EDGE),
           "recent": recent_apps(10.0)}
    apps, why = [], []
    conf = "none"
    if d.get("music"):
        conf = "low"
        if out["fg"]:
            apps.append(out["fg"])
            why.append("前台是 %s，且当前在放媒体音" % (out["fg_label"] or out["fg"]))
            conf = "mid"
        e = _EDGE
        try:
            fresh = e.get("t") and (float(d["t"]) - float(e["t"])) <= 90.0
        except Exception:
            fresh = False
        if fresh and e.get("fg") and e["fg"] not in apps:
            apps.append(e["fg"])
            why.append("外放起点（%ds 前）的前台是 %s"
                       % (int(float(d["t"]) - float(e["t"])), e.get("label") or e["fg"]))
            conf = "mid"
        for r in out["recent"]:
            if r["pkg"] not in apps and r["ago_s"] <= 120:
                apps.append(r["pkg"])
    out.update({
        "apps": apps,
        "apps_label": {p: _app_name(p) for p in apps},
        "confidence": conf,
        "reasons": why,
        "note": "非 root：系统把播放器 uid/pid 匿名化为 -1，只能按 isMusicActive + 前台/最近活跃推断",
    })
    if log and d.get("music"):
        try:
            ddir = os.path.dirname(_PROBE_LOG)
            if not os.path.isdir(ddir):
                os.makedirs(ddir)
            if os.path.exists(_PROBE_LOG) and os.path.getsize(_PROBE_LOG) > 2 * 1024 * 1024:
                os.replace(_PROBE_LOG, _PROBE_LOG + ".1")
            with open(_PROBE_LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(out, ensure_ascii=False) + "\n")
        except Exception:
            pass
    return out


snapshot = sample  # RPC/文档用的别名（sample 是内部名）
