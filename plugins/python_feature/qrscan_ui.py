"""二维码扫描（纯 Python 建界面 + 热加载 Java 引擎 dex，不改 APK）。

界面全部由 Python 调用原生 View 搭建：全屏预览 + 半透明日志面板，
面板逐帧打印「拷贝 / 解码 / 总耗时」ms，以及打开相机、建会话、首帧、
命中耗时等每一步的毫秒数。

引擎在 qrscan/java/com/qgb/qrscan/QrBridge.java（Camera2 + ZXing），
由 qrscan/build_dex.py 编译成 qrscan_dex.py 里的 base64 dex。

RPC 入口：
    import qrscan_ui as q
    q.open_page()                  # 打开页面（也可 pin_shortcut 建桌面图标）
    q.start_scan()                 # 无界面直接开扫（home 验证用）
    q.status()                     # 状态 + 计时 + 结果
    q.torch(1) / q.reset() / q.stop()
    q.pin_shortcut("二维码扫描")    # 桌面固定图标

约束（沿用 rtc_ui / ble_ui）：
- build_view 只在主线程建 View，耗时操作都在后台线程；
- 所有 JVM -> Python 回调都包 try/except，异常只写日志，绝不穿透杀进程；
- dynamic_proxy 类全进程只建一次并缓存；
- Java 侧静态状态跨热更新复用，dex 变了才换 ClassLoader（旧 dex 不删）。
"""

import json
import math
import os
import sys
import threading
import time
import types

UI_TAG = "qrscan-ui/1"
_CLASS = "com.qgb.qrscan.QrBridge"
_ACTIVITY = [None]
_MAIN = [None]
_STATE = {"page": None}
_LOG = []

_BG = "#FF0B0D10"
_INK = "#FFEDEFF3"
_MUTED = "#FF9AA3B0"
_ACCENT = "#FF33D17A"
_WARN = "#FFFFB454"

# 悬浮层：80% 半透明黑底 + 浅色字（日志/结果卡）；按钮不加任何背景
_PANEL_BG = "#BF0B0D10"
_PANEL_LINE = "#26FFFFFF"
_SHADOW = "#B0000000"

# 调试弹窗用浅色卡
_INK_DARK = "#FF16202C"
_MUTED_DARK = "#FF5A6472"

# 进程级缓存（热更新后仍复用同一批 Class / Proxy / Handler）
_CACHE_NAME = "_xime_qrscan_cache"


# ============================================================ 基础工具

def _cache():
    mod = sys.modules.get(_CACHE_NAME)
    if mod is None:
        mod = types.ModuleType(_CACHE_NAME)
        sys.modules[_CACHE_NAME] = mod
    return mod


def _app():
    try:
        from com.chaquo.python import Python
        ctx = Python.getPlatform().getApplication()
        if ctx is not None:
            return ctx
    except Exception:
        pass
    from java import jclass
    return jclass("android.app.ActivityThread").currentApplication()


def _handler():
    cache = _cache()
    handler = getattr(cache, "handler", None)
    if handler is None:
        from android.os import Handler, Looper
        handler = Handler(Looper.getMainLooper())
        cache.handler = handler
    return handler


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    _LOG.append(detail[:240])
    if len(_LOG) > 80:
        del _LOG[:40]
    try:
        from android.util import Log
        Log.e("xime-qrscan", detail[:500])
    except Exception:
        print(detail[:500])


def _run_main(fn):
    """投递到主线程执行（同一个 Runnable 代理，全进程只建一次）。"""
    try:
        from java.lang import Runnable
        from java import dynamic_proxy

        cache = _cache()
        cls = getattr(cache, "runnable_cls", None)
        if cls is None:
            class _Runnable(dynamic_proxy(Runnable)):
                def __init__(self, func=None):
                    super().__init__()
                    self.func = func

                def run(self):
                    if self.func is not None:
                        try:
                            self.func()
                        except BaseException as error:
                            _log("runnable", error)

            cls = cache.runnable_cls = _Runnable
        _handler().post(cls(fn))
    except Exception as error:
        _log("run_main", error)


def _runnable(fn):
    """取一个 Runnable 代理对象（用于 postDelayed / withEndAction）。"""
    from java.lang import Runnable
    from java import dynamic_proxy

    cache = _cache()
    cls = getattr(cache, "runnable_cls", None)
    if cls is None:
        class _Runnable(dynamic_proxy(Runnable)):
            def __init__(self, func=None):
                super().__init__()
                self.func = func

            def run(self):
                if self.func is not None:
                    try:
                        self.func()
                    except BaseException as error:
                        _log("runnable", error)

        cls = cache.runnable_cls = _Runnable
    return cls(fn)


def _touch(fn):
    """触摸代理：必须把回调的返回值透传给 Java，否则拿不到后续多指事件。"""
    from android.view import View
    from java import dynamic_proxy

    cache = _cache()
    cls = getattr(cache, "touch_cls_v2", None)
    if cls is None:
        class _Touch(dynamic_proxy(View.OnTouchListener)):
            def __init__(self, func=None):
                super().__init__()
                self.func = func

            def onTouch(self, view, event):
                try:
                    if self.func is not None:
                        return bool(self.func(view, event))
                except BaseException as error:
                    _log("touch", error)
                return False

        cls = cache.touch_cls_v2 = _Touch
    return cls(fn)


def _dp(context, value):
    try:
        density = context.getResources().getDisplayMetrics().density
    except Exception:
        density = 3.0
    return int(value * density + 0.5)


def _nav_bar(context):
    """底部导航条/手势条高度（px）。"""
    try:
        resources = context.getResources()
        ident = resources.getIdentifier("navigation_bar_height", "dimen", "android")
        if ident > 0:
            return int(resources.getDimensionPixelSize(ident))
    except Exception:
        pass
    return _dp(context, 20)


def _status_bar(context):
    """状态栏高度（px）：日志面板留出这段，避免压住电量/时间。"""
    try:
        resources = context.getResources()
        ident = resources.getIdentifier("status_bar_height", "dimen", "android")
        if ident > 0:
            return int(resources.getDimensionPixelSize(ident))
    except Exception:
        pass
    return _dp(context, 24)


def _apply_orientation(context):
    """把扫码页锁定为竖屏：系统开了自动旋转也不跟着转。

    扫码取景框、底部按钮行都是按竖屏摆的，一旦横屏整个按钮区会被取景框压住；
    纯 Python 侧调 Activity.setRequestedOrientation，不用改 Manifest、不重编 APK，
    只作用于本模块自己的 FeedbackActivity 实例，失败只记日志。
    """
    try:
        from android.content.pm import ActivityInfo
        context.setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_PORTRAIT)
    except Exception as error:
        _log("orientation", error)


def _apply_fullscreen(context):
    """沉浸式全屏：隐藏状态栏/导航栏，内容从屏幕最上沿开始（和 task_ui 一致）。"""
    try:
        from android.os import Build
        from android.view import View

        window = context.getWindow()
        decor = window.getDecorView()
        if int(Build.VERSION.SDK_INT) >= 30:
            try:
                window.setDecorFitsSystemWindows(False)
            except Exception as error:
                _log("decor fits", error)
            try:
                from java import jclass
                controller = window.getInsetsController()
                if controller is not None:
                    types = jclass("android.view.WindowInsets$Type")
                    # 状态栏保留（能看见电量/时间），只隐藏导航栏
                    controller.show(int(types.statusBars()))
                    controller.hide(int(types.navigationBars()))
                    behavior = jclass("android.view.WindowInsetsController").BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
                    controller.setSystemBarsBehavior(int(behavior))
            except Exception as error:
                _log("insets controller", error)
        flags = (int(View.SYSTEM_UI_FLAG_LAYOUT_STABLE)
                 | int(View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN)
                 | int(View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION)
                 | int(View.SYSTEM_UI_FLAG_HIDE_NAVIGATION)
                 | int(View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY))
        decor.setSystemUiVisibility(flags)
        try:
            # 状态栏透明，内容可以透到状态栏下面，但不清除图标
            window.clearFlags(0x00000400)  # 去掉 FLAG_FULLSCREEN
            # 0x04000000 是 FLAG_TRANSLUCENT_STATUS：系统会在状态栏后面糊一层灰蒙层。
            # 真正要的是 0x80000000 FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS。
            window.clearFlags(0x04000000)
            window.addFlags(0x80000000)
            window.setStatusBarColor(0x00000000)
            # 关掉系统给状态栏加的对比度蒙层，状态栏区域才真的是页面自己的背景
            window.setStatusBarContrastEnforced(False)
            window.setNavigationBarContrastEnforced(False)
        except Exception as error:
            _log("status bar color", error)
    except Exception as error:
        _log("apply fullscreen", error)


def _color(value):
    cache = _cache()
    table = getattr(cache, "colors", None)
    if table is None:
        table = cache.colors = {}
    cached = table.get(value)
    if cached is not None:
        return cached
    from android.graphics import Color
    cached = Color.parseColor(value)
    table[value] = cached
    return cached


def _round(context, color, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(color))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    return drawable


def _tv(context, text, size, color=None, bold=False, mono=False):
    from android.graphics import Typeface
    from android.widget import TextView
    view = TextView(context)
    view.setText(str(text))
    view.setTextSize(float(size))
    view.setTextColor(_color(color or _INK))
    if mono:
        try:
            view.setTypeface(Typeface.MONOSPACE)
        except Exception:
            pass
    elif bold:
        view.setTypeface(Typeface.DEFAULT_BOLD)
    return view


def _shadow(view):
    """无背景按钮靠阴影描边，压在明亮画面上也能看清。"""
    try:
        density = float(view.getResources().getDisplayMetrics().density)
        view.setShadowLayer(2.2 * density, 0.0, 0.9 * density, _color(_SHADOW))
    except Exception:
        pass


def _click(fn):
    """点击代理（全进程只建一个类）。"""
    from android.view import View
    from java import dynamic_proxy

    cache = _cache()
    cls = getattr(cache, "click_cls", None)
    if cls is None:
        class _Click(dynamic_proxy(View.OnClickListener)):
            def __init__(self, func=None):
                super().__init__()
                self.func = func

            def onClick(self, view):
                if self.func is not None:
                    try:
                        self.func(view)
                    except BaseException as error:
                        _log("click", error)

        cls = cache.click_cls = _Click
    return cls(fn)


def _toast(text):
    def show():
        try:
            from android.widget import Toast
            Toast.makeText(_app(), str(text), Toast.LENGTH_SHORT).show()
        except Exception as error:
            _log("toast", error)
    _run_main(show)


# ============================================================ dex / 引擎桥

_SIG = {
    "buildTag": (),
    "caps": ("java.lang.Object",),
    "start": ("java.lang.Object", "java.lang.Object", "int", "int"),
    "attachPreview": ("java.lang.Object",),
    "setTorch": ("int",),
    "reset": (),
    "stats": (),
    "poll": ("int",),
    "decodeBitmap": ("java.lang.Object",),
    "stop": (),
    # qrscan/5 起的相机参数控制
    "setZoom": ("int",),
    "setZoomAt": ("int", "int", "int", "int", "int"),
    "panBy": ("int", "int", "int", "int"),
    "setExposure": ("int",),
    "setFocusMode": ("int",),
    "setAggressive": ("int",),
    "focusAt": ("int", "int", "int", "int"),
    "snapshot": ("java.lang.String",),
    "decodeFile": ("java.lang.String",),
    # qrscan/11 起：Java 只提供“保留一帧 / 把保留帧编码落盘”的原语
    "setRetainHit": ("int",),
    "saveRetained": ("java.lang.String", "java.lang.String", "int"),
    "debugDump": (),
}


def _files_dir():
    try:
        import runtime_pip
        base = getattr(runtime_pip, "FILES_DIR", None)
        if base:
            return base
    except Exception:
        pass
    return str(_app().getFilesDir().getAbsolutePath())


def _dex_bytes():
    try:
        import qrscan_dex
        return qrscan_dex.dex_bytes()
    except Exception as error:
        _log("dex_bytes", error)
        return b""


def _dex_path():
    """落地 dex；文件名带 digest，避免 ART 复用旧 oat 缓存。"""
    import hashlib

    data = _dex_bytes()
    if not data:
        raise RuntimeError("qrscan dex 为空（未编入 qrscan_dex.py）")
    digest = hashlib.md5(data).hexdigest()[:8]
    directory = os.path.join(_files_dir(), "site-packages")
    if not os.path.isdir(directory):
        os.makedirs(directory)
    path = os.path.join(directory, "qrscan_%s.dex" % digest)
    if os.path.exists(path):
        try:
            if os.path.getsize(path) == len(data):
                return _seal(path)
        except Exception:
            pass
        try:
            os.chmod(path, 0o644)
        except Exception:
            pass
    with open(path, "wb") as handle:
        handle.write(data)
    # 旧 dex 不删：可能已被 ART 映射，删除有踩空风险（开发期多次热更新）。
    return _seal(path)


def _seal(path):
    try:
        from android.os import Build
        if int(Build.VERSION.SDK_INT) >= 34:
            os.chmod(path, 0o444)
    except Exception:
        pass
    return path


def _dex_stamp(module):
    """dex 模块文件的指纹（mtime+size）：热更新覆盖同名文件也能立刻发现。

    不能用模块对象 identity：importlib.reload 复用的是同一个 module 对象，
    重载后 identity 不变，旧 Class 会一直被缓存下去（推了新 dex 却还在跑旧代码）。
    """
    path = getattr(module, "__file__", None)
    if not path:
        return None
    try:
        info = os.stat(path)
        return (info.st_mtime_ns, info.st_size)
    except Exception:
        return None


def _bridge_class(force=False):
    """按 dex 文件指纹缓存 Class；dex 变了就换一个新 ClassLoader 重新加载。

    digest 只在指纹变化时才算一次（base64 解码 + md5 不便宜，30Hz 轮询不能每次做）；
    热更新推送后重载 qrscan_dex 模块即触发重新加载。
    """
    import hashlib

    cache = _cache()
    module = sys.modules.get("qrscan_dex")
    stamp = _dex_stamp(module)
    if (not force and getattr(cache, "cls", None) is not None
            and (stamp is None or getattr(cache, "dex_stamp", None) == stamp)):
        return cache.cls
    digest = hashlib.md5(_dex_bytes()).hexdigest()
    cls = getattr(cache, "cls", None)
    if cls is not None and getattr(cache, "digest", "") == digest and not force:
        cache.dex_stamp = stamp
        return cls
    path = _dex_path()
    from java import jclass
    from java.lang import Thread
    loader_cls = jclass("dalvik.system.DexClassLoader")
    parent = Thread.currentThread().getContextClassLoader()
    loader = loader_cls(path, os.path.dirname(path), None, parent)
    cls = loader.loadClass(_CLASS)
    cache.cls = cls
    cache.loader = loader
    cache.methods = {}
    cache.digest = digest
    cache.dex_stamp = stamp
    return cls


def _jtype(name):
    from java import jclass
    if name == "int":
        return jclass("java.lang.Integer").TYPE
    return jclass(name)


def _call(name, *args):
    # 先按当前 dex 校验 Class（dex 变了就换 ClassLoader 并清空方法缓存），
    # 不能先查方法缓存，否则热更新后旧 Method 会把旧 Class 一直用下去。
    cls = _bridge_class()
    cache = _cache()
    methods = getattr(cache, "methods", None)
    if methods is None:
        methods = cache.methods = {}
    method = methods.get(name)
    if method is None:
        sig = _SIG.get(name) or ()
        if sig:
            method = cls.getMethod(name, *[_jtype(item) for item in sig])
        else:
            method = cls.getMethod(name)
        methods[name] = method
    return method.invoke(None, *args)


def _loads(text):
    try:
        return json.loads(str(text))
    except Exception:
        return {"error": str(text)[:200]}


def version():
    try:
        return str(_call("buildTag"))
    except Exception as error:
        return "err:%s" % error


def caps():
    return _loads(_call("caps", _app()))


def status():
    """引擎状态 + 全部计时 + 最近事件（JSON 字符串）。"""
    try:
        stats = _loads(_call("stats"))
        events = _loads(_call("poll", _jint(-1)))
        stats["events"] = events.get("lines") or []
        stats["log"] = list(_LOG[-8:])
        return json.dumps(stats, ensure_ascii=False)
    except Exception as error:
        return json.dumps({"ok": False, "error": "%s: %s" % (type(error).__name__, error)},
                          ensure_ascii=False)


def start_scan(width=1920, height=1080, preview=None):
    """无界面开扫；preview 传 Surface 时同时出预览。"""
    try:
        return str(_call("start", _app(), preview,
                         _jint(width), _jint(height)))
    except Exception as error:
        _log("start_scan", error)
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def _jint(value):
    from java import jclass
    return jclass("java.lang.Integer")(int(value))


def stop():
    try:
        return str(_call("stop"))
    except Exception as error:
        _log("stop", error)
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def reset():
    try:
        return str(_call("reset"))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def torch(on=1):
    try:
        return str(_call("setTorch", _jint(1 if on else 0)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def last_result():
    try:
        data = _loads(_call("stats"))
        return json.dumps(data.get("result") or {}, ensure_ascii=False)
    except Exception as error:
        return json.dumps({"error": str(error)}, ensure_ascii=False)


def zoom(percent=100):
    """变焦，100 = 1x。"""
    try:
        return str(_call("setZoom", _jint(percent)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def zoom_at(percent, nx, ny):
    """变焦并把显示区 (nx,ny) 比例处的画面钉在手指下（捏合中心锚定）。"""
    try:
        return str(_call("setZoomAt", _jint(percent), _jint(int(nx * 10000)),
                         _jint(int(ny * 10000)), _jint(10000), _jint(10000)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def pan(dx, dy):
    """放大状态下单指拖动平移：dx,dy 为显示区归一化位移（1.0 = 整个画面宽/高）。"""
    try:
        return str(_call("panBy", _jint(int(dx * 10000)), _jint(int(dy * 10000)),
                         _jint(10000), _jint(10000)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def exposure(ev10=0):
    """曝光补偿，单位 0.1EV。"""
    try:
        return str(_call("setExposure", _jint(ev10)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def focus_mode(mode=0):
    """0 连续 / 1 微距 / 2 锁定。"""
    try:
        return str(_call("setFocusMode", _jint(mode)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def hard_mode(on=1):
    """硬解：多二值化 + 反色 + 2x 放大 + TRY_HARDER。"""
    try:
        return str(_call("setAggressive", _jint(1 if on else 0)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def focus_at(x, y, width, height):
    """按预览控件坐标点按对焦。"""
    try:
        return str(_call("focusAt", _jint(x), _jint(y), _jint(width), _jint(height)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def snapshot(path):
    """当前帧落盘成灰度 JPEG（供外部核对画面）。"""
    from java import jclass
    try:
        return str(_call("snapshot", jclass("java.lang.String")(str(path))))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def decode_file(path):
    """解码一张本地图片（与相机帧同一条多策略路径），用于离线核对。"""
    from java import jclass
    try:
        return str(_call("decodeFile", jclass("java.lang.String")(str(path))))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


_SAVE_ROOT = "/sdcard/Alarms/qrcode"


def save_dir(now=None):
    """存档目录：按年月分子目录（/sdcard/Alarms/qrcode/202612）。"""
    stamp = time.strftime("%Y%m", time.localtime(now) if now else time.localtime())
    return "%s/%s" % (_SAVE_ROOT, stamp)


def _save_base(tag, now=None):
    stamp = time.strftime("%Y%m%d_%H%M%S", time.localtime(now) if now else time.localtime())
    return "%s_%s_%03d" % (tag, stamp, int((time.time() % 1) * 1000))


def save_frame(directory, base, gray=0):
    """把引擎保留的那一帧编码成 jpg（可选 gray）写到指定目录/文件名。"""
    from java import jclass
    try:
        return _loads(_call("saveRetained", jclass("java.lang.String")(str(directory)),
                            jclass("java.lang.String")(str(base)), _jint(1 if gray else 0)))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, indent=2))


def auto_save(on=1):
    """命中后是否保留原图（落盘策略在页面里：年月子目录 + 元数据 JSON）。"""
    try:
        return str(_call("setRetainHit", _jint(1 if on else 0)))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


def debug_dump():
    """未识别调试原语：抓一帧原图 + 内部状态（每步耗时/策略/相机参数），不落盘。"""
    try:
        return str(_call("debugDump"))
    except Exception as error:
        return json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False)


# ============================================================ 页面

class _Page(object):
    """全屏预览 + 半透明日志面板。"""

    def __init__(self, context):
        self.context = context
        self.root = None
        self.surface = None
        self.metrics = None
        self.events_view = None
        self.result_card = None
        self.result_text = None
        self.started = False
        self.stopping = False
        self.result_shown = False
        self.last_stats = {}
        self.frames_seen = 0
        self.born = time.time()          # 本页创建时间
        self.wait_since = self.born      # 本轮的预览面等待起点（重开一局就重置）
        self.lost_since = None           # 预览面消失起点（超时就停引擎）
        self.preview_mounted = False     # 引擎是不是真的挂上了预览面
        self.preview_surface = None      # 已经挂给引擎的那个 Surface（变了要重挂）
        self.fps_ts = 0.0
        self.fps = 0.0
        self.lines = []
        self.seq = -1
        self.zoom_pct = 100
        self.zoom_max_pct = 100
        self.ev10 = 0
        self.ev_min = -20
        self.ev_max = 20
        self.af_mode = 0
        self.hard = True
        self.cam_info = None
        self.cam_panel = None
        self.cam_text = ""
        self.log_panel = None
        self.title = None
        self.divider = None
        self.debug_pop = None
        self.debug_image = None
        self.debug_info = None
        self.debug_title = None
        self.tone = None
        self.debug_open = False
        self.preview_disp = None
        self.focus_ring = None
        self.pinch = None
        self.tap = None
        # 捏合变焦走单线程合并：触屏线程只丢“最新目标”，不阻塞手势
        self.zoom_lock = threading.Lock()
        self.zoom_evt = threading.Event()
        self.zoom_target = None
        self.zoom_anchor = (0.5, 0.5)
        self.pan_dx = None
        self.pan_dy = None
        self.drag = None
        self.zoom_thread = None
        self.zoom_log_ts = 0.0
        # 存档是边缘功能：目录分类、命名、计数、元数据全在这层决定
        self.auto_save = True
        self.saved_count = 0
        self.saved_dir = ""
        self.saved_jpg = ""
        self.saved_frame_no = -1
        self.back_stamp = 0.0
        self.back_dispatcher = None
        self.back_callback = None
        self.paused = False               # 页面是否已退到后台（onPause 回调置位）
        self.torch_want = bool(_STATE.get("torch_on"))  # 手电意愿：跨前后台/热更新保持
        self.releasing = False            # 暂停释放进行中，防重入
        self.life_proxy = None            # Activity 生命周期回调代理（注销用）
        self.life_app = None              # 注册回调的 Application
        _cache().page = self
        self.req_w = 1920
        self.req_h = 1080
        self._build()
        self._keep_screen_on()
        self._paint_torch()
        self._install_life()
        self.thread = threading.Thread(target=self._tick, name="qrscan-ui")
        self.thread.setDaemon(True)
        self.thread.start()

    # ---------------------------------------------------------------- 布局

    def _build(self):
        from android.view import Gravity, SurfaceView, ViewGroup
        from android.widget import FrameLayout, ImageView, LinearLayout, ScrollView

        context = self.context
        root = FrameLayout(context)
        root.setBackgroundColor(_color(_BG))
        self.root = root

        surface = SurfaceView(context)
        self.surface = surface
        root.addView(surface, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        # 顶部：逐帧 ms + 日志，贴屏幕最上沿（第一行和状态栏同一行，与任务管理界面一致）
        panel = LinearLayout(context)
        panel.setOrientation(LinearLayout.VERTICAL)
        panel.setBackground(_round(context, _PANEL_BG, 0, None, 0))
        panel.setPadding(_dp(context, 12), _dp(context, 2),
                         _dp(context, 12), _dp(context, 8))
        self.log_panel = panel
        panel_params = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        panel_params.gravity = Gravity.TOP
        root.addView(panel, panel_params)

        self.title = _tv(context, "启动中…", 11.5, _INK, bold=True, mono=True)
        panel.addView(self.title)

        self.metrics = _tv(context, "", 9.5, _MUTED, mono=True)
        panel.addView(self.metrics, self._lp(top=2))

        self.divider = _tv(context, "", 1)
        self.divider.setBackgroundColor(_color(_PANEL_LINE))
        panel.addView(self.divider, self._lp(top=5, bottom=5))

        self.events_view = _tv(context, "", 9, _MUTED, mono=True)
        panel.addView(self.events_view)

        # 取景框：四角描边，提示把码放进中间
        guide = _tv(context, "", 10)
        guide.setBackground(_round(context, "#00000000", 14, "#66FFFFFF", 1))
        size = _dp(context, 250)
        guide_params = FrameLayout.LayoutParams(size, size)
        guide_params.gravity = Gravity.CENTER
        root.addView(guide, guide_params)

        # 手势：单指轻点对焦 / 双指捏合变焦（必须消费事件，否则拿不到第二根手指）
        root.setOnTouchListener(_touch(self._on_touch))

        # 底部：唯一的按钮区域（结果卡 + 两行共 12 个胶囊，全部悬浮）
        bottom = LinearLayout(context)
        bottom.setOrientation(LinearLayout.VERTICAL)
        bottom_params = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        bottom_params.gravity = Gravity.BOTTOM
        bottom_params.leftMargin = _dp(context, 8)
        bottom_params.rightMargin = _dp(context, 8)
        bottom_params.bottomMargin = _nav_bar(context) + _dp(context, 26)
        root.addView(bottom, bottom_params)

        card = LinearLayout(context)
        card.setOrientation(LinearLayout.VERTICAL)
        card.setBackground(_round(context, _PANEL_BG, 14, _PANEL_LINE, 1))
        card.setPadding(_dp(context, 12), _dp(context, 10), _dp(context, 12), _dp(context, 10))
        card.setVisibility(8)
        self.result_card = card
        bottom.addView(card, self._lp_row(bottom=8))

        self.result_text = _tv(context, "", 12.5, _INK, mono=True)
        self.result_text.setTextIsSelectable(True)
        card.addView(self.result_text)

        actions = LinearLayout(context)
        actions.setOrientation(LinearLayout.HORIZONTAL)
        card.addView(actions, self._lp(top=8))
        actions.addView(self._button("复制", self._on_copy), self._lp(weight=1.0, right=6))
        actions.addView(self._button("打开", self._on_open), self._lp(weight=1.0, right=6))
        actions.addView(self._button("继续扫描", self._on_rescan), self._lp(weight=1.0))

        pad = LinearLayout(context)
        pad.setOrientation(LinearLayout.VERTICAL)
        bottom.addView(pad, self._lp_row())

        # 手电筒最高频：单独一行放大居中放着，拇指盲按不会摸错（原来挤在 6 个胶囊里的第一个）
        torch_row = LinearLayout(context)
        torch_row.setOrientation(LinearLayout.HORIZONTAL)
        torch_row.setGravity(Gravity.CENTER_HORIZONTAL)
        pad.addView(torch_row, self._lp_row(bottom=6))
        self.torch_button = self._chip("手电", self._on_torch, size=14.0, width=140, height=58)
        torch_row.addView(self.torch_button, self._lp())

        row1 = LinearLayout(context)
        row1.setOrientation(LinearLayout.HORIZONTAL)
        pad.addView(row1, self._lp_row())
        row1.addView(self._chip("变焦−", lambda: self._on_zoom(-25)), self._lp(weight=1.0, right=5))
        row1.addView(self._chip("变焦+", lambda: self._on_zoom(25)), self._lp(weight=1.0, right=5))
        row1.addView(self._chip("EV−", lambda: self._on_ev(-5)), self._lp(weight=1.0, right=5))
        row1.addView(self._chip("EV+", lambda: self._on_ev(5)), self._lp(weight=1.0, right=5))
        self.hard_button = self._chip("硬解", self._on_hard)
        row1.addView(self.hard_button, self._lp(weight=1.0))

        row2 = LinearLayout(context)
        row2.setOrientation(LinearLayout.HORIZONTAL)
        pad.addView(row2, self._lp_row(top=2))
        row2.addView(self._chip("连续", lambda: self._on_af(0)), self._lp(weight=1.0, right=5))
        row2.addView(self._chip("微距", lambda: self._on_af(1)), self._lp(weight=1.0, right=5))
        row2.addView(self._chip("锁定", lambda: self._on_af(2)), self._lp(weight=1.0, right=5))
        row2.addView(self._chip("重启", self._on_rescan), self._lp(weight=1.0, right=5))
        row2.addView(self._chip("日志", self._on_toggle_panel), self._lp(weight=1.0, right=5))
        row2.addView(self._chip("调试", self._on_debug), self._lp(weight=1.0))

        # 调试弹窗（默认隐藏）：显示存档原图 + 程序内部状态
        pop = FrameLayout(context)
        pop.setBackgroundColor(_color("#99000000"))
        pop.setVisibility(8)
        pop.setOnClickListener(_click(lambda view: self._close_debug()))
        self.debug_pop = pop
        root.addView(pop, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))

        dcard = LinearLayout(context)
        dcard.setOrientation(LinearLayout.VERTICAL)
        dcard.setBackground(_round(context, "#FAFFFFFF", 16, "#33000000", 1))
        dcard.setPadding(_dp(context, 12), _dp(context, 10), _dp(context, 12), _dp(context, 12))
        dparams = FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        dparams.gravity = Gravity.CENTER
        dparams.leftMargin = _dp(context, 14)
        dparams.rightMargin = _dp(context, 14)
        pop.addView(dcard, dparams)

        self.debug_title = _tv(context, "调试存档", 12, _INK_DARK, bold=True)
        dcard.addView(self.debug_title)

        self.debug_image = ImageView(context)
        self.debug_image.setBackgroundColor(_color("#0F16202C"))
        image_params = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, _dp(context, 210))
        image_params.setMargins(0, _dp(context, 8), 0, _dp(context, 8))
        dcard.addView(self.debug_image, image_params)

        scroll = ScrollView(context)
        info_params = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, _dp(context, 190))
        dcard.addView(scroll, info_params)
        self.debug_info = _tv(context, "", 9, _MUTED_DARK, mono=True)
        self.debug_info.setTextIsSelectable(True)
        scroll.addView(self.debug_info)

        drow = LinearLayout(context)
        drow.setOrientation(LinearLayout.HORIZONTAL)
        drow.setGravity(Gravity.END)
        dcard.addView(drow, self._lp(top=10))
        drow.addView(self._chip("关闭", self._close_debug), self._lp())

        self._apply_preview_rotation()
        _apply_fullscreen(context)

    def _apply_preview_rotation(self):
        """传感器 90/270 时旋转 SurfaceView，保证预览是竖屏且不变形。"""
        from android.view import ViewGroup
        from android.widget import FrameLayout

        try:
            info = caps()
            orientation = 0
            for row in info.get("cameras") or []:
                if row.get("lens") == "back":
                    orientation = int(row.get("sensor_orientation") or 0)
                    break
            metrics = self.context.getResources().getDisplayMetrics()
            screen_w = int(metrics.widthPixels)
            screen_h = int(metrics.heightPixels)
            ratio = float(self.req_w) / float(self.req_h)
            if orientation in (90, 270):
                view_h = screen_w                  # 旋转后占的宽度
                view_w = int(screen_w * ratio)     # 旋转后占的高度
                if view_w > screen_h:
                    view_w = screen_h
                    view_h = int(screen_h / ratio)
                params = FrameLayout.LayoutParams(view_w, view_h)
                params.gravity = 17
                self.surface.setLayoutParams(params)
                self.surface.setRotation(float(orientation))
                self.surface.getHolder().setFixedSize(self.req_w, self.req_h)
                # 旋转 90/270 后屏幕上实际占的宽高（用于点按坐标换算）
                self.preview_disp = (float(view_h), float(view_w))
            else:
                params = FrameLayout.LayoutParams(
                    ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT)
                self.surface.setLayoutParams(params)
                self.surface.getHolder().setFixedSize(self.req_w, self.req_h)
        except Exception as error:
            _log("preview_rotation", error)

    def _lp(self, weight=0.0, top=0, bottom=0, left=0, right=0):
        from android.view import ViewGroup
        from android.widget import LinearLayout
        params = LinearLayout.LayoutParams(
            0 if weight else ViewGroup.LayoutParams.WRAP_CONTENT,
            ViewGroup.LayoutParams.WRAP_CONTENT)
        if weight:
            params.weight = float(weight)
        params.setMargins(_dp(self.context, left), _dp(self.context, top),
                          _dp(self.context, right), _dp(self.context, bottom))
        return params

    def _button(self, label, fn):
        from android.view import ViewGroup
        from android.widget import LinearLayout
        button = _tv(self.context, label, 12, _INK, bold=True)
        button.setGravity(17)
        button.setSingleLine(True)
        button.setPadding(_dp(self.context, 8), _dp(self.context, 7),
                          _dp(self.context, 8), _dp(self.context, 7))
        _shadow(button)
        button.setBackgroundColor(_color("#00000000"))
        button.setOnClickListener(_click(lambda view: fn()))
        button.setLayoutParams(LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        return button

    def _chip(self, label, fn, size=10.5, width=0, height=0):
        """悬浮按钮：完全透明底 + 白字带描边阴影（像原生相机那种悬浮文字）。

        width/height 传 dp 时固定成该尺寸（手电这类高频按钮放大成方块，方便盲按），
        留 0 就是按文字自适应宽度。
        """
        from android.view import ViewGroup
        from android.widget import LinearLayout
        button = _tv(self.context, label, size, _INK, bold=True)
        button.setGravity(17)
        button.setSingleLine(True)
        button.setPadding(_dp(self.context, 4), _dp(self.context, 8),
                          _dp(self.context, 4), _dp(self.context, 8))
        _shadow(button)
        button.setBackgroundColor(_color("#00000000"))
        button.setOnClickListener(_click(lambda view: fn()))
        button.setLayoutParams(LinearLayout.LayoutParams(
            _dp(self.context, width) if width else ViewGroup.LayoutParams.WRAP_CONTENT,
            _dp(self.context, height) if height else ViewGroup.LayoutParams.WRAP_CONTENT))
        return button

    def _lp_row(self, top=0, bottom=0):
        """整行铺满（权重按钮需要 MATCH_PARENT 才有宽度）。"""
        from android.view import ViewGroup
        from android.widget import LinearLayout
        params = LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT)
        params.setMargins(0, _dp(self.context, top), 0, _dp(self.context, bottom))
        return params

    def _keep_screen_on(self):
        try:
            from android.view import WindowManager
            window = self.context.getWindow()
            window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
            # 别再把状态栏染成半透明黑：那样状态栏区域就不是页面内容，看着像没顶住全屏
            window.setStatusBarColor(0x00000000)
        except Exception as error:
            _log("keep_screen_on", error)

    # ---------------------------------------------------------------- 交互

    def _on_torch(self):
        """手电开关：意愿状态记在模块级 _STATE，退后台/回前台都按它恢复。"""
        self.torch_want = not self.torch_want
        _STATE["torch_on"] = self.torch_want
        data = _loads(torch(1 if self.torch_want else 0))
        if data.get("ok"):
            _toast("手电筒 %s" % ("开" if self.torch_want else "关"))
        else:
            self.torch_want = bool(data.get("torch"))
            _STATE["torch_on"] = self.torch_want
            _toast("手电失败 %s" % data.get("error", ""))
        self._paint_torch()

    def _paint_torch(self):
        """手电按钮高亮：开启时琥珀色字 + 淡色圆角底，关闭时恢复白字透明底。"""
        button = getattr(self, "torch_button", None)
        if button is None:
            return
        try:
            if self.torch_want:
                button.setTextColor(_color(_WARN))
                button.setBackground(_round(self.context, "#33FFB454", 10))
            else:
                button.setTextColor(_color(_INK))
                button.setBackground(_round(self.context, "#00000000", 10))
        except Exception as error:
            _log("paint_torch", error)

    # ---------------------------------------------------------------- 相机参数

    def _on_zoom(self, delta):
        self.zoom_pct = max(100, min(self.zoom_max_pct, self.zoom_pct + delta))
        data = _loads(zoom(self.zoom_pct))
        if not data.get("ok"):
            _toast("变焦失败 %s" % data.get("error", ""))
        self._refresh_cam_info()

    def _on_ev(self, delta):
        self.ev10 = max(self.ev_min, min(self.ev_max, self.ev10 + delta))
        data = _loads(exposure(self.ev10))
        if not data.get("ok"):
            _toast("曝光失败 %s" % data.get("error", ""))
        self._refresh_cam_info()

    def _on_af(self, mode):
        self.af_mode = mode
        data = _loads(focus_mode(mode))
        if not data.get("ok"):
            _toast("对焦失败 %s" % data.get("error", ""))
        _toast("对焦 %s" % data.get("name", "?"))
        self._refresh_cam_info()

    def _on_hard(self):
        self.hard = not self.hard
        data = _loads(hard_mode(1 if self.hard else 0))
        if not data.get("ok"):
            _toast("硬解切换失败")
        try:
            self.hard_button.setText("硬解%s" % ("开" if self.hard else "关"))
        except Exception:
            pass
        self._refresh_cam_info()

    def _on_touch(self, view, event):
        """单指轻点=对焦；双指捏合=变焦。必须返回 True 才会继续收到多指事件。"""
        try:
            action = int(event.getActionMasked())
        except Exception:
            try:
                action = int(event.getAction() & 0xFF)
            except Exception:
                return False
        try:
            count = int(event.getPointerCount())
        except Exception:
            count = 1
        now = time.time()

        if action == 0:                                  # 按下：准备识别轻点 / 拖动
            self.pinch = None
            self.drag = (float(event.getX()), float(event.getY()))
            self.tap = (now, float(event.getX()), float(event.getY()))
            return True

        if action == 2 and self.pinch is None and count == 1:    # 单指拖动：放大后平移画面
            start = self.drag
            try:
                x = float(event.getX())
                y = float(event.getY())
            except Exception:
                return True
            self.drag = (x, y)
            if start is None:
                return True
            dx = x - start[0]
            dy = y - start[1]
            if abs(dx) + abs(dy) < 4.0:                  # 手指抖一下不动画面
                return True
            self.tap = None                              # 动过就不是轻点
            if self.zoom_pct > 100:
                self._queue_pan(dx, dy, view)
            return True

        if action == 5 or (count >= 2 and self.pinch is None):   # 第二根手指：开始捏合
            dist = self._pinch_distance(event)
            if dist <= 1.0:
                return True
            self.pinch = {"dist": dist, "last": dist, "zoom": float(self.zoom_pct),
                          "ref": self._pinch_ref(dist), "applied": float(self.zoom_pct), "ts": now}
            self.tap = None
            self.drag = None
            _log_event("捏合开始 %.0f%%" % self.zoom_pct)
            return True

        if action == 2 and self.pinch is not None and count >= 2:  # 捏合过程
            dist = self._pinch_distance(event)
            base = float(self.pinch.get("dist") or 0.0)
            if base <= 1.0 or dist <= 1.0:
                return True
            last = float(self.pinch.get("last") or base)
            if (last > 1.0 and (dist > last * 1.8 or dist < last * 0.55)):
                # 手指交叉/索引互换会让距离突变，重设基线，避免画面瞬间跳档
                self.pinch["dist"] = dist
                self.pinch["last"] = dist
                self.pinch["zoom"] = float(self.zoom_pct)
                self.pinch["ref"] = self._pinch_ref(dist)
                return True
            self.pinch["last"] = dist
            ref = float(self.pinch.get("ref") or self._pinch_ref(base))
            # 指数映射：位移 → 倍率，指距小的时候也不会放大过头
            target = float(self.pinch.get("zoom") or 100.0) * math.exp((dist - base) / ref)
            target = max(100.0, min(float(self.zoom_max_pct), target))
            applied = float(self.pinch.get("applied") or 0.0)
            if abs(target - applied) >= 1.0:
                anchor = self._pinch_center(event, view)
                self.pinch["applied"] = target
                self._queue_zoom(int(round(target)), anchor)
            return True

        if action in (1, 6):                             # 抬起
            if action == 6 or count <= 1:
                self.pinch = None
                self.drag = None
            if action == 1 and self.tap is not None:
                started, tap_x, tap_y = self.tap
                self.tap = None
                try:
                    moved = abs(float(event.getX()) - tap_x) + abs(float(event.getY()) - tap_y)
                except Exception:
                    moved = 0.0
                if now - started <= 0.45 and moved <= _dp(self.context, 14):
                    self._focus_at_view(tap_x, tap_y, view)
            return True
        return True

    def _pinch_distance(self, event):
        try:
            dx = float(event.getX(1)) - float(event.getX(0))
            dy = float(event.getY(1)) - float(event.getY(0))
        except Exception:
            return 0.0
        return (dx * dx + dy * dy) ** 0.5

    def _pinch_ref(self, dist):
        """捏合灵敏度基准：指距太近时放大基准，避免轻轻一动就翻倍。"""
        disp = self.preview_disp
        side = 0.0
        try:
            side = min(float(disp[0]), float(disp[1])) if disp else 0.0
        except Exception:
            side = 0.0
        floor = side * 0.42 if side > 0 else 380.0
        return max(float(dist), floor)

    def _pinch_center(self, event, view):
        """捏合中心（显示区归一化 0..1）：两指中点在取景画面里的比例。"""
        try:
            cx = (float(event.getX(0)) + float(event.getX(1))) / 2.0
            cy = (float(event.getY(0)) + float(event.getY(1))) / 2.0
            root_w = float(view.getWidth())
            root_h = float(view.getHeight())
        except Exception:
            return (0.5, 0.5)
        if root_w <= 0 or root_h <= 0:
            return (0.5, 0.5)
        disp = self.preview_disp or (root_w, root_h)
        left = (root_w - disp[0]) / 2.0
        top = (root_h - disp[1]) / 2.0
        nx = (cx - left) / disp[0]
        ny = (cy - top) / disp[1]
        return (max(0.0, min(1.0, nx)), max(0.0, min(1.0, ny)))

    def _queue_zoom(self, percent, anchor):
        """丢最新目标给变焦线程（多指连发时自动合并，手势不卡）。"""
        self.zoom_anchor = anchor
        with self.zoom_lock:
            self.zoom_target = int(percent)
        thread = self.zoom_thread
        if thread is None or not thread.is_alive():
            thread = self.zoom_thread = threading.Thread(
                target=self._zoom_loop, name="qrscan-zoom", daemon=True)
            thread.start()
        self.zoom_evt.set()

    def _queue_pan(self, dx, dy, view):
        """单指拖动：把像素位移换算成显示区比例后合并，交给同一个变焦线程。"""
        try:
            root_w = float(view.getWidth())
            root_h = float(view.getHeight())
        except Exception:
            return
        disp = self.preview_disp or (root_w, root_h)
        if disp[0] <= 0 or disp[1] <= 0:
            return
        with self.zoom_lock:
            if self.pan_dx is None:
                self.pan_dx = dx / disp[0]
                self.pan_dy = dy / disp[1]
            else:
                self.pan_dx += dx / disp[0]
                self.pan_dy += dy / disp[1]
        thread = self.zoom_thread
        if thread is None or not thread.is_alive():
            thread = self.zoom_thread = threading.Thread(
                target=self._zoom_loop, name="qrscan-zoom", daemon=True)
            thread.start()
        self.zoom_evt.set()

    def _zoom_loop(self):
        while not self.stopping:
            self.zoom_evt.wait(0.5)
            self.zoom_evt.clear()
            with self.zoom_lock:
                target = self.zoom_target
                self.zoom_target = None
                pdx = self.pan_dx
                pdy = self.pan_dy
                self.pan_dx = None
                self.pan_dy = None
            if pdx is not None and (abs(pdx) > 0.0005 or abs(pdy) > 0.0005):
                pan(pdx, pdy)
            if target is None:
                continue
            anchor = self.zoom_anchor
            # 平滑逼近目标：每步只走剩余差值的 45%，捏合再快也不会跳档
            steps = 0
            cost = 0.0
            ok = True
            err = ""
            while not self.stopping and steps < 20:
                diff = float(target) - float(self.zoom_pct)
                if abs(diff) < 1.0:
                    break
                step = diff * 0.38
                if abs(step) < 1.5:
                    step = 1.5 if diff > 0 else -1.5
                nxt = int(round(float(self.zoom_pct) + step))
                data = _loads(zoom_at(nxt, anchor[0], anchor[1]))
                steps += 1
                if not data.get("ok"):
                    ok = False
                    err = data.get("error", "")
                    break
                cost += float(data.get("cost_ms") or 0.0)
                self.zoom_pct = int(data.get("zoom_percent") or nxt)
                if self.zoom_target is not None:     # 手指又给了新目标，先让路
                    break
                time.sleep(0.014)
            ts = time.time()
            if ts - getattr(self, "zoom_log_ts", 0.0) >= 0.3:
                self.zoom_log_ts = ts
                if ok:
                    _log_event("捏合变焦 %sx · 锚点 %.0f%%,%.0f%% · %s步 %.1fms" % (
                        self.zoom_pct / 100.0, anchor[0] * 100, anchor[1] * 100, steps, cost))
                else:
                    _log_event("变焦失败 %s" % err)
            self._refresh_cam_info()

    def _focus_at_view(self, x, y, view):
        """点按坐标 → 画面比例 → 让引擎在该点对焦/测光。"""
        try:
            root_w = float(view.getWidth())
            root_h = float(view.getHeight())
        except Exception:
            return
        if root_w <= 0 or root_h <= 0:
            return
        disp = self.preview_disp or (root_w, root_h)
        left = (root_w - disp[0]) / 2.0
        top = (root_h - disp[1]) / 2.0
        if not (left <= x <= left + disp[0] and top <= y <= top + disp[1]):
            return
        nx = (x - left) / disp[0]
        ny = (y - top) / disp[1]
        self._show_focus_ring(x, y)
        # 用 10000 作分母传比例，避免向 Java 传浮点
        data = _loads(focus_at(int(nx * 10000), int(ny * 10000), 10000, 10000))
        if data.get("ok"):
            _log_event("点按对焦 阵列(%s,%s) 映射 %sms" % (
                data.get("sensor_x"), data.get("sensor_y"), data.get("cost_ms")))
        else:
            _log_event("点按对焦失败 %s" % data.get("error", ""))

    def _show_focus_ring(self, x, y):
        from android.view import ViewGroup
        from android.widget import FrameLayout
        size = _dp(self.context, 80)
        old = self.focus_ring
        root = self.root
        if old is not None and root is not None:
            try:
                root.removeView(old)
            except Exception:
                pass
        ring = FrameLayout(self.context)
        ring.setBackground(_round(self.context, "#00000000", 40, "#CC32D74B", 2))
        params = FrameLayout.LayoutParams(size, size)
        params.leftMargin = int(x) - size // 2
        params.topMargin = int(y) - size // 2
        root.addView(ring, params)
        self.focus_ring = ring
        try:
            ring.animate().scaleX(1.7).scaleY(1.7).alpha(0.0).setDuration(700).start()
        except Exception:
            pass

        def drop():
            try:
                root.removeView(ring)
            except Exception:
                pass
            if self.focus_ring is ring:
                self.focus_ring = None

        try:
            ring.postDelayed(_runnable(drop), 760)
        except Exception:
            pass

    def _refresh_cam_info(self):
        """参数行不再单独成卡，统一由日志面板显示（这里只更新文案）。"""
        self.cam_text = "%.2fx · EV %+.1f · 对焦%s · 硬解%s · 清晰%s" % (
            self.zoom_pct / 100.0, self.ev10 / 10.0,
            ("锁定" if self.af_mode == 2 else ("微距" if self.af_mode == 1 else "连续")),
            "开" if self.hard else "关",
            self.last_stats.get("sharpness"))

    def _on_debug(self):
        """未识别调试：存原图 + 内部状态，然后弹框显示原图与内部信息。"""
        _toast("正在保存调试包…")

        def work():
            data = _loads(debug_dump())
            if not data.get("ok"):
                reason = data.get("error") or "未知错误"
                _log_event("调试存档失败 %s" % reason)
                _toast("调试存档失败 %s" % reason)
                return
            directory = save_dir()
            base = _save_base("miss")
            saved = save_frame(directory, base, 1)
            jpg = (saved.get("paths") or {}).get("jpg") or ""
            info = {
                "kind": "miss",
                "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "image": {
                    "file": jpg,
                    "gray": (saved.get("paths") or {}).get("gray"),
                    "bytes": saved.get("bytes"),
                    "width": data.get("width"),
                    "height": data.get("height"),
                    "row_stride": data.get("row_stride"),
                    "gray_format": "width*height 8bit 灰度, 无行填充, 行优先",
                },
                "frame": data.get("frame") or {},
                "engine": data.get("engine") or {},
            }
            text = json.dumps(info, ensure_ascii=False, indent=2)
            if not saved.get("ok"):
                _log_event("调试存档失败 %s" % (saved.get("error") or "?"))
            else:
                try:
                    _write_json("%s/%s.json" % (directory, base), info)
                except Exception as error:
                    _log("debug.json", error)
                _log_event("调试存档 %s 写盘 %sms" % (jpg, saved.get("write_ms")))
            self._run_main_ui(lambda: self._show_debug(base, jpg, text))

        threading.Thread(target=work, name="qrscan-debug").start()

    def _show_debug(self, base, jpg, info):
        try:
            from android.graphics import BitmapFactory
            bitmap = BitmapFactory.decodeFile(jpg) if jpg else None
            if bitmap is not None and self.debug_image is not None:
                self.debug_image.setImageBitmap(bitmap)
            if self.debug_title is not None:
                self.debug_title.setText("调试存档 %s" % base)
            if self.debug_info is not None:
                self.debug_info.setText((info or "")[:1800])
            self.debug_open = True
            if self.debug_pop is not None:
                self.debug_pop.setVisibility(0)
        except Exception as error:
            _log("show_debug", error)
            _toast("弹窗失败 %s" % error)

    def _close_debug(self):
        def hide():
            self.debug_open = False
            if self.debug_pop is not None:
                self.debug_pop.setVisibility(8)
            try:
                if self.debug_image is not None:
                    self.debug_image.setImageDrawable(None)
            except Exception:
                pass
        self._run_main_ui(hide)

    def handle_back(self):
        """返回：先关调试弹窗 → 再收结果卡 → 最后一按直接退出（不用连按两次）。"""
        now = time.time()
        if now - self.back_stamp < 0.15:      # 按键回调与手势回调可能重复到达
            return True
        self.back_stamp = now
        if self.debug_open:
            _log_event("返回键：关闭调试弹窗")
            self._close_debug()
            return True
        try:
            if self.result_card is not None and int(self.result_card.getVisibility()) == 0:
                _log_event("返回键：收起结果卡")
                self.result_card.setVisibility(8)
                self.result_shown = False
                return True
        except Exception:
            pass
        _log_event("返回键：退出页面")
        self.stopping = True
        try:
            self.context.finish()
        except Exception as error:
            _log("back finish", error)
        return True

    def _on_key(self, _view, key_code, event):
        from android.view import KeyEvent

        if int(key_code) != int(KeyEvent.KEYCODE_BACK):
            return False
        _log_event("按键到达 BACK action=%s" % int(event.getAction()))
        if int(event.getAction()) == int(KeyEvent.ACTION_DOWN):
            self.handle_back()
        return True

    def _beep(self):
        """识别成功提示音（系统 beep，不需要额外资源/权限）。"""
        try:
            from android.media import AudioManager, ToneGenerator
            if self.tone is None:
                self.tone = ToneGenerator(AudioManager.STREAM_MUSIC, 90)
            self.tone.startTone(ToneGenerator.TONE_PROP_BEEP2, 180)
        except Exception as error:
            _log("beep", error)

    def _on_rescan(self):
        reset()
        self.result_shown = False
        self._run_main_ui(lambda: self.result_card.setVisibility(8))

    def _on_copy(self):
        text = (self.last_stats.get("result") or {}).get("text") or ""
        if not text:
            _toast("没有可复制的内容")
            return
        try:
            from android.content import Context
            from android.content import ClipData
            manager = self.context.getSystemService(Context.CLIPBOARD_SERVICE)
            manager.setPrimaryClip(ClipData.newPlainText("qrscan", text))
            _toast("已复制 %d 字" % len(text))
        except Exception as error:
            _log("copy", error)
            _toast("复制失败")

    def _on_open(self):
        text = (self.last_stats.get("result") or {}).get("text") or ""
        if not text.lower().startswith(("http://", "https://")):
            _toast("不是网址")
            return
        try:
            from android.content import Intent
            from android.net import Uri
            intent = Intent(Intent.ACTION_VIEW, Uri.parse(text))
            intent.addFlags(intent.FLAG_ACTIVITY_NEW_TASK)
            self.context.startActivity(intent)
        except Exception as error:
            _log("open_url", error)
            _toast("打开失败")

    def _on_toggle_panel(self):
        def toggle():
            view = self.events_view
            visible = view.getVisibility() == 0
            view.setVisibility(8 if visible else 0)
            try:
                if self.divider is not None:
                    self.divider.setVisibility(8 if visible else 0)
            except Exception:
                pass
        self._run_main_ui(toggle)

    def _run_main_ui(self, fn):
        _run_main(fn)

    # ---------------------------------------------------------------- 轮询

    def _tick(self):
        """后台线程：读引擎统计 -> 主线程刷面板。"""
        context = self.context
        while not self.stopping:
            if getattr(_cache(), "page", None) is not self:
                # 热更新/新页面接管后，旧页面的轮询线程自己退出，避免抢事件
                return
            try:
                if self.paused:
                    # 退到后台：相机已经在 on_pause 里让出去了，这里只低频空转等回前台
                    time.sleep(0.2)
                    continue
                if not self.started:
                    try:
                        surface = self.surface.getHolder().getSurface()
                        ready = bool(surface is not None and surface.isValid())
                    except Exception:
                        surface = None
                        ready = False
                    # 只能用“本页创建后过了多久”当宽限期：frames_seen 读的是引擎静态
                    # 计数，上一场会话的帧数会让新页面在第一拍就误判成“早就就绪”，
                    # 于是拿着还不合法的 Surface 去 start，引擎这次会话就没有预览
                    # 目标，画面永远是黑的（帧还在跑，只是不进 SurfaceView）。
                    if ready or (time.time() - self.wait_since) > 2.5:
                        self.started = True
                        self.preview_mounted = ready
                        self.preview_surface = surface if ready else None
                        self.lost_since = None
                        _log_event("界面就绪，启动引擎" if ready
                                   else "预览面未就绪，先无预览启动")
                        start_scan(self.req_w, self.req_h,
                                   surface if ready else None)
                        if self.torch_want:
                            # 退后台时物理关灯（把相机让给系统手电），回前台启动后接着亮
                            try:
                                torch(1)
                                _log_event("按上次状态重新打开手电")
                            except Exception as error:
                                _log("torch.restore", error)
                if self.started:
                    # 预览面可能晚到、也可能被 setFixedSize / 切后台重建：
                    # 每拍比对 holder 里当前的 Surface，一变就重挂（引擎重建会话）。
                    # 不盯这里的话：start 时拿到的是一个马上被销毁的 Surface，
                    # 帧还在 ImageReader 里跑、日志一直刷，预览区却永远是黑的。
                    try:
                        current = self.surface.getHolder().getSurface()
                        current_ok = bool(current is not None and current.isValid())
                    except Exception:
                        current = None
                        current_ok = False
                    if current_ok and (self.preview_surface is None
                                       or str(current) != str(self.preview_surface)):
                        try:
                            _call("attachPreview", current)
                            self.preview_surface = current
                            self.preview_mounted = True
                            _log_event("预览面就绪，已挂载")
                        except Exception as error:
                            _log("attach_preview", error)
                    if current_ok:
                        self.lost_since = None
                    else:
                        # 页面已经不在屏幕上（退后台/Activity 正在退出）：
                        # Surface 没了还继续跑相机，预览就是一个洞（透出桌面/黑屏），
                        # 后台也白白抽电，还可能收 onDeviceError。超时就先停引擎，
                        # 等 Surface 回来再用新面重启（带预览）。
                        if self.lost_since is None:
                            self.lost_since = time.time()
                        elif time.time() - self.lost_since > 1.5:
                            try:
                                _call("stop")
                            except Exception as error:
                                _log("stop_on_lost", error)
                            self.started = False
                            self.preview_mounted = False
                            self.preview_surface = None
                            self.lost_since = None
                            self.wait_since = time.time()
                            _log_event("预览面消失，已停引擎")
                stats = _loads(_call("stats"))
                events = _loads(_call("poll", _jint(self.seq)))
                self.seq = int(events.get("seq") or self.seq)
                lines = events.get("lines") or []
                self.last_stats = stats
                self._run_main_ui(lambda: self._render(stats, lines))
            except Exception as error:
                _log("tick", error)
            time.sleep(0.12)

    def _render(self, stats, events):
        if self.root is None:
            return
        try:
            self._render_metrics(stats)
            if events:
                self._render_events(events)
            self._render_result(stats)
        except Exception as error:
            _log("render", error)

    def _render_metrics(self, stats):
        frames = int(stats.get("frames") or 0)
        # 引擎侧参数同步到面板（首次拿到能力后确定上限）
        try:
            self.zoom_max_pct = int(round(float(stats.get("zoom_max") or 1.0) * 100))
            self.ev_min = int(stats.get("ev_min") or -20)
            self.ev_max = int(stats.get("ev_max") or 20)
            if stats.get("zoom_percent") is not None and self.pinch is None \
                    and time.time() - self.zoom_log_ts > 0.4:
                # 捏合/缓动期间不要用引擎回读值覆盖本地目标，否则画面会一顿一顿
                self.zoom_pct = int(stats.get("zoom_percent"))
            if stats.get("ev") is not None:
                self.ev10 = int(stats.get("ev"))
            self.hard = bool(stats.get("aggressive"))
            name = stats.get("af_mode") or "连续"
            self.af_mode = 2 if name.startswith("锁定") else (1 if name.startswith("微距") else 0)
        except Exception:
            pass
        self._refresh_cam_info()
        now = time.time()
        elapsed = now - self.fps_ts
        if self.fps_ts == 0.0:
            self.fps_ts = now
            self.frames_seen = frames
        elif elapsed >= 0.5:
            self.fps = max(0.0, (frames - self.frames_seen) / elapsed)
            self.frames_seen = frames
            self.fps_ts = now
        last = stats.get("last") or {}
        agg = stats.get("decode") or {}
        result = stats.get("result") or {}
        self.title.setText("%s · %s · %.1ffps%s" % (
            stats.get("size") or "?", stats.get("state") or "?", self.fps,
            ("  · 命中 %sms" % result.get("at_ms")) if result else ""))
        lines = [
            "帧 %s 解码 %s · 拷贝 %sms 解码 %sms 总 %sms" % (
                frames, stats.get("decoded_frames"),
                last.get("copy_ms"), last.get("decode_ms"), last.get("total_ms")),
            "min %sms avg %sms max %sms (n=%s) · 首帧 %sms 会话 %sms" % (
                agg.get("min_ms"), agg.get("avg_ms"), agg.get("max_ms"), agg.get("n"),
                stats.get("t_first_frame_ms"), stats.get("t_session_ms")),
            self.cam_text,
            "ROI %s%% %spx · 策略 %s · 手电 %s · 存档 %s 张 %s" % (
                stats.get("roi_percent"), stats.get("roi_pixels"),
                stats.get("strategy") or "-",
                "开" if stats.get("torch") else "关",
                self.saved_count, self.saved_dir or save_dir()),
            "流 %s(期望 %s) 每帧 %sB 全帧 %sB · 拷贝 %sMB %sMB/s · 内存 %s/%sMB" % (
                stats.get("size"), stats.get("req_size"), stats.get("frame_bytes"),
                stats.get("stream_bytes"), stats.get("copy_mb"), stats.get("copy_mb_s"),
                stats.get("mem_used_mb"), stats.get("mem_max_mb")),
        ]
        if stats.get("error"):
            lines.append("错误: %s" % stats.get("error"))
        self.metrics.setText("\n".join(lines))
        self.metrics.setTextColor(_color(_WARN if stats.get("error") else _MUTED))

    def _render_events(self, events):
        if not isinstance(events, list) or not events:
            return
        for item in events:
            self.lines.append(str(item))
        if len(self.lines) > 60:
            del self.lines[:-40]
        self.events_view.setText("\n".join(self.lines[-7:]))

    def _render_result(self, stats):
        result = stats.get("result") or {}
        text = result.get("text")
        if not text:
            return
        if self.result_shown:
            return
        self.result_shown = True
        summary = "%s\n\n命中 帧#%s · 首帧起 %s ms · %s\n拷贝 %s ms · 解码 %s ms · 总 %s ms · 长度 %s" % (
            text, result.get("frame"), result.get("at_ms"), result.get("roi"),
            result.get("copy_ms"), result.get("decode_ms"), result.get("total_ms"),
            result.get("length"))
        try:
            if self.auto_save:
                summary += self._save_hit(result, stats)
        except Exception as error:
            # 存档是附加功能，出错只降级，不影响识别结果展示
            _log("save_hit", error)
            _log_event("存档失败 %s" % error)
        self.result_text.setText(summary)
        self.result_card.setVisibility(0)
        self._beep()

    def _save_hit(self, result, stats):
        """命中存档：年月子目录 + 时间戳文件名 + 元数据 JSON。Java 只负责像素编码。"""
        frame_no = result.get("frame")
        if frame_no == self.saved_frame_no:
            return ""
        self.saved_frame_no = frame_no
        directory = save_dir()
        base = _save_base("hit")
        data = save_frame(directory, base, 0)
        if not data.get("ok"):
            _log_event("存档失败 %s" % (data.get("error") or "?"))
            return ""
        jpg = (data.get("paths") or {}).get("jpg") or "%s/%s.jpg" % (directory, base)
        info = {
            "kind": "hit",
            "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "text": result.get("text"),
            "format": result.get("format"),
            "length": result.get("length"),
            "frame_no": frame_no,
            "at_ms": result.get("at_ms"),
            "roi": result.get("roi"),
            "copy_ms": result.get("copy_ms"),
            "decode_ms": result.get("decode_ms"),
            "total_ms": result.get("total_ms"),
            "image": {
                "file": jpg,
                "bytes": data.get("bytes"),
                "width": data.get("width"),
                "height": data.get("height"),
                "row_stride": data.get("row_stride"),
            },
            "engine": {key: stats.get(key) for key in (
                "version", "size", "zoom_percent", "ev", "af_mode", "strategy",
                "strategy_trace", "sharpness", "roi_percent", "frames")},
        }
        try:
            _write_json("%s/%s.json" % (directory, base), info)
        except Exception as error:
            _log("save_hit.json", error)
        self.saved_count += 1
        self.saved_dir = directory
        self.saved_jpg = jpg
        _log_event("命中存档 %s %sB 写盘 %sms" % (jpg, data.get("bytes"), data.get("write_ms")))
        return "\n已存 %s" % jpg

    # ---------------------------------------------------------------- 生命周期

    def _install_life(self):
        """注册 Activity 生命周期回调：退到后台就关手电、把相机还给系统。

        FeedbackActivity 只把 onDestroy 转给 python（release_page），
        onPause/onResume 没有桥接。相机占着 CameraDevice 时系统手电开关会被独占
        （用户在后台点手电根本没反应），所以这里自己挂 Application 级回调，
        纯 Python 实现，不改 Activity、不重编 APK。
        """
        try:
            app = self.context.getApplicationContext()
            proxy = _life_class()(self)
            app.registerActivityLifecycleCallbacks(proxy)
            self.life_app = app
            self.life_proxy = proxy
        except Exception as error:
            _log("install life", error)

    def _uninstall_life(self):
        if self.life_proxy is None:
            return
        try:
            self.life_app.unregisterActivityLifecycleCallbacks(self.life_proxy)
        except Exception as error:
            _log("uninstall life", error)
        self.life_proxy = None
        self.life_app = None

    def _is_me(self, activity):
        try:
            return activity is self.context or bool(activity.equals(self.context))
        except Exception:
            return False

    def on_pause(self):
        """退到后台：异步关手电并停引擎，释放 CameraDevice 让系统手电可用。

        onPause 跑在主线程，关相机不能同步做（会把退出动画/切换动画卡死），
        所以只置位并丢给后台线程，_tick 看到 paused 就空转。
        """
        self.paused = True
        if self.releasing:
            return
        self.releasing = True
        threading.Thread(target=self._pause_async, name="qrscan-pause",
                         daemon=True).start()

    def _pause_async(self):
        try:
            try:
                if _loads(_call("stats")).get("torch"):
                    torch(0)      # 先灭灯再放相机，避免释放后手电还亮着
                    _log_event("退到后台，已关手电")
            except Exception as error:
                _log("pause.torch", error)
            try:
                stop()            # close CameraDevice：系统手电开关才能重新抢到闪光灯
            except Exception as error:
                _log("pause.stop", error)
            self.started = False
            self.preview_mounted = False
            self.preview_surface = None
            self.lost_since = None
            self.last_stats["torch"] = False   # 物理已灭，但 torch_want 保留：回前台继续亮
            _log_event("退到后台，已释放相机")
        finally:
            self.releasing = False
            self.wait_since = time.time()

    def on_resume(self):
        """回到前台：重开一局，等 Surface 就绪后带预览重启引擎。"""
        self.paused = False
        self.started = False
        self.preview_mounted = False
        self.preview_surface = None
        self.lost_since = None
        self.wait_since = time.time()
        _log_event("回到前台，重新启动相机")

    # ---------------------------------------------------------------- 释放

    def release(self):
        """释放页面。

        相机必须在后台线程关：这个方法通常是 Activity.onDestroy 在主线程
        调进来的，同步 close 相机会把主线程卡住，退出动画永远走不完，
        窗口就以 EXITING + 预览透出桌面 的僵尸状态赖在屏幕上（现场就是这样）。
        """
        self.stopping = True
        self._uninstall_life()
        if getattr(_cache(), "page", None) is self:
            _cache().page = None
        self.root = None
        threading.Thread(target=self._stop_async, name="qrscan-stop",
                         daemon=True).start()

    @staticmethod
    def _stop_async():
        try:
            stop()
        except Exception as error:
            _log("release.stop", error)


def _log_event(text):
    _LOG.append(text)
    if len(_LOG) > 80:
        del _LOG[:40]


# ============================================================ 页面入口


def _life_class():
    """Activity 生命周期回调代理：只关心本页自己的 Activity 的 pause/resume。

    用 Chaquopy 的 dynamic_proxy 实现 Java 接口 ActivityLifecycleCallbacks，
    类对象缓存起来，热更新重载时也只需重新注册一次。
    """
    from java import dynamic_proxy, jclass

    cache = _cache()
    cls = getattr(cache, "life_cls", None)
    if cls is None:
        class _Life(dynamic_proxy(
                jclass("android.app.Application$ActivityLifecycleCallbacks"))):
            def __init__(self, page):
                super().__init__()
                self.page = page

            def onActivityCreated(self, activity, bundle):
                pass

            def onActivityStarted(self, activity):
                pass

            def onActivityResumed(self, activity):
                try:
                    if self.page._is_me(activity):
                        self.page.on_resume()
                except BaseException as error:
                    _log("life.resume", error)

            def onActivityPaused(self, activity):
                try:
                    if self.page._is_me(activity):
                        self.page.on_pause()
                except BaseException as error:
                    _log("life.pause", error)

            def onActivityStopped(self, activity):
                pass

            def onActivitySaveInstanceState(self, activity, bundle):
                pass

            def onActivityDestroyed(self, activity):
                pass

        cls = cache.life_cls = _Life
    return cls


def _key_class():
    from android.view import View
    from java import dynamic_proxy

    cache = _cache()
    cls = getattr(cache, "key_cls", None)
    if cls is None:
        class _Key(dynamic_proxy(View.OnKeyListener)):
            def __init__(self, func=None):
                super().__init__()
                self.func = func

            def onKey(self, view, key_code, event):
                try:
                    if self.func is not None:
                        return bool(self.func(view, key_code, event))
                except BaseException as error:
                    _log("key", error)
                return False

        cls = cache.key_cls = _Key
    return cls


def _install_back(page, context):
    """返回键：根视图持焦点先收到按键；API33+ 再挂手势返回回调。"""
    try:
        root = page.root
        listener = _key_class()(page._on_key)
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(listener)
        root.requestFocus()
    except Exception as error:
        _log("install back", error)
    try:
        from android.os import Build
        if int(Build.VERSION.SDK_INT) < 33:
            return
        from java import dynamic_proxy, jclass
        callback_cls = jclass("android.window.OnBackInvokedCallback")
        dispatcher_cls = jclass("android.window.OnBackInvokedDispatcher")
        cache = _cache()
        cls = getattr(cache, "back_cls", None)
        if cls is None:
            class _Back(dynamic_proxy(callback_cls)):
                def __init__(self, func=None):
                    super().__init__()
                    self.func = func

                def onBackInvoked(self):
                    try:
                        if self.func is not None:
                            self.func()
                    except BaseException as error:
                        _log("back invoked", error)

            cls = cache.back_cls = _Back
        proxy = cls(page.handle_back)
        dispatcher = context.getOnBackInvokedDispatcher()
        dispatcher.registerOnBackInvokedCallback(int(dispatcher_cls.PRIORITY_DEFAULT), proxy)
        page.back_dispatcher = dispatcher
        page.back_callback = proxy
    except Exception as error:
        _log("install back invoked", error)


def build_view(context):
    """FeedbackActivity 入口：返回纯 Python 搭建的 View 树。"""
    try:
        page = _STATE.get("page")
        if page is not None:
            page.release()
        _ACTIVITY[0] = context
        page = _Page(context)
        _STATE["page"] = page
        _install_back(page, context)
        _apply_orientation(context)   # 扫码页只支持竖屏，不跟随系统自动旋转
        _toast("对准二维码，面板会打印每帧耗时")
        return page.root
    except Exception as error:
        _log("build_view", error)
        from android.widget import TextView
        view = TextView(context)
        view.setText("二维码页面加载失败：%s: %s" % (type(error).__name__, error))
        view.setTextSize(15.0)
        view.setPadding(60, 120, 60, 60)
        return view


def release_page(context=None):
    """FeedbackActivity.onDestroy 回调：只释放自己那个页面。

    重复打开/热更新后旧 Activity 的 onDestroy 会晚于新页面的 build_view 到达，
    无条件释放会把正在显示的那张页面一起停掉：引擎 stop、轮询线程退出、
    SurfaceView 没有生产者，画面就定格成全黑，而 Activity 还活着并持有焦点。
    所以先比对 context，不是自己的页面一律不动（与 ble_midea.api 同一条约定）。
    """
    page = _STATE.get("page")
    if page is None:
        return "no_page"
    if context is not None:
        try:
            if page.context is not context and not bool(context.equals(page.context)):
                return "not_mine"
        except Exception:
            return "not_mine"
    _STATE["page"] = None
    page.release()
    return "released"


def _live_activity():
    """找本模块当前活着的 FeedbackActivity（用于历史遗留死页面自愈）。"""
    from java import jclass
    thread = jclass("android.app.ActivityThread").currentActivityThread()
    field = thread.getClass().getDeclaredField("mActivities")
    field.setAccessible(True)
    records = field.get(thread).values().toArray()
    for record in records:
        af = record.getClass().getDeclaredField("activity")
        af.setAccessible(True)
        activity = af.get(record)
        if activity is None or activity.isFinishing() or activity.isDestroyed():
            continue
        try:
            if str(activity.getIntent().getStringExtra("python_module")) != "qrscan_ui":
                continue
            if activity.getClass().getName().split(".")[-1] != "FeedbackActivity":
                continue
        except Exception:
            continue
        return activity
    return None


def _heal_page():
    """活动还在、页面已释放时就地重建本页。

    宿主 FeedbackActivity.onCreate 的“同模块只保留一个页面”逻辑会把新实例
    finish 掉、只前置旧的 task；如果旧活动里的页面已经释放（历史版本被误释放，
    或热更新后旧页被收走），用户就永远只能看到那张定格的黑屏。这里在打开前
    把旧活动里的页面重建出来，不依赖宿主重新 build_view。
    """
    if _STATE.get("page") is not None:
        return False
    activity = _live_activity()
    if activity is None:
        return False
    try:
        root = build_view(activity)
        activity.setContentView(root)
        _log_event("活动仍存活但页面已释放，就地重建")
        return True
    except Exception as error:
        _log("heal_page", error)
        return False


def open_page(label="二维码扫描"):
    """打开页面（后台线程安全）：走宿主 Companion.start，和行为一致。"""
    def start():
        if _heal_page():
            return
        try:
            from android.app import ActivityThread
            application = ActivityThread.currentApplication()
            if application is None:
                raise RuntimeError("application 为空")
            # 宿主 Companion.start：自己拼 data/extra，签名不随版本漂
            app_cls = application.getClassLoader().loadClass(
                "com.kingzcheung.xime.ui.feedback.FeedbackActivity")
            companion = app_cls.getDeclaredField("Companion")
            companion.setAccessible(True)
            companion.get(None).start(application, "qrscan_ui", str(label))
            _log_event("已调用宿主 Companion.start")
            return
        except Exception as error:
            _log("open_page.companion", error)
        try:
            from android.content import Intent
            from android.net import Uri
            intent = Intent(_app(), _jclass_feedback())
            intent.setData(Uri.parse("xime://feature/qrscan_ui"))
            intent.addFlags(0x10000000 | 0x8000000)
            intent.putExtra("python_module", "qrscan_ui")
            intent.putExtra("python_module_label", str(label))
            _app().startActivity(intent)
        except Exception as error:
            _log("open_page.intent", error)

    _run_main(start)
    return json.dumps({"ok": True, "async": True}, ensure_ascii=False)


def _jclass_feedback():
    from java import jclass
    return jclass("com.kingzcheung.xime.ui.feedback.FeedbackActivity")


# ============================================================ 桌面图标

def _qr_icon_bitmap(size=None):
    """桌面图标：让引擎现编一个真二维码 Bitmap（不碰 Paint/Canvas）。"""
    px = int(size or 192)
    _SIG.setdefault("iconBitmap", ("int",))
    bmp = _call("iconBitmap", _jint(px))
    if bmp is None:
        raise RuntimeError("iconBitmap 返回空")
    return bmp


def pin_shortcut(label="二维码扫描"):
    """桌面固定图标：点击直接打开二维码扫描页面。"""
    try:
        from android.content import Intent
        from android.graphics.drawable import Icon
        from android.net import Uri
        from android.os import Build
        from java import jclass

        if int(Build.VERSION.SDK_INT) < 26:
            return json.dumps({"ok": False, "error": "shortcut_requires_android_8"},
                              ensure_ascii=False)
        context = _ACTIVITY[0] or _app()
        intent = Intent(context, _jclass_feedback())
        intent.setAction("android.intent.action.VIEW")
        intent.setData(Uri.parse("xime://feature/qrscan_ui"))
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_MULTIPLE_TASK)
        intent.putExtra("python_module", "qrscan_ui")
        intent.putExtra("python_module_label", str(label))
        icon = Icon.createWithBitmap(_qr_icon_bitmap(192))
        builder = jclass("android.content.pm.ShortcutInfo$Builder")(context, "xime_qrscan")
        builder.setShortLabel(str(label))
        builder.setLongLabel(str(label))
        builder.setIcon(icon)
        builder.setIntent(intent)
        manager = context.getSystemService(jclass("android.content.Context").SHORTCUT_SERVICE)
        requested = bool(manager.requestPinShortcut(builder.build(), None))
        return json.dumps({"ok": True, "requested": requested, "id": "xime_qrscan",
                           "label": str(label)}, ensure_ascii=False)
    except Exception as error:
        _log("pin_shortcut", error)
        return json.dumps({"ok": False, "error": "%s: %s" % (type(error).__name__, error)},
                          ensure_ascii=False)
