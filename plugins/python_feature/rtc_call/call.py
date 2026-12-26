# @pkg 模块：通话状态机（信令 / 保活 / 超时 / 统计轮询 / 双流摄像头）
from .base import _log, _post, _sdk_int, _trace  # @pkg
from .bridge import (audio_start, audio_stop, caps, local_ips, net_start,  # @pkg
                     net_stats, ping, poll_ctrl, send_ctrl, set_mute,  # @pkg
                     set_peer, set_speaker, set_torch, version, video_csd,  # @pkg
                     video_decode, video_start, video_stop, video_stop_cam)  # @pkg
from .discovery import _Discovery  # @pkg
from .mqttlink import shared_rpc  # @pkg
# @pkg 分隔线（组装时整行剔除）
import sys
import threading
import time
import types

# 运行时状态钉在 sys.modules 里：模块热更新时旧线程还在跑，
# 状态/线程/发现实例必须跨 reload 复用，否则旧回调找不到自己的状态。
_RT_NAME = "_xime_rtc_runtime"


def _runtime():
    mod = sys.modules.get(_RT_NAME)
    if mod is None:
        mod = types.ModuleType(_RT_NAME)
        sys.modules[_RT_NAME] = mod
    return mod


_RT = _runtime()

# 逐项补：老版本热更新上来的 _RT 可能缺新字段，不要整体 hasattr("state") 一票否决
_DEFAULTS = {
    "state": "idle",       # idle / inviting / ringing / active
    "role": "",            # caller / callee
    "media": "video",     # audio / video
    "cam": 0,              # 0 前置 1 后置（本机当前主用摄像头）
    "dual": False,         # 双流：前后摄同时推
    "peer": {},
    "name": "",
    "port": 0,
    "start_ms": 0,
    "elapsed": 0,
    "mute": False,
    "speaker": True,
    "reason": "",
    "error": "",
    "stats": {},
    "peers": [],
    "ips": [],
    "tag": "",
    "streams": {},         # {"0": {...}, "1": {...}} 已跑起来的推流
    "video_error": {},     # {"0": "camera:2"} 拉起失败原因（不自动重试）
    "peer_cam": None,      # 对端当前拍摄镜头（由它下发的 ctrl 得知）
    "peer_media": "",      # 对端当前媒体：video / audio（空=未知，按视频处理）
    "peer_dual": False,    # 对端是否双流（同上）
    "peer_mute": -1,       # 对端是否静音：-1 未知 / 0 有声音 / 1 静音
    "torch": False,        # 本机手电筒
    "peer_torch": -1,      # 对端手电筒：-1 未知 / 0 关 / 1 开
    "peer_decode": {},     # 只解码的接收路：{"1": true}（本机不推这一路但要看对端）
    "csd_sent": {},        # 每路已发给对端的 SPS/PPS
    "csd_req": {},         # 每路最后一次索要 CSD 的时间（节流用）
    "want_streams": [],
    "steps": [],           # 连接过程日志：[{t,name,ok,detail}]，失败时显示在连接页下方
    "peer_ack": {},        # 对端对我们遥控指令的最新回执（对端真实状态）
    "peer_seq": 0,         # 遥控指令序号：对端回执时原样带回
    "peer_seen": 0,        # 已收到的回执序号
}
if not hasattr(_RT, "lock"):
    _RT.lock = threading.RLock()
if not hasattr(_RT, "state"):
    _RT.state = {}
for _key, _val in _DEFAULTS.items():
    if _key not in _RT.state:
        _RT.state[_key] = _val
if not hasattr(_RT, "pump"):
    _RT.pump = {}
for _key, _val in (("on", False), ("thread", None), ("last_send", 0.0),
                   ("hook", None), ("ui", None), ("last_tick", 0),
                   ("invite_start", 0.0), ("last_ka", 0.0), ("last_ping", 0.0),
                   ("starting", []), ("active_at", 0.0)):
    if _key not in _RT.pump:
        _RT.pump[_key] = _val
if not hasattr(_RT, "disc"):
    _RT.disc = _Discovery()
if not hasattr(_RT, "surfaces"):
    _RT.surfaces = {}
for _key in ("remote0", "remote1", "preview"):
    if _key not in _RT.surfaces:
        _RT.surfaces[_key] = None

_LOCK = _RT.lock
_ST = _RT.state
_PUMP = _RT.pump
_DISC = _RT.disc
_SURF = _RT.surfaces


# ============================================================ 内部工具

def _hook():
    fn = _PUMP.get("hook")
    if fn is None:
        return
    try:
        _post(fn)
    except Exception as error:
        _log("hook", error)


def _ensure_ui():
    """被控端零操作：收到 invite 时把页面拉起来，不然没有 Surface 开不了视频。"""
    fn = _PUMP.get("ui")
    if fn is None:
        return
    try:
        _post(fn)
    except Exception as error:
        _log("ensure_ui", error)


def _device_name():
    name = str(_ST.get("name") or "")
    if name:
        return name
    try:
        name = str(caps().get("model") or "")[:24]
    except Exception:
        name = ""
    if not name:
        name = "xime"
    _ST["name"] = name
    _DISC.name = name
    return name


def _ensure_net():
    """保证 RtcNet 已绑定端口；返回本机通话端口。"""
    port = int(_ST.get("port") or 0)
    if port:
        # Java 侧静态状态可能被重置（热更新/异常停掉），探一下再决定要不要重开
        try:
            if net_stats().get("net"):
                return port
        except Exception:
            pass
        _ST["port"] = 0
    res = net_start(0)
    if not res.get("ok"):
        raise RuntimeError(res.get("error") or "网络启动失败")
    port = int(res.get("port") or 0)
    _ST["port"] = port
    _DISC.port = port
    try:
        ips = local_ips()
    except Exception:
        ips = []
    _ST["ips"] = ips
    _DISC.self_ips = set(ips)
    if ips:
        _DISC.self_ip = ips[0]
    _ST["tag"] = version()
    return port


def _start_media(media):
    res = audio_start()
    if not res.get("ok"):
        _ST["error"] = str(res.get("error") or "音频启动失败")
        _log("audio_start", res.get("error"))
        return False
    set_mute(_ST.get("mute"))
    set_speaker(_ST.get("speaker"))
    _reconcile_video()
    return True


# ============================================================ 视频流

def _stream_running():
    with _LOCK:
        return set(int(k) for k, v in (_ST.get("streams") or {}).items()
                   if v.get("running"))


def _step(name, ok=True, detail=""):
    """记一条连接过程：连接界面下方要看得到每一步和失败原因。"""
    try:
        with _LOCK:
            steps = _ST.get("steps")
            if not isinstance(steps, list):
                steps = _ST["steps"] = []
            steps.append({"t": int(time.time() * 1000), "name": str(name),
                          "ok": bool(ok), "detail": str(detail or "")[:180]})
            del steps[:-40]
    except Exception as error:
        _log("step", error)


def _clear_steps():
    with _LOCK:
        _ST["steps"] = []


def _start_stream(cam):
    """开一路：cam 同时也是流编号（0 前摄 / 1 后摄）。开相机会阻塞，一律后台。"""
    cam = 1 if int(cam) == 1 else 0
    with _LOCK:
        _ST["rebuild_at"] = time.time()
        starting = _PUMP.get("starting")
        if starting is None:
            starting = _PUMP["starting"] = []
        if cam in starting:
            return
        active = int(_ST.get("cam") or 0)
        # 主摄那一路固定把对端画面输出到 remote0（全屏主画面），副流才用 remote1。
        # 绝不能互相兜底：两个解码器往同一个 Surface 上画会直接花屏/黑屏。
        if cam == active:
            remote = _SURF.get("remote0")
        else:
            remote = _SURF.get("remote1")
        # 预览面按“哪颗镜头”选：前摄走 preview、后摄走 preview1，
        # 这样双流时前后两路各有自己的预览面，不会互抢（互抢就黑屏）。
        preview = _SURF.get("preview" if cam == 0 else "preview1")
        if preview is None:
            preview = _SURF.get("preview1" if cam == 0 else "preview")
        # 页面没摆这一路的对端画面时 remote 保持 None：只采集/编码、不建解码器。
        # 绝不能拿预览面顶替 —— 相机输出和解码输出共用一个 Surface 会互相打架。
        if preview is None:
            return
        kbps = 600 if cam == active else 300
        starting.append(cam)

    def worker():
        # 预览面只能被一个相机会话占用：如果 Python 这边只记录单流，
        # 但 Java 侧可能残留上一个镜头的会话，先全部释放再开。
        try:
            with _LOCK:
                others = [k for k, v in (_ST.get("streams") or {}).items()
                          if v.get("running") and str(k) != str(cam)]
            if preview is not None and not others:
                video_stop()
                time.sleep(0.3)
            else:
                video_stop_cam(cam)
                time.sleep(0.15)
        except Exception as error:
            _log("pre release", error)
        try:
            res = video_start(cam, preview, remote, 640, 480, 15, kbps)
        except Exception as error:
            res = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
        with _LOCK:
            try:
                _PUMP["starting"].remove(cam)
            except (ValueError, KeyError):
                pass
            streams = _ST.get("streams")
            if not isinstance(streams, dict):
                streams = _ST["streams"] = {}
            errs = _ST.get("video_error")
            if not isinstance(errs, dict):
                errs = _ST["video_error"] = {}
            key = str(cam)
            if res.get("ok"):
                streams[key] = {"cam": cam, "w": res.get("w"), "h": res.get("h"),
                                "running": True, "kbps": kbps}
                errs.pop(key, None)
                keep_torch = bool(_ST.get("torch")) and cam == 1
                _step("摄像头 %d 路" % cam, True, "%sx%s" % (res.get("w"), res.get("h")))
            else:
                keep_torch = False
                errs[key] = str(res.get("error") or "视频启动失败")
                _log("video_start", res.get("error"))
                _trace("视频 %d 路失败：%s" % (cam, errs[key]))
                _step("摄像头 %d 路" % cam, False, errs[key])
        if keep_torch:
            # 相机重开会把灯关掉：这一路起来后按原状态补拨一次
            try:
                set_torch(1, True)
            except Exception as error:
                _log("torch restore", error)
        _hook()

    try:
        threading.Thread(target=worker, name="rtc-video", daemon=True).start()
    except Exception as error:
        with _LOCK:
            try:
                _PUMP["starting"].remove(cam)
            except (ValueError, KeyError):
                pass
        _log("video thread", error)


def _stop_stream(cam):
    key = str(1 if int(cam) == 1 else 0)
    with _LOCK:
        # 换镜头/重建流期间两端都会停发，别把这段空档当成“连接中断”
        _ST["rebuild_at"] = time.time()
        streams = _ST.get("streams")
        if isinstance(streams, dict):
            streams.pop(key, None)
        errs = _ST.get("video_error")
        if isinstance(errs, dict):
            errs.pop(key, None)
        sent = _ST.get("csd_sent")
        if isinstance(sent, dict):
            sent.pop(key, None)
        marks = _ST.get("peer_decode")
        if isinstance(marks, dict):
            marks.pop(key, None)
    try:
        video_stop_cam(key)
    except Exception as error:
        _log("video_stop_cam", error)


def _reconcile_video(force=False):
    """把"想要的推流集合"和"实际在跑的集合"对齐。

    想要的：通话中且 media=video 时推主摄；dual 时前后摄一起推。
    没有 Surface（页面没画完）时不动，等 attach_surfaces 再来一次。
    """
    with _LOCK:
        state = _ST["state"]
        media = _ST["media"]
        dual = bool(_ST["dual"])
        cam = 1 if int(_ST.get("cam") or 0) == 1 else 0
        want = []
        if state == "active" and media == "video":
            want = [cam, 1 - cam] if dual else [cam]
        _ST["want_streams"] = list(want)
        running = [int(k) for k, v in (_ST.get("streams") or {}).items() if v.get("running")]
        starting = list(_PUMP.get("starting") or [])
        errs = dict(_ST.get("video_error") or {})
        surf = dict(_SURF)
        if force:
            errs = {}
            _ST["video_error"] = {}
    stopped = False
    for item in running:
        if item not in want:
            _stop_stream(item)
            stopped = True
    if stopped:
        # 切镜头时必须等旧摄像头会话真正释放，否则新会话 configure 会失败
        time.sleep(0.4)
    for item in want:
        if item in running or item in starting:
            continue
        if errs.get(str(item)):
            continue
        # 推流只需要页面已就绪（有任一 Surface）；不把“远端显示面”当推流前提，
        # 否则单推后摄时会因 remote1 不存在而永远不启动。
        if not surf:
            continue
        _start_stream(item)
    # 老机型双摄常常起不来（HAL 直接 -22）：等流真正跑起来后按“实际在跑的”
    # 再自报一次，免得对端摆出一格永远黑的画面
    with _LOCK:
        if _ST["state"] == "active":
            old = _PUMP.get("own_timer")
            if old is not None:
                old.cancel()
            timer = threading.Timer(1.2, _send_own_real)
            timer.daemon = True
            _PUMP["own_timer"] = timer
            timer.start()


def _send_own_real():
    """按真实在跑的流自报一次（相机起不来的那一路不报）。"""
    try:
        with _LOCK:
            if _ST["state"] != "active":
                return
            media = _ST["media"]
            cam = int(_ST.get("cam") or 0)
            dual = bool(_ST["dual"])
            torch = bool(_ST.get("torch"))
            running = set(int(k) for k, v in (_ST.get("streams") or {}).items()
                          if v.get("running"))
        real = 1 if (dual and 1 in running) else 0
        # 每秒 tick 都会走到这里：内容没变就别再发包，省得挤占 ctrl 通道
        sig = "%s|%s|%s|%s" % (media, cam, real, 1 if torch else 0)
        if _PUMP.get("own_sig") == sig:
            return
        _PUMP["own_sig"] = sig
        send_ctrl({"op": "own", "media": media, "cam": cam, "dual": real,
                   "torch": 1 if torch else 0})
    except Exception as error:
        _log("own report", error)


def _send_own():
    """把本机实际采集配置自报给对端。

    对端只靠这条消息知道“我这边推了几路”，否则它无法决定主画面该切几格
    （以前对端双流时，接收侧永远只摆一格，第二路收不到显示面就白推了）。
    """
    with _LOCK:
        media = _ST["media"]
        cam = int(_ST.get("cam") or 0)
        dual = bool(_ST.get("dual"))
        torch = bool(_ST.get("torch"))
    send_ctrl({"op": "own", "media": media, "cam": cam,
               "dual": 1 if dual else 0, "torch": 1 if torch else 0})


def _reply_state(seq=None):
    """收到对端遥控指令后回一条完整状态：对端界面只认这条，别靠猜。"""
    try:
        with _LOCK:
            if _ST["state"] != "active":
                return
            payload = {"op": "state",
                       "media": _ST["media"],
                       "cam": int(_ST.get("cam") or 0),
                       "dual": 1 if _ST.get("dual") else 0,
                       "mute": 1 if _ST.get("mute") else 0,
                       "torch": 1 if _ST.get("torch") else 0}
            if seq is not None:
                payload["seq"] = int(seq)
        send_ctrl(payload)
    except Exception as error:
        _log("state reply", error)


def _apply_own_report(media, cam, dual, torch=None):
    """收到对端自报：只更新“对端画面摆几格”这类显示字段，不改本机采集。"""
    with _LOCK:
        _ST["peer_media"] = str(media or "")
        _ST["peer_cam"] = 1 if int(cam) == 1 else 0
        _ST["peer_dual"] = bool(dual)
        if torch is not None:
            _ST["peer_torch"] = 1 if torch else 0
        state = _ST["state"]
    if state == "active":
        _ensure_decode()
    _hook()


def _ensure_decode():
    """保证 0/1 号引擎都在，并把对端画面绑到对应的显示面。

    接收帧是按 stream id 找同名 VideoEngine 的，本机没开这一路时对应引擎
    根本不存在，对端的包会被直接丢弃 —— 这正是“对端双流我只看得到一格”、
    “对端单推后摄我这边全黑”的根因。本机自己也在推这一路时，videoDecode
    只做显示面重绑，不会重建相机。
    """
    with _LOCK:
        if _ST["state"] != "active":
            return
        pcam = int(_ST.get("peer_cam") or 0)
        pdual = bool(_ST.get("peer_dual"))
        pmedia = str(_ST.get("peer_media") or "")
        if not pmedia:
            pmedia = str((_ST.get("peer_ack") or {}).get("media") or "")
        marks = dict(_ST.get("peer_decode") or {})
        surf0 = _SURF.get("remote0")
        surf1 = _SURF.get("remote1")
    # 本机是不是视频 与 要不要看对端画面 是两件事：本机切纯语音时对端可能仍在推
    # 视频，这时候必须照建解码器，否则屏幕全黑（“只看对方”是常见用法）。
    if pmedia and pmedia != "video":
        return
    # 引擎建过却打不开（错过 SPS/PPS、显示面失效）：清掉标记让它重建
    for idx in (0, 1):
        if not marks.get(str(idx)):
            continue
        info = (_ST.get("stats") or {}).get("video%d" % idx) or {}
        if str(info.get("error") or ""):
            marks.pop(str(idx), None)
            with _LOCK:
                mark = _ST.get("peer_decode")
                if isinstance(mark, dict):
                    mark.pop(str(idx), None)
    todo = []
    if (pdual or pcam == 0) and surf0 is not None and not marks.get("0"):
        todo.append((0, surf0))
    if (pdual or pcam == 1) and surf1 is not None and not marks.get("1"):
        todo.append((1, surf1))
    if not todo:
        return
    # 每秒都会被调一次，建失败时别每 tick 重启引擎
    now = time.time()
    if now - float(_ST.get("decode_at") or 0.0) < 2.0:
        return
    _ST["decode_at"] = now
    for idx, surface in todo:
        try:
            res = video_decode(idx, surface)
        except Exception as error:
            _log("video_decode", error)
            continue
        with _LOCK:
            if res.get("ok"):
                mark = _ST.get("peer_decode")
                if not isinstance(mark, dict):
                    mark = _ST["peer_decode"] = {}
                mark[str(idx)] = True
            else:
                _log("video_decode", res.get("error"))
        if res.get("ok"):
            # 对端只在 CSD 变化时发一次 vcfg；我们建引擎晚一步就永久错过，
            # 解码器没有 SPS/PPS 会一直打不开（画面黑/停在最后一帧）
            _request_csd(idx)


def _request_csd(idx):
    """向对端要一次这一路的 SPS/PPS（最多 3 秒一次，避免抖动时刷屏）。"""
    key = str(idx)
    req = _ST.get("csd_req")
    if not isinstance(req, dict):
        req = _ST["csd_req"] = {}
    now = time.time()
    if now - float(req.get(key) or 0.0) < 3.0:
        return
    req[key] = now
    send_ctrl({"op": "csdreq", "cam": int(idx)})


def attach_surfaces(remote0=None, remote1=None, preview=None, preview1=None):
    """页面把 SurfaceView 的 Surface 交上来（跨热更新保存在 _RT 里）。

    preview=前摄预览面，preview1=后摄预览面：双流时两路采集各用各的预览面。
    """
    changed = False
    preview_new = False
    for key, value in (("remote0", remote0), ("remote1", remote1),
                       ("preview", preview), ("preview1", preview1)):
        if value is not None and _SURF.get(key) is not value:
            if key in ("preview", "preview1"):
                preview_new = True
            _SURF[key] = value
            changed = True
    if changed:
        # 显示面换了（页面重建/切格）：解码器得重绑，否则一直往旧 Surface 上画
        with _LOCK:
            _ST["peer_decode"] = {}
            running = [int(k) for k, v in (_ST.get("streams") or {}).items()
                       if v.get("running")]
        if preview_new:
            # 预览面只有重开相机会话才会画上去，正跑的那几路先停掉再起
            for item in running:
                _stop_stream(item)
        _reconcile_video()
        _ensure_decode()
    return {"ok": True, "changed": changed}


def detach_surfaces():
    _SURF["remote0"] = None
    _SURF["remote1"] = None
    _SURF["preview"] = None
    _SURF["preview1"] = None
    _reconcile_video()
    for item in (0, 1):
        _stop_stream(item)
    try:
        video_stop()
    except Exception as error:
        _log("video_stop", error)
    return {"ok": True}


def _reset(reason=""):
    audio_stop()
    detach_surfaces()
    with _LOCK:
        _ST["state"] = "idle"
        _ST["role"] = ""
        _ST["peer"] = {}
        _ST["start_ms"] = 0
        _ST["elapsed"] = 0
        _ST["reason"] = str(reason or "")
        _ST["stats"] = {}
        # 媒体形态必须复位：否则下一通电话会沿用上一通的双流/后摄
        _ST["media"] = "video"
        _ST["cam"] = 0
        _ST["dual"] = False
        _ST["streams"] = {}
        _ST["video_error"] = {}
        _ST["csd_sent"] = {}
        _ST["want_streams"] = []
        _ST["peer_cam"] = None
        _ST["peer_dual"] = False
        _ST["peer_mute"] = -1
        _ST["peer_decode"] = {}
        _ST["peer_media"] = ""
        _ST["rebuild_at"] = 0.0
    _PUMP["starting"] = []
    _PUMP["active_at"] = 0.0
    _PUMP["own_sig"] = ""
    if reason:
        # 失败/断开的原因留在连接页日志里，别只剩一行“待命”
        _step("连接结束", False, reason)
    # 挂断顺手关灯：灯是硬件状态，不关会一直亮着耗电
    if bool(_ST.get("torch")):
        set_torch(1, False)
        with _LOCK:
            _ST["torch"] = False
            _ST["peer_torch"] = -1
    _hook()


# ============================================================ 对外操作

def set_hook(fn):
    _PUMP["hook"] = fn


def set_ui_hook(fn):
    """api.py 注册：收到来电时用它把宿主页面拉起来。"""
    _PUMP["ui"] = fn


def set_name(name):
    name = str(name or "")[:24]
    if not name:
        return {"ok": False, "error": "名字不能为空"}
    with _LOCK:
        _ST["name"] = name
    _DISC.name = name
    return {"ok": True, "name": name}


def listen(on=True):
    """启/停 UDP 监听。页面不再暴露开关，完全由 RPC/启停控制。"""
    on = bool(on)
    with _LOCK:
        if on:
            try:
                port = _ensure_net()
            except Exception as error:
                _log("listen", error)
                return {"ok": False, "error": str(error)}
            _device_name()
            _DISC.start()
            if not _PUMP["on"]:
                _PUMP["on"] = True
                t = threading.Thread(target=_pump_loop, name="rtc-pump")
                t.setDaemon(True)
                _PUMP["thread"] = t
                t.start()
            return {"ok": True, "port": port, "listening": True}
        _PUMP["on"] = False
        _DISC.stop()
        if _ST["state"] != "idle":
            _reset("已停止监听")
        return {"ok": True, "listening": False}


def _endpoint_info():
    """RPC：本机 RTC 端点（ip/port/name），供对端按 topic 直连。"""
    snap = snapshot()
    ips = [str(item) for item in (snap.get("ips") or [])]
    ip = ""
    for item in ips:
        if (item.startswith("192.168.") or item.startswith("10.")
                or item.startswith("172.")):
            ip = item
            break
    if not ip and ips:
        ip = ips[0]
    return {"ok": True, "ip": ip, "port": int(snap.get("port") or 0),
            "name": str(snap.get("name") or ""),
            "listening": bool(snap.get("listening"))}


def _endpoint_of(result):
    """从对端 RPC 回包的 stdout 里取出 host_info。"""
    import json
    if not isinstance(result, dict):
        return None, "RPC 回包格式异常"
    stdout = str(result.get("stdout") or "")
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("ok"):
            return data, ""
    return None, str(result.get("error") or "对端没有返回端点信息")


def _connect_by_topic(topic, media="video", cam=0, dual=False):
    """按对端 MQTT topic 直连：先问端点，再走 UDP 建连（对端零操作）。"""
    topic = str(topic or "").strip()
    if not topic:
        return {"ok": False, "error": "topic 为空"}
    with _LOCK:
        if _ST["state"] != "idle":
            return {"ok": False, "error": "当前正在通话"}
    _clear_steps()
    _step("开始连接", True, topic)
    result = shared_rpc(topic, "import feature_rtc as m\nprint(m.host_info())", timeout=10.0)
    info, error = _endpoint_of(result)
    if info is None:
        _step("查询对端端点", False, error)
        return {"ok": False, "error": error}
    ip = str(info.get("ip") or "")
    port = int(info.get("port") or 0)
    _step("查询对端端点", bool(ip and port > 0), "%s:%s" % (ip or "无 IP", port))
    if not ip or port <= 0:
        return {"ok": False, "error": "对端未监听（%s）" % (ip or "无 IP")}
    return start_call(ip, port, str(info.get("name") or ""), media, cam, dual)


def start_call(ip, port=0, name="", media="video", cam=0, dual=False):
    """发起方一条 RPC 建连：发 invite，对端自动接听，接通即出图。"""
    ip = str(ip or "").strip()
    if not ip:
        return {"ok": False, "error": "对端地址为空"}
    with _LOCK:
        if _ST["state"] != "idle":
            return {"ok": False, "error": "当前正在通话"}
    try:
        _ensure_net()
    except Exception as error:
        return {"ok": False, "error": str(error)}
    if not port:
        for item in _DISC.snapshot():
            if item.get("ip") == ip:
                port = int(item.get("port") or 0)
                name = name or item.get("name") or ""
                break
    port = int(port or 0)
    if port <= 0:
        return {"ok": False, "error": "不知道对端通话端口（请让对端先在线）"}
    res = set_peer(ip, port)
    if not res.get("ok"):
        _step("设置对端地址", False, res.get("error") or "设置对端失败")
        return {"ok": False, "error": res.get("error") or "设置对端失败"}
    _step("设置对端地址", True, "%s:%s" % (ip, port))
    media = "video" if str(media) == "video" else "audio"
    cam = 1 if int(cam or 0) == 1 else 0
    with _LOCK:
        _ST.update({"state": "inviting", "role": "caller", "media": media,
                    "cam": cam, "dual": bool(dual),
                    "peer": {"name": name or ip, "ip": ip, "port": port},
                    "reason": "", "error": "", "start_ms": 0, "elapsed": 0,
                    "streams": {}, "video_error": {}, "csd_sent": {}})
    _PUMP["last_send"] = 0.0
    _PUMP["invite_start"] = time.time()
    _send_invite()
    _step("发出呼叫", True, "%s 路 · 灯%s" % ("双" if dual else ("后" if cam else "前"),
                                          "开" if _ST.get("torch") else "关"))
    # 发起方自己先把麦克风开起来：对端 auto-answer 回来就能直接出声
    if not _start_media("audio"):
        _step("本机音频", False, _ST.get("error"))
        _reset("音频初始化失败")
        return {"ok": False, "error": _ST.get("error")}
    _hook()
    return {"ok": True, "port": port}

def _send_invite():
    with _LOCK:
        media = _ST["media"]
        cam = int(_ST.get("cam") or 0)
        dual = bool(_ST.get("dual"))
    send_ctrl({"op": "invite", "name": _device_name(), "media": media,
               "cam": cam, "dual": 1 if dual else 0, "ver": 2})
    _PUMP["last_send"] = time.time()


def answer():
    with _LOCK:
        if _ST["state"] not in ("ringing", "inviting"):
            return {"ok": False, "error": "当前没有来电"}
        peer = dict(_ST["peer"] or {})
        media = _ST["media"]
        _ST["role"] = "callee"
    if not peer.get("ip"):
        return {"ok": False, "error": "来电地址丢失"}
    try:
        _ensure_net()
    except Exception as error:
        return {"ok": False, "error": str(error)}
    res = set_peer(peer["ip"], peer["port"])
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error") or "设置对端失败"}
    send_ctrl({"op": "accept", "name": _device_name(), "media": media})
    ok = _start_media(media)
    with _LOCK:
        _ST["state"] = "active" if ok else "idle"
        _ST["start_ms"] = int(time.time() * 1000)
        _ST["elapsed"] = 0
        _ST["active_at"] = time.time()
    _reconcile_video()
    if ok:
        # 被叫也要自报“我推了哪几路”，否则发起方只摆一格、看不到我这里第二路
        _send_own()
    _hook()
    return {"ok": ok, "error": "" if ok else _ST.get("error")}


def reject():
    send_ctrl({"op": "reject", "name": _device_name()})
    _reset("已拒接")
    return {"ok": True}


def hangup(reason=""):
    try:
        send_ctrl({"op": "bye", "reason": str(reason or "")})
    except Exception as error:
        _log("bye", error)
    _reset(reason or "已挂断")
    return {"ok": True}


def toggle_mute():
    with _LOCK:
        _ST["mute"] = not bool(_ST["mute"])
        mute = _ST["mute"]
    set_mute(mute)
    _hook()
    return {"ok": True, "mute": mute}


def toggle_speaker():
    with _LOCK:
        _ST["speaker"] = not bool(_ST["speaker"])
        speaker = _ST["speaker"]
    set_speaker(speaker)
    _hook()
    return {"ok": True, "speaker": speaker}


def set_media(media):
    """视频/语音切换（只有发起方该调，对端收到 ctrl 跟随）。"""
    media = "video" if str(media) == "video" else "audio"
    with _LOCK:
        _ST["media"] = media
        state = _ST["state"]
    if state == "active":
        send_ctrl({"op": "media", "media": media})
    _reconcile_video(force=True)
    _hook()
    return {"ok": True, "media": media}


def set_cam(cam):
    """切前后摄（cam 0 前 / 1 后），对端跟着切它自己的拍摄镜头。"""
    cam = 1 if int(cam or 0) == 1 else 0
    with _LOCK:
        old = 1 if int(_ST.get("cam") or 0) == 1 else 0
        _ST["cam"] = cam
        state = _ST["state"]
        dual = bool(_ST["dual"])
    if state == "active" and old != cam:
        send_ctrl({"op": "cam", "cam": cam})
        if dual:
            # 预览窗要换到另一颗：两路都得重开一次
            _stop_stream(old)
            _stop_stream(cam)
    _reconcile_video()
    _hook()
    return {"ok": True, "cam": cam}


def set_dual(on):
    """双流：前后摄同时推，双方都能同时看到对端两颗摄像头。"""
    on = bool(on)
    with _LOCK:
        _ST["dual"] = on
        state = _ST["state"]
    if state == "active":
        send_ctrl({"op": "dual", "on": 1 if on else 0})
    _reconcile_video(force=True)
    _hook()
    return {"ok": True, "dual": on}


def _apply_peer_state(media=None, cam=None, dual=None, mute=None):
    """对端（发起方）下发的媒体配置：只应用，不再回发 ctrl，避免乒乓。"""
    with _LOCK:
        if mute is not None:
            _ST["peer_mute"] = 1 if mute else 0
        if media is not None:
            _ST["media"] = "video" if str(media) == "video" else "audio"
        if cam is not None:
            _ST["cam"] = 1 if int(cam) == 1 else 0
        if dual is not None:
            _ST["dual"] = bool(dual)
    if mute is not None:
        # 对端遥控静音：本机状态也要跟着改，否则 UI/快照仍显示“有声音”
        with _LOCK:
            _ST["mute"] = bool(mute)
        try:
            set_mute(bool(mute))
        except Exception as error:
            _log("peer mute", error)
    _reconcile_video(force=True)
    # 采集被遥控改过了，回一条自报让对方知道我现在真实推哪几路
    _send_own()
    _hook()


# ============================================================ 信令处理

def _peer_addr():
    peer = _ST.get("peer") or {}
    return str(peer.get("ip") or ""), int(peer.get("port") or 0)


def _from_peer(strict_port=True):
    """当前这包 ctrl 是否来自本次通话的对端。"""
    st = _ST.get("stats") or {}
    ip = str(st.get("ctrlFromIp") or "")
    port = int(st.get("ctrlFromPort") or 0)
    pip, pport = _peer_addr()
    if not ip or not pip:
        return True
    if ip != pip:
        return False
    if strict_port and pport and port and pport != port:
        return False
    return True


def _on_ctrl(msg):
    op = str(msg.get("op") or "")
    name = str(msg.get("name") or "")
    media = "video" if str(msg.get("media")) == "video" else "audio"
    cam = 1 if int(msg.get("cam") or 0) == 1 else 0
    dual = bool(int(msg.get("dual") or 0))
    with _LOCK:
        state = _ST["state"]
        role = _ST["role"]
    if op == "ka":
        return
    if op == "invite":
        if state == "ringing":
            return          # 主叫每 0.8s 重发一次，直接忽略
        if state == "inviting":
            return          # 双方同时互呼：不互相踩，谁先接通算谁
        if state == "active":
            if not _from_peer(False):
                send_ctrl({"op": "busy", "name": _device_name()})
            return
        st = _ST.get("stats") or {}
        ip = str(st.get("ctrlFromIp") or "")
        port = int(st.get("ctrlFromPort") or 0)
        if not ip or port <= 0:
            _log("invite", "来电缺少源地址")
            return
        set_peer(ip, port)
        with _LOCK:
            # 发起方的 cam/dual 说的是“它自己推几路”，只能记成对端画面摆法；
            # 直接套到本机采集上会逼被叫也开双流（老机型直接 -22 失败）
            _ST.update({"state": "ringing", "role": "callee", "media": media,
                        "peer_cam": cam, "peer_dual": dual,
                        "peer": {"name": name or ip, "ip": ip, "port": port},
                        "reason": "", "error": "", "start_ms": 0, "elapsed": 0,
                        "streams": {}, "video_error": {}, "csd_sent": {},
                        "peer_decode": {}})
        _trace("来电 %s (%s:%d)" % (name, ip, port))
        _hook()
        # 被控端零操作：直接接听，并保证页面在（要有 Surface 才能出图）
        _ensure_ui()
        res = answer()
        if not res.get("ok"):
            _log("auto answer", res.get("error"))
        return
    if op == "accept":
        if state != "inviting" or role != "caller":
            return
        with _LOCK:
            _ST["media"] = media
        with _LOCK:
            _ST["state"] = "active"
            _ST["start_ms"] = int(time.time() * 1000)
            _ST["elapsed"] = 0
            _ST["active_at"] = time.time()
        _reconcile_video()
        # 接通后补一条自报：invite 里可能还是建连前的旧配置
        _send_own()
        _hook()
        return
    if op in ("reject", "busy"):
        if state == "inviting" and _from_peer(False):
            _reset("对方正在通话" if op == "busy" else "对方已拒接")
        return
    if op == "bye":
        if state != "idle" and _from_peer(False):
            _reset("对方已挂断")
        return
    if op == "media":
        if state != "active":
            return
        _apply_peer_state(media=media)
        _reply_state(msg.get("seq"))
        return
    if op == "cam":
        if state != "active":
            return
        _apply_peer_state(cam=cam)
        _reply_state(msg.get("seq"))
        return
    if op == "dual":
        if state != "active":
            return
        # 发送端用的是 "on" 字段；这里必须兼容，否则永远读成 False，
        # 对端一双流就被强制掰回单流（对端后摄黑屏的根因）
        on = msg.get("on")
        if on is None:
            on = msg.get("dual")
        _apply_peer_state(dual=bool(int(on or 0)))
        _reply_state(msg.get("seq"))
        return
    if op == "mute":
        if state != "active":
            return
        # 对端语音开关：只切静音，不动视频采集
        _apply_peer_state(mute=bool(int(msg.get("on") or 0)))
        _reply_state(msg.get("seq"))
        return
    if op == "own":
        # 对端自报“我这边推了哪几路”：只用于摆画面，不遥控本机
        _apply_own_report(media, cam, dual, msg.get("torch"))
        return
    if op == "state":
        # 对端回执：把它这一刻的真实状态整套收下来，界面只认这份
        seq = int(msg.get("seq") or 0)
        with _LOCK:
            _ST["peer_media"] = str(msg.get("media") or "")
            _ST["peer_cam"] = int(msg.get("cam") or 0)
            _ST["peer_dual"] = bool(int(msg.get("dual") or 0))
            _ST["peer_mute"] = 1 if int(msg.get("mute") or 0) else 0
            _ST["peer_torch"] = 1 if int(msg.get("torch") or 0) else 0
            _ST["peer_ack"] = {"seq": seq,
                               "media": str(msg.get("media") or ""),
                               "cam": int(msg.get("cam") or 0),
                               "dual": bool(int(msg.get("dual") or 0)),
                               "mute": bool(int(msg.get("mute") or 0)),
                               "torch": bool(int(msg.get("torch") or 0)),
                               "at": int(time.time() * 1000)}
            if seq >= int(_ST.get("peer_seen") or 0):
                _ST["peer_seen"] = seq
        _ensure_decode()
        _hook()
        return
    if op == "torch":
        if state != "active":
            return
        on = bool(int(msg.get("on") or 0))
        with _LOCK:
            _ST["torch"] = on
        res = set_torch(1, on)
        if not res.get("ok"):
            _log("peer torch", res.get("error"))
        # 回一条自报让发起方确认灯真的开了（own 不回发，不会乒乓）
        _send_own()
        _reply_state(msg.get("seq"))
        _hook()
        return
    if op == "vcfg":
        csd = str(msg.get("csd") or "")
        if csd:
            video_csd(cam, csd)
        return
    if op == "csdreq":
        # 对端刚建好只解码的引擎，要这一路的 SPS/PPS 才能打开解码器
        idx = 1 if int(msg.get("cam") or 0) == 1 else 0
        info = (net_stats() or {}).get("video%d" % idx) or {}
        csd = str(info.get("csd") or "")
        if csd:
            send_ctrl({"op": "vcfg", "cam": idx, "csd": csd})
        return


# ============================================================ 后台泵

def _pump_loop():
    while _PUMP["on"]:
        try:
            _pump_once()
        except Exception as error:
            _log("pump", error)
        time.sleep(0.1)


def _pump_once():
    st = net_stats()
    with _LOCK:
        _ST["stats"] = st if isinstance(st, dict) else {}
    for _ in range(8):
        msg = poll_ctrl()
        if not msg:
            break
        try:
            _on_ctrl(msg)
        except Exception as error:
            _log("ctrl", error)
    with _LOCK:
        state = _ST["state"]
        start_ms = int(_ST["start_ms"] or 0)
        if state == "active" and start_ms:
            _ST["elapsed"] = max(0, int(time.time() - start_ms / 1000.0))
    now = time.time()
    # 每秒给 UI 一次心跳：计时器、指标、Surface 就绪检测都靠它
    if int(now) != int(_PUMP.get("last_tick") or 0):
        _PUMP["last_tick"] = int(now)
        if state == "active":
            try:
                ping()
            except Exception:
                pass
            _reconcile_video()
            # 本机切纯语音时视频引擎会全停，但看对端的那几路解码要留住
            _ensure_decode()
        _hook()
    if state == "inviting":
        if now - float(_PUMP.get("last_send") or 0) > 0.8:
            _send_invite()
        if now - float(_PUMP.get("invite_start") or now) > 32.0:
            hangup("对方无应答")
        return
    if state == "active":
        if now - float(_PUMP.get("last_ka") or 0) > 1.0:
            _PUMP["last_ka"] = now
            send_ctrl({"op": "ka", "name": _device_name()})
        # 每路各自交换 SPS/PPS，对端才能建对应的解码器
        with _LOCK:
            want = list(_ST.get("want_streams") or [])
            sent_map = _ST.get("csd_sent")
            if not isinstance(sent_map, dict):
                sent_map = _ST["csd_sent"] = {}
            todo = []
            for item in want:
                info = (st or {}).get("video%d" % int(item)) or {}
                csd = str(info.get("csd") or "")
                if csd and sent_map.get(str(item)) != csd:
                    sent_map[str(item)] = csd
                    todo.append((int(item), csd))
        for item, csd in todo:
            send_ctrl({"op": "vcfg", "cam": item, "csd": csd})
        # 刚接通先给 4 秒宽限：这段时间收不到包很正常（对方刚开局、按键晚）
        if now - float(_ST.get("active_at") or 0) > 4.0:
            # 刚换过镜头/重建过流：两端都要停一下相机再重开，不能判成断线
            rebuilding = now - float(_ST.get("rebuild_at") or 0) < 20.0
            age = (st or {}).get("rxAgeMs", -1)
            if not rebuilding and age is not None and int(age) > 12000:
                hangup("连接中断")


# ============================================================ 快照

def snapshot():
    with _LOCK:
        out = {
            "state": _ST["state"],
            "role": _ST["role"],
            "media": _ST["media"],
            "cam": int(_ST.get("cam") or 0),
            "dual": bool(_ST.get("dual")),
            "peerCam": int(_ST.get("peer_cam") if _ST.get("peer_cam") is not None else -1),
            "peerMedia": str(_ST.get("peer_media") or ""),
            "peerDual": bool(_ST.get("peer_dual") or False),
            "peerMute": int(_ST.get("peer_mute") if _ST.get("peer_mute") is not None else -1),
            "torch": bool(_ST.get("torch")),
            "peerTorch": int(_ST.get("peer_torch") if _ST.get("peer_torch") is not None else -1),
            "peerDecode": dict(_ST.get("peer_decode") or {}),
            "peer": dict(_ST["peer"] or {}),
            "name": _ST["name"],
            "port": int(_ST["port"] or 0),
            "ips": list(_ST["ips"] or []),
            "elapsed": int(_ST["elapsed"] or 0),
            "mute": bool(_ST["mute"]),
            "speaker": bool(_ST["speaker"]),
            "reason": _ST["reason"],
            "error": _ST["error"],
            "streams": dict(_ST.get("streams") or {}),
            "videoError": dict(_ST.get("video_error") or {}),
            "wantStreams": list(_ST.get("want_streams") or []),
            "stats": dict(_ST["stats"] or {}),
            "tag": _ST["tag"],
            "steps": list(_ST.get("steps") or []),
            "peerAck": dict(_ST.get("peer_ack") or {}),
        }
    out["peers"] = _DISC.snapshot()
    out["listening"] = bool(_PUMP["on"])
    return out


def set_own(media=None, cam=None, dual=None, torch=None):
    """只改本机采集/推流，并把自己的实际配置自报给对端（不发遥控指令）。"""
    changed = False
    with _LOCK:
        if media is not None:
            _ST["media"] = "video" if str(media) == "video" else "audio"
            changed = True
        if cam is not None:
            _ST["cam"] = 1 if int(cam or 0) == 1 else 0
            changed = True
        if dual is not None:
            _ST["dual"] = bool(dual)
            changed = True
        if torch is not None:
            _ST["torch"] = bool(torch)
            changed = True
        state = _ST["state"]
    if torch is not None:
        # 闪光灯只有后摄那颗：前摄没有灯，失败也只降级成日志
        res = set_torch(1, bool(torch))
        if not res.get("ok"):
            _log("torch", res.get("error"))
    # 只拨灯不要重建视频：force 会停掉再重开相机，正在传的流会被打断
    if media is not None or cam is not None or dual is not None:
        _reconcile_video(force=True)
    if changed and state in ("active", "inviting"):
        _send_own()
    _hook()
    return {"ok": True}


def set_peer_state(media=None, cam=None, dual=None, mute=None, torch=None):
    """只让对端改（不改本机）：发起方远程控制对端摄像头/语音/闪光灯。

    每条指令带序号，对端执行完回一条完整状态（op=state）。这里最多等 1.5 秒
    拿到回执，把对端真实状态一并返回 —— 界面显示的是对端此刻的实际配置，
    不是本机的乐观猜测。
    """
    with _LOCK:
        state = _ST["state"]
    if state != "active":
        return {"ok": False, "error": "当前不在通话中"}
    with _LOCK:
        seq = int(_ST.get("peer_seq") or 0) + 1
        _ST["peer_seq"] = seq
    if media is not None:
        send_ctrl({"op": "media", "seq": seq,
                   "media": "video" if str(media) == "video" else "audio"})
    if cam is not None:
        with _LOCK:
            # 乐观记下“对端将推哪一路”：接收侧要靠它建只解码的引擎，
            # 否则对方单推后摄时这一路会被直接丢包（黑屏）
            _ST["peer_cam"] = 1 if int(cam or 0) == 1 else 0
        send_ctrl({"op": "cam", "seq": seq, "cam": 1 if int(cam or 0) == 1 else 0})
    if dual is not None:
        with _LOCK:
            _ST["peer_dual"] = bool(dual)
        send_ctrl({"op": "dual", "seq": seq, "on": 1 if dual else 0})
    if mute is not None:
        with _LOCK:
            _ST["peer_mute"] = 1 if mute else 0
        send_ctrl({"op": "mute", "seq": seq, "on": 1 if mute else 0})
    if torch is not None:
        with _LOCK:
            _ST["peer_torch"] = 1 if torch else 0
        send_ctrl({"op": "torch", "seq": seq, "on": 1 if torch else 0})
    # 界面可能刚把第二格摆出来，这里就把只解码的那一路备好
    _ensure_decode()
    _hook()
    # 等对端回执：拿到就返回它的真实状态，超时也算下发成功（但明确告诉调用方）
    deadline = time.time() + 1.5
    ack = {}
    while time.time() < deadline:
        with _LOCK:
            if int(_ST.get("peer_seen") or 0) >= seq:
                ack = dict(_ST.get("peer_ack") or {})
                break
        time.sleep(0.05)
    return {"ok": True, "acked": bool(ack), "peer": ack}
