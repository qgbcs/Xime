# @pkg 模块：对外入口（build_view / RPC）
from .base import _ACTIVE, _log, _post, _toast, _trace, json  # @pkg
from .call import (attach_surfaces, _connect_by_topic,  # @pkg
                   hangup, _endpoint_info, listen, set_cam,  # @pkg
                   set_dual, set_hook, set_media, set_name, set_own,  # @pkg
                   set_peer_state, set_ui_hook,  # @pkg
                   snapshot, start_call, toggle_mute, toggle_speaker)  # @pkg
from .bridge import pin_shortcut  # @pkg
from .page import _Page  # @pkg
from .ui import _key_class  # @pkg
# @pkg 分隔线（组装时整行剔除）
import threading
import time

_RECORD = "android.permission.RECORD_AUDIO"
_CAMERA = "android.permission.CAMERA"
_REQ_CODE = 0x5254

_LAUNCH = {"at": 0.0}


# ============================================================ 宿主页面

def _granted(context, perm):
    try:
        return bool(context.checkSelfPermission(perm) == 0)
    except Exception:
        return True


def _ensure_permissions(context):
    need = []
    if not _granted(context, _RECORD):
        need.append(_RECORD)
    if not _granted(context, _CAMERA):
        need.append(_CAMERA)
    if not need:
        return True
    try:
        context.requestPermissions(need, _REQ_CODE)
    except Exception as error:
        _log("requestPermissions", error)
    return False


def _install_back_handler(context, page):
    try:
        root = page.root
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(_key_class()(page._on_key))
        root.requestFocus()
    except Exception as error:
        _log("install back handler", error)


def _apply_task_label(context, label="RTC 通话"):
    try:
        from android.app import ActivityManager
        context.setTaskDescription(ActivityManager.TaskDescription(str(label)))
    except Exception as error:
        _log("task label", error)


def _listen_bg():
    """listen 会 bind UDP / 读网卡：不能在主线程直接跑（NetworkOnMainThread）。"""
    try:
        listen(True)
    except Exception as error:
        _log("listen", error)


def build_view(context=None, args="{}"):
    """FeedbackActivity.onCreate 主线程调用：只建 View，网络/发现全在后台。

    宿主按 intent 里的 python_func 名字回调，签名是 (activity[, args])；
    多接一个 args 是为了两种调用方式都不会 TypeError。
    """
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _install_back_handler(context, page)
    set_hook(page.refresh)
    set_ui_hook(_ensure_page)
    _ensure_permissions(context)
    threading.Thread(target=_listen_bg, name="rtc-listen", daemon=True).start()
    page.render()
    _apply_task_label(context)
    return page.root


def release_page(context=None):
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


def init(files_dir=None):
    set_ui_hook(_ensure_page)
    _start_cold_watch()
    return True


_COLD = {"started": False}


def _start_cold_watch():
    """模块一被装载就开始盯快捷方式 intent（宿主不一定调用 init）。"""
    if _COLD["started"]:
        return
    _COLD["started"] = True
    try:
        threading.Thread(target=_cold_start_open, name="rtc-cold", daemon=True).start()
    except Exception as error:
        _log("cold start thread", error)


def _current_activity():
    """取当前 Activity 实例（反射 ActivityThread），失败返回 None。"""
    try:
        from java import jclass
        cls = jclass("android.app.ActivityThread")
        thread = cls.currentActivityThread()
        if thread is None:
            return None
        field = cls.getClass().getDeclaredField("mActivities")
        field.setAccessible(True)
        records = field.get(thread)
        if records is None:
            return None
        iterator = records.values().iterator()
        while iterator.hasNext():
            record = iterator.next()
            if record is None:
                continue
            getter = record.getClass().getDeclaredField("activity")
            getter.setAccessible(True)
            activity = getter.get(record)
            if activity is not None:
                return activity
    except Exception as error:
        _log("current activity", error)
    return None


def _cold_start_open():
    """桌面图标启动：MainActivity 不认 python_module，只能自己读 intent 再拉起页面。

    输入法进程常驻，点图标多半只是 onNewIntent，所以这里不只在启动时查一次，
    而是低频盯着主界面的 intent；命中后清掉 extra，避免反复弹。
    能力属边缘功能：读不到就保持原样（停在输入法主界面），不影响主流程。
    """
    misses = 0
    while misses < 6:
        try:
            time.sleep(2.5)
            activity = _current_activity()
            if activity is None:
                misses += 1
                continue
            misses = 0
            if not _COLD.get("seen"):
                _COLD["seen"] = True
                _trace("cold watch alive: %s" % activity.getClass().getSimpleName())
            intent = activity.getIntent()
            if intent is None:
                continue
            if str(intent.getStringExtra("python_module") or "") != "feature_rtc":
                continue
            intent.removeExtra("python_module")
            _launch_host("feature_rtc", front=True)
        except Exception as error:
            misses += 1
            _log("cold start", error)


def on_activity_result(context, request_code, result_code, data):
    try:
        if int(request_code) != _REQ_CODE:
            return None
        page = _ACTIVE.get("page")
        if page is not None:
            page.render()
        if _granted(context, _RECORD):
            threading.Thread(target=_listen_bg, name="rtc-listen", daemon=True).start()
    except Exception as error:
        _log("on_activity_result", error)
    return None


# ============================================================ RPC

def _rpc(payload):
    return json.dumps(payload, ensure_ascii=False)


def _page_visible():
    """宿主页面是否真正在前台可见。

    不能用 SurfaceView 的 Surface 判断：待命态下远端视图是隐藏的，
    Surface 本来就不存在。用 window 的可见性才准：
    按 HOME / 被其它应用盖住时 getWindowVisibility() 不是 View.VISIBLE(0)。
    """
    page = _ACTIVE.get("page")
    if page is None:
        return False
    try:
        ctx = getattr(page, "context", None)
        if ctx is None:
            return False
        return int(ctx.getWindow().getDecorView().getWindowVisibility()) == 0
    except Exception:
        return False


def _ensure_page():
    """保证宿主页面在前台（有 Surface 才能出图）。"""
    if _page_visible():
        return True
    now = time.time()
    if now - float(_LAUNCH.get("at") or 0.0) < 3.0:
        return False
    _LAUNCH["at"] = now
    had = _ACTIVE.get("page") is not None
    return _launch_host("feature_rtc", front=had)


_HOST_CLS = "com.kingzcheung.xime.ui.feedback.FeedbackActivity"
_HOST_LABEL = "RTC 通话"


def _host_class(application):
    """用应用自己的 ClassLoader 取宿主类（boot loader 看不到宿主类）。"""
    return application.getClassLoader().loadClass(_HOST_CLS)


def _prune_host_live(app_cls):
    """清掉宿主单实例表里的失效项。

    宿主 `FeedbackActivity.live` 是 `HashMap<module, WeakReference<Activity>>`：
    进程还活着、Activity 已销毁时残留的键会让下一次 start() 认为「页面已在」，
    于是把新 Activity 立刻 finish 掉（图标只弹「已执行」，屏幕什么都不出）。
    """
    try:
        field = app_cls.getDeclaredField("live")
        field.setAccessible(True)
        live = field.get(None)
        if live is None:
            return
        dead = []
        for key in live.keySet().toArray():
            ref = live.get(key)
            alive = ref is not None and ref.get() is not None
            if alive:
                try:
                    alive = not ref.get().isFinishing()
                except Exception:
                    alive = True
            if not alive:
                dead.append(key)
        for key in dead:
            live.remove(key)
        if dead:
            _log("launch host", "cleared host live: %s" % ",".join([str(k) for k in dead]))
    except Exception as error:
        _log("launch host", error)


def _launch_host(module="feature_rtc", front=False):
    try:
        from android.app import ActivityThread

        application = ActivityThread.currentApplication()
        if application is None:
            return False
        app_cls = _host_class(application)
        _prune_host_live(app_cls)
        # 走宿主公开入口：它自己拼 xime://feature/<module> 的 data、
        # python_module/label 两个 extra 和 CLEAR_TASK 旗标，签名不会随版本漂。
        companion = app_cls.getDeclaredField("Companion")
        companion.setAccessible(True)
        companion.get(None).start(application, module, _HOST_LABEL)
        return True
    except Exception as error:
        _log("launch host", error)
    try:
        # 兜底：宿主接口变了就直接拼 Intent（data 不能少，宿主按 Uri 判模块）。
        from android.app import ActivityThread
        from android.content import Intent
        from android.net import Uri

        application = ActivityThread.currentApplication()
        app_cls = _host_class(application)
        intent = Intent(application, app_cls)
        # NEW_TASK|CLEAR_TASK，和宿主 start() 保持一致；REORDER_TO_FRONT 用于拉回首页
        intent.addFlags(0x10000000 | 0x8000000 | (0x20000 if front else 0))
        intent.setData(Uri.parse("xime://feature/" + module))
        intent.putExtra("python_module", module)
        intent.putExtra("python_module_label", _HOST_LABEL)
        application.startActivity(intent)
        return True
    except Exception as error:
        _log("launch host", error)
        return False


def state():
    return _rpc(snapshot())


def metrics():
    """RPC：一行拿到全部指标（编码/解码/网络/jitter/丢包/队列）。"""
    snap = snapshot()
    st = snap.get("stats") or {}
    v0 = st.get("video0") or {}
    v1 = st.get("video1") or {}
    return _rpc({
        "ok": True, "state": snap.get("state"), "media": snap.get("media"),
        "cam": snap.get("cam"), "dual": snap.get("dual"),
        "elapsed": snap.get("elapsed"),
        "encMs": v0.get("encMs", -1), "decMs": v0.get("decMs", -1),
        "encMs2": v1.get("encMs", -1), "decMs2": v1.get("decMs", -1),
        "rttMs": st.get("rttMs", -1), "jitterMs": st.get("jitterMs", -1),
        "rxFrames": st.get("rxFrames", 0), "rxLost": st.get("rxLost", 0),
        "queue": st.get("queue", 0), "underruns": st.get("underruns", 0),
        "drops": st.get("drops", 0), "rxAgeMs": st.get("rxAgeMs", -1),
        "streams": snap.get("streams") or {},
        "videoError": snap.get("videoError") or {},
        "listening": snap.get("listening"), "port": snap.get("port"),
    })


def selfcheck():
    """RPC：桥 / 权限 / 网络自检（不发起通话）。"""
    from .bridge import caps, version  # @pkg
    try:
        c = caps()
    except Exception as error:
        c = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    snap = snapshot()
    return _rpc({"ok": bool(c.get("ok")), "tag": version(), "caps": c,
                 "listen": snap.get("listening"), "port": snap.get("port"),
                 "name": snap.get("name"), "state": snap.get("state")})


def open_rtc(wait=8.0):
    """RPC：打开通话页（不发起通话）；页面在后台时拉回前台。"""
    if _page_visible():
        return _rpc({"ok": True, "launched": False})
    had = _ACTIVE.get("page") is not None
    if not _launch_host("feature_rtc", front=had):
        return _rpc({"ok": False, "error": "launch_failed"})
    return _rpc({"ok": True, "launched": True})


def call(ip, port=0, name="", media="video", cam=0, dual=0):
    """RPC：一条命令建连并立即开始语音/视频；对端零操作自动接听。"""
    _ensure_page()
    return _rpc(start_call(ip, port, name, media, int(cam or 0), bool(int(dual or 0))))


def hangup_call(reason=""):
    return _rpc(hangup(reason))


def media(kind):
    return _rpc(set_media(kind))


def camera(cam):
    return _rpc(set_cam(int(cam or 0)))


def dual(on=1):
    return _rpc(set_dual(bool(int(on or 0))))


def mute():
    return _rpc(toggle_mute())


def speaker():
    return _rpc(toggle_speaker())


def set_listen(on=True):
    return _rpc(listen(bool(on)))


def set_device_name(name):
    return _rpc(set_name(name))


def peers():
    snap = snapshot()
    return _rpc({"ok": True, "peers": snap.get("peers") or [], "ips": snap.get("ips") or []})


def surfaces():
    """调试用：把当前 Surface 状态回一份（判断黑屏是没 Surface 还是没解码）。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False, "error": "页面未打开"})
    out = {"ok": True, "remote0": False, "remote1": False, "preview": False,
           "preview1": False}
    for key, view in (("remote0", page.remote0), ("remote1", page.remote1),
                      ("preview", page.local_sv), ("preview1", page.local_sv1)):
        surface = page._surface_of(view)
        out[key] = surface is not None
        try:
            out[key + "Hash"] = 0 if surface is None else int(surface.hashCode())
        except Exception:
            out[key + "Hash"] = -1
    return _rpc(out)


def close_rtc():
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False})
    page.dispose()
    _post(page.context.finish)
    return _rpc({"ok": True})


def shortcut_open(application_context=None, args="{}"):
    """桌面图标目标：直接拉起 RTC 页面。

    ShortcutActionActivity 的回调签名是 (applicationContext, argsJson)，
    没有 Activity，所以统一交给 _launch_host 拼 Intent（extra 一个都不能少）。
    """
    return "opened" if _launch_host("feature_rtc", front=True) else "failed"


def make_icon(label="RTC 通话"):
    """固定桌面图标：点击直接进 RTC 页面。

    走内嵌 dex 的 ShortcutHelper（ShortcutManager.requestPinShortcut），
    不依赖 apk 里 RpcUiController 的新旧版本。
    """
    return pin_shortcut(label)


def host_info():
    """RPC：本机 RTC 端点（对端按 topic 直连时用）。"""
    return _rpc(_endpoint_info())


def connect_topic(topic, media="video", cam=0, dual=0):
    """RPC：按对端 MQTT topic 直连（先问端点，再 UDP 建连）。"""
    return _rpc(_connect_by_topic(topic, media, cam, bool(dual)))


def control_local(media=None, cam=None, dual=None, torch=None):
    """只控制本机采集（不改对端）。"""
    return _rpc(set_own(media, cam, dual, torch))


def control_peer(media=None, cam=None, dual=None, mute=None, torch=None):
    """只控制对端（不改本机）。mute/torch 用 True/False 单独切。"""
    return _rpc(set_peer_state(media, cam, dual, mute, torch))


# 模块装载即开始盯快捷方式（宿主可能根本不调 init）
_start_cold_watch()
