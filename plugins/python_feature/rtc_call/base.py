# @pkg 模块：基础工具（日志 / 主线程投递 / Toast / 密度与颜色缓存）
# @pkg 分隔线（组装时整行剔除）
"""局域网实时音视频通话（纯 Python 壳 + 同目录 Java 实时引擎 dex）。

设计边界（沿用 feature_ble.py / feature_midea.py 的约束）：
- **所有实时链路都在 Java 线程里跑**（AudioRecord / AudioTrack / UDP / 编解码），
  Python 只做信令、状态机、界面，不参与每帧数据，不接 Java -> Python 回调；
- Java 侧只暴露 String / int / Object 参数和 JSON 字符串返回值，Python 轮询
  stats() 和 pollCtrl()；
- 界面只在主线程建，发现/通话/统计全在后台线程；异常只记日志，绝不穿透杀进程；
- 媒体直连局域网 UDP，不经服务器，不受 MQTT 影响。
"""
import json
import threading
import time

_LOG = []
_PROXIES = {}
_PROXY_CACHE_NAME = "_xime_feature_proxy_cache"
_ACTIVE = {}
_MAIN_HANDLER = [None]
_COLOR_CACHE = {}
_DENSITY = {}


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
        Log.e("xime-rtc", detail[:500])
    except Exception:
        print(detail[:500])


def _trace(message):
    try:
        from android.util import Log
        Log.i("xime-rtc", str(message)[:500])
    except Exception:
        print(message)


def _handler():
    if _MAIN_HANDLER[0] is None:
        from android.os import Handler, Looper
        _MAIN_HANDLER[0] = Handler(Looper.getMainLooper())
    return _MAIN_HANDLER[0]


_POST = {"lock": threading.RLock(), "pending": [], "posted": False, "runnable": None}


def _run_pending():
    """主线程执行合并后的回调；单条失败只记日志，绝不杀进程。"""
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

    Chaquopy 的 dynamic_proxy 高频新建会抛 _chaquopyGetType is abstract
    直接杀掉输入法进程，所以只保留一个 Runnable 实例。
    """
    from .ui import _runnable_class  # @pkg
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
    def show():
        try:
            from android.widget import Toast
            Toast.makeText(context, str(text), Toast.LENGTH_SHORT).show()
        except Exception as error:
            _log("toast", error)

    _post(show)


def _app():
    from com.chaquo.python import Python
    return Python.getPlatform().getApplication()


def _sdk_int():
    try:
        from android.os import Build
        return int(Build.VERSION.SDK_INT)
    except Exception:
        return 0
