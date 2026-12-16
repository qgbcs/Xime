# @pkg 模块：基础工具：会话缓存、日志、主线程投递、Toast
# @pkg 分隔线（组装时整行剔除）
"""美的空调 BLE 直连：单文件纯 Python 实现（协议 + BLE 传输 + 原生界面）。

参照 midea-ble-go 的协议实现逐行移植：
- 密码学：HKDF-SHA256（rootKey）、P-256 ECDH（sessionKey）、AES-128-CCM（tag 8 / nonce 8）；
  设备上没有 cryptography/pycryptodome，全部用纯 Python 实现，零第三方依赖。
- 三层帧：conn(AA 55 LEN SEQ TYPE body CHK) / security(CMD SEQ LEN body) / biz(TYPE LEN 00 body CHK)。
- 握手：T1 getVersion -> C1(openID6, rootKey) -> C2(空) -> C3(pub64||Cipher(advertisData)) -> 业务 C4。
- 业务：查询帧 0x41 / 控制帧 0x40 / 状态帧 0xC0（含 crc8_854）。

约束沿用 feature_filebrowser.py：
- build_view 在主线程执行，只建 View；扫描、握手、收发等耗时操作全部在后台线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存。
"""
import hashlib
import hmac
import json
import os
import queue
import secrets
import threading
import time

try:
    import feature_midea_ble as _ble
except Exception:   # 持久桥模块缺失时退回旧行为，只降级
    _ble = None

_LOG = []

_PROXIES = {}
_PROXY_CACHE_NAME = "_xime_feature_proxy_cache"
_ACTIVE = {}
_MAIN_HANDLER = [None]
_COLOR_CACHE = {}
_DENSITY = {}
_SCAN_SECONDS = 10.0   # 单次扫描时长：到点自动停止，避免长时间扫描被系统降频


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
        Log.e("xime-midea", detail[:500])
    except Exception:
        print(detail[:500])


def _trace(message):
    try:
        from android.util import Log
        Log.i("xime-midea", str(message)[:500])
    except Exception:
        print(message)


def _handler():
    if _MAIN_HANDLER[0] is None:
        from android.os import Handler, Looper
        _MAIN_HANDLER[0] = Handler(Looper.getMainLooper())
    return _MAIN_HANDLER[0]


_POST = {"lock": threading.RLock(), "pending": [], "posted": False, "runnable": None}


def _run_pending():
    """主线程执行合并后的回调；单条失败只记日志，绝不让异常穿透杀进程。"""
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

    Chaquopy 17 的 dynamic_proxy 在高频新建代理时会随机抛
    NotImplementedError: DynamicProxy._chaquopyGetType is abstract，
    直接杀掉输入法进程；UI 刷新属于可降级的边缘功能，这里只保留一个
    Runnable 实例并按回调去重，避免高频新建代理。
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
    """Toast 一律投递到主线程：后台上来的调用（如桌面动作图标）没有 Looper，
    直接 makeText 会抛 RuntimeException；代理类复用交给 _post 处理。
    """
    def show():
        try:
            from android.widget import Toast
            Toast.makeText(context, str(text), Toast.LENGTH_SHORT).show()
        except Exception as error:
            _log("toast", error)

    _post(show)


def _hex(data):
    return "".join("%02x" % (item & 0xFF) for item in data)


