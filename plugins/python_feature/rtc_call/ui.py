# @pkg 模块：界面公共资源（配色 / 圆角背景 / 回调代理工厂）
from .base import _COLOR_CACHE, _PROXIES, _PROXY_CACHE_NAME, _color, _dp, _log  # @pkg
# @pkg 分隔线（组装时整行剔除）

_BG = "#101216"
_CARD = "#1B1F27"
_CARD2 = "#242A35"
_INK = "#E8EAED"
_MUTED = "#9AA0A6"
_ACCENT = "#1A73E8"
_OK = "#0F9D58"
_WARN = "#D93025"
_LINE = "#2A2F3A"


def _proxy_cache():
    """进程级代理类缓存：模块热更新后仍复用同一批 dynamic_proxy 类。"""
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


def _runnable_class():
    return _proxy_class("rtc.runnable", _make_runnable_class)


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


def _click_class():
    return _proxy_class("rtc.click", _make_click_class)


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


def _key_class():
    return _proxy_class("rtc.key", _make_key_class)


def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    return drawable
