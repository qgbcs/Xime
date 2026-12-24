# @pkg 模块：界面公共资源：配色、尺寸、回调代理工厂、圆角背景
from .base import _PROXIES, _PROXY_CACHE_NAME, _color, _dp, _log  # @pkg
from .engine import Engine  # @pkg
# @pkg 分隔线（组装时整行剔除）
# ============================================================ 界面

_PAGE_BG = "#F5F6F8"
_BAR_BG = "#FFFFFF"
_INK = "#1F2937"
_MUTED = "#6B7280"
_ACCENT = "#1A73E8"
_LINE = "#E8EBF0"
_SOFT = "#F1F3F5"
_OK = "#0F9D58"
_WARN = "#D93025"

_ENGINE = Engine()


def _apply_timing(ac, kind, minutes):
    """把“N 分钟后开/关机”写进控制帧状态（timing_type=0 为相对分钟模式）。"""
    kind = str(kind or "").lower()
    minutes = int(minutes or 0)
    ac.timing_type = 0
    ac.timing_on_switch = 0
    ac.timing_off_switch = 0
    ac.timing_on_minute = 0
    ac.timing_off_minute = 0
    ac.timing_is_valid = 0 if kind == "clear" else 1
    if kind == "off":
        ac.timing_off_switch = 1
        ac.timing_off_minute = minutes
    elif kind == "on":
        ac.timing_on_switch = 1
        ac.timing_on_minute = minutes
    _ENGINE.set_timing("" if kind == "clear" else kind, minutes)


def _proxy_cache():
    """进程级代理类缓存：模块热更新后仍复用同一批 dynamic_proxy 类。

    Chaquopy 的 jclass_cache 对同一组 Java 接口只记住最近创建的 Python 类；
    每次 reload 都重新生成代理类时，旧页面/待执行 Runnable 回传会被错配到
    抽象方法上，抛 NotImplementedError: _chaquopyGetType is abstract。
    """
    try:
        import sys
        import types
        module = sys.modules.get(_PROXY_CACHE_NAME)
        if module is None:
            module = types.ModuleType(_PROXY_CACHE_NAME)
            sys.modules[_PROXY_CACHE_NAME] = module
        return module
    except Exception:
        return None


def _proxy_class(key, factory):
    """按 key 复用代理类；缓存不可用时退回本模块字典（仅降级）。"""
    cache = _proxy_cache()
    if cache is not None:
        cls = getattr(cache, key, None)
        if cls is not None:
            return cls
    cls = _PROXIES.get(key)
    if cls is None:
        cls = factory()
        _PROXIES[key] = cls
    if cache is not None:
        setattr(cache, key, cls)
    return cls


def _runnable_class():
    return _proxy_class("midea.runnable", _make_runnable_class)


def _make_runnable_class():
    from java import dynamic_proxy
    from java.lang import Runnable

    class RunnableProxy(dynamic_proxy(Runnable)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def run(self):
            if self.fn is not None:
                try:
                    self.fn()
                except BaseException as error:
                    _log("runnable", error)

    return RunnableProxy


def _click_class():
    return _proxy_class("midea.click", _make_click_class)


def _touch_class():
    return _proxy_class("midea.touch", _make_touch_class)


def _seek_class():
    # 键名带 v2：代理类会被 _BRIDGE 跨 reload 复用，改了构造签名必须换键才拿得到新类
    return _proxy_class("midea.seek.v2", _make_seek_class)


def _make_seek_class():
    """SeekBar 拖动回调代理：拖动时刷新右侧数字，松手时回调下发。"""
    from android.widget import SeekBar
    from java import dynamic_proxy

    class SeekProxy(dynamic_proxy(SeekBar.OnSeekBarChangeListener)):
        def __init__(self, fn=None, fn_stop=None):
            super().__init__()
            self.fn = fn
            self.fn_stop = fn_stop

        def onProgressChanged(self, _bar, progress, _from_user):
            if self.fn is not None:
                try:
                    self.fn(int(progress))
                except BaseException as error:
                    _log("seek", error)

        def onStartTrackingTouch(self, _bar):
            return None

        def onStopTrackingTouch(self, bar):
            if self.fn_stop is None:
                return None
            try:
                self.fn_stop(int(bar.getProgress()))
            except BaseException as error:
                _log("seek stop", error)
            return None

    return SeekProxy


def _dialog_click_class():
    return _proxy_class("midea.dialogclick.v1", _make_dialog_click_class)


def _make_dialog_click_class():
    from android.content import DialogInterface
    from java import dynamic_proxy

    class DialogClickProxy(dynamic_proxy(DialogInterface.OnClickListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onClick(self, dialog, which):
            if self.fn is not None:
                try:
                    self.fn(dialog, int(which))
                except BaseException as error:
                    _log("dialog click", error)

    return DialogClickProxy


def _text_watch_class():
    return _proxy_class("midea.textwatch.v1", _make_text_watch_class)


def _make_text_watch_class():
    """EditText 文本变化代理：曲线数字框输入时实时同步上方曲线。"""
    from android.text import TextWatcher
    from java import dynamic_proxy

    class TextWatchProxy(dynamic_proxy(TextWatcher)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def afterTextChanged(self, s):
            if self.fn is not None:
                try:
                    text = s.toString() if hasattr(s, "toString") else str(s)
                    self.fn(str(text))
                except BaseException as error:
                    _log("text watch", error)

        def beforeTextChanged(self, s, start, count, after):
            return None

        def onTextChanged(self, s, start, before, count):
            return None

    return TextWatchProxy


def _make_click_class():
    from android.view import View
    from java import dynamic_proxy

    class OnClickProxy(dynamic_proxy(View.OnClickListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onClick(self, _view):
            if self.fn is not None:
                try:
                    self.fn()
                except BaseException as error:
                    _log("click", error)

    return OnClickProxy


def _make_touch_class():
    """触摸回调代理：只用一个 fn(view, event)，长按重复由页面自己用 Handler 驱动。"""
    from android.view import View
    from java import dynamic_proxy

    class OnTouchProxy(dynamic_proxy(View.OnTouchListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onTouch(self, view, event):
            if self.fn is not None:
                try:
                    return bool(self.fn(view, event))
                except BaseException as error:
                    _log("touch", error)
            return False

    return OnTouchProxy


def _key_class():
    return _proxy_class("midea.key", _make_key_class)


def _make_key_class():
    from android.view import View
    from java import dynamic_proxy

    class OnKeyProxy(dynamic_proxy(View.OnKeyListener)):
        def __init__(self, fn=None):
            super().__init__()
            self.fn = fn

        def onKey(self, view, key_code, event):
            if self.fn is not None:
                try:
                    return bool(self.fn(view, key_code, event))
                except BaseException as error:
                    _log("key", error)
            return False

    return OnKeyProxy


def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    return drawable


