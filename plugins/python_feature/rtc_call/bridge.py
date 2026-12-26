# @pkg 模块：Java 实时引擎桥（dex 落盘加载 + 反射调用）
from .base import _app, _log, _sdk_int  # @pkg
from .dex import _DEX_B64  # @pkg
# @pkg 分隔线（组装时整行剔除）
import base64
import hashlib
import json
import os
import sys
import types

_DEX_NAME = "rtc_peer.dex"
_CLASS = "com.qgb.rtc.RtcBridge"


def _bridge_cache():
    """桥缓存钉在 sys.modules 里。

    模块热更新时会重新执行 import，若这里重新 DexClassLoader 加载一次，
    会得到**另一个 Class 对象**，Java 静态字段（socket/线程）全部重置，
    旧线程变成孤儿。换成进程级缓存后 reload 也只复用同一份静态状态。
    """
    name = "_xime_rtc_bridge"
    mod = sys.modules.get(name)
    if mod is None:
        mod = types.ModuleType(name)
        mod.cache = {}
        sys.modules[name] = mod
    return mod.cache


_BRIDGE = _bridge_cache()
_BRIDGE.setdefault("methods", {})

# 方法签名：反射 getMethod 必须给出精确的形参类型
# int / boolean 要用 TYPE 常量，其余用类名
_SIG = {
    "buildTag": (),
    "caps": ("java.lang.Object",),
    "localIps": (),
    "start": ("int",),
    "setPeer": ("java.lang.String", "int"),
    "audioStart": ("java.lang.Object",),
    "audioStop": (),
    "setMute": ("int",),
    "setSpeaker": ("int",),
    "sendCtrl": ("java.lang.String",),
    "pollCtrl": (),
    "videoStart": ("int", "java.lang.Object", "java.lang.Object", "java.lang.Object",
                   "int", "int", "int", "int"),
    "videoCsd": ("int", "java.lang.String"),
    "videoDecode": ("int", "java.lang.Object"),
    "setTorch": ("int", "int"),
    "videoStop": (),
    "videoStopCam": ("int",),
    "pingShortcut": ("java.lang.Object", "java.lang.String"),
    "pinShortcut": ("java.lang.Object", "java.lang.String"),
    "ping": (),
    "stats": (),
    "stop": (),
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


def _dex_path():
    """把内嵌 dex 落到可写目录，文件名带 digest。

    同一路径重写 dex 时 ART 会沿用 code_cache 里旧的 oat/vdex，
    导致新加的 Java 方法看不见（NoSuchMethod）；改成带 digest
    的新文件名后每次都是全新路径，彻底绕开缓存。
    """
    data = base64.b64decode(_DEX_B64 or "")
    if not data:
        raise RuntimeError("rtc_peer.dex 为空（未编入）")
    digest = hashlib.md5(data).hexdigest()[:8]
    directory = os.path.join(_files_dir(), "site-packages")
    if not os.path.isdir(directory):
        os.makedirs(directory)
    name = "rtc_peer_%s.dex" % digest
    path = os.path.join(directory, name)
    if os.path.exists(path):
        try:
            if os.path.getsize(path) == len(data):
                return _lock(path)
        except Exception:
            pass
        try:
            os.chmod(path, 0o644)
        except Exception:
            pass
    with open(path, "wb") as handle:
        handle.write(data)
    # 清掉旧版本：已被映射的文件删了也安全（inode 延寿）。
    try:
        for item in os.listdir(directory):
            if (item.startswith("rtc_peer") and item.endswith(".dex")
                    and item != name):
                try:
                    os.remove(os.path.join(directory, item))
                except Exception:
                    pass
    except Exception:
        pass
    return _lock(path)


def _lock(path):
    if _sdk_int() >= 34:
        try:
            os.chmod(path, 0o444)
        except Exception:
            pass
    return path


def _bridge_class():
    # 进程内只加载一次同名类。
    # 若 dex 变了就在同一个 ClassLoader 里再 load 一次，旧类的 ArtMethod /
    # DexCache 会随旧 loader 被回收，而旧实例（RtcNet 线程、解码器回调）仍
    # 被 Java static 和 Python 钉着 —— GC 扫到已释放引用直接 SIGSEGV /
    # "GC tried to mark invalid reference"，整个输入法进程崩溃。
    # 所以这里只标记 stale，热更新的 Java 改动需重启进程才生效。
    digest = hashlib.md5((_DEX_B64 or "").encode("utf-8")).hexdigest()
    cls = _BRIDGE.get("cls")
    if cls is not None:
        if _BRIDGE.get("digest") != digest:
            _BRIDGE["stale"] = True
        return cls
    path = _dex_path()
    from java import jclass
    from java.lang import Thread
    loader_cls = jclass("dalvik.system.DexClassLoader")
    parent = Thread.currentThread().getContextClassLoader()
    loader = loader_cls(path, os.path.dirname(path), None, parent)
    cls = loader.loadClass(_CLASS)
    _BRIDGE["cls"] = cls
    _BRIDGE["loader"] = loader
    _BRIDGE["methods"] = {}
    _BRIDGE["digest"] = digest
    _BRIDGE["stale"] = False
    return cls


def stale():
    """当前进程内 Java 类是否落后于内嵌 dex（需重启 app 生效）。"""
    return bool(_BRIDGE.get("stale"))


def _jtype(name):
    from java import jclass
    if name == "int":
        return jclass("java.lang.Integer").TYPE
    if name == "boolean":
        return jclass("java.lang.Boolean").TYPE
    return jclass(name)


def _call(name, *args):
    cls = _bridge_class()
    methods = _BRIDGE.setdefault("methods", {})
    method = methods.get(name)
    if method is None:
        names = _SIG.get(name) or ()
        if names:
            method = cls.getMethod(name, *[_jtype(item) for item in names])
        else:
            method = cls.getMethod(name)
        methods[name] = method
    return method.invoke(None, *args)


def _loads(text):
    try:
        return json.loads(str(text))
    except Exception as error:
        return {"error": "%s: %s" % (type(error).__name__, str(text)[:200])}


def _int_arg(value):
    from java import jclass
    return jclass("java.lang.Integer")(int(value))


# ============================================================ 对外包装

def version():
    try:
        return str(_call("buildTag"))
    except Exception as error:
        return "err:%s" % error


def caps():
    return _loads(_call("caps", _app()))


def local_ips():
    try:
        return list(_loads(_call("localIps")) or [])
    except Exception as error:
        _log("localIps", error)
        return []


def net_start(port=0):
    return _loads(_call("start", _int_arg(port)))


def set_peer(host, port):
    return _loads(_call("setPeer", str(host), _int_arg(port)))


def audio_start():
    return _loads(_call("audioStart", _app()))


def audio_stop():
    try:
        _call("audioStop")
    except Exception as error:
        _log("audioStop", error)


def set_mute(on):
    try:
        _call("setMute", _int_arg(1 if on else 0))
    except Exception as error:
        _log("setMute", error)


def set_speaker(on):
    try:
        _call("setSpeaker", _int_arg(1 if on else 0))
    except Exception as error:
        _log("setSpeaker", error)


def send_ctrl(payload):
    try:
        return int(_call("sendCtrl", json.dumps(payload, ensure_ascii=False)))
    except Exception as error:
        _log("sendCtrl", error)
        return 0


def poll_ctrl():
    try:
        text = _call("pollCtrl")
    except Exception as error:
        _log("pollCtrl", error)
        return None
    if not text:
        return None
    return _loads(text)


def net_stats():
    try:
        return _loads(_call("stats"))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}


def video_start(cam=0, preview_surface=None, remote_surface=None, width=640, height=480,
                fps=15, kbps=500):
    return _loads(_call("videoStart", _int_arg(cam), _app(), preview_surface, remote_surface,
                        _int_arg(width), _int_arg(height), _int_arg(fps), _int_arg(kbps)))


def video_csd(cam, b64):
    try:
        return _loads(_call("videoCsd", _int_arg(cam), str(b64 or "")))
    except Exception as error:
        _log("videoCsd", error)
        return {"ok": False, "error": str(error)}


def video_decode(cam, remote_surface=None):
    """只解码这一路：本机不采集时也能显示对端画面（不占相机）。"""
    try:
        return _loads(_call("videoDecode", _int_arg(cam), remote_surface))
    except Exception as error:
        _log("videoDecode", error)
        return {"ok": False, "error": str(error)}


def set_torch(cam, on):
    """手电筒开关（0=前 1=后）；没有相机时返回 error，不抛。"""
    try:
        return _loads(_call("setTorch", _int_arg(cam), _int_arg(1 if on else 0)))
    except Exception as error:
        _log("setTorch", error)
        return {"ok": False, "error": str(error)}


def video_stop_cam(cam):
    try:
        _call("videoStopCam", _int_arg(cam))
    except Exception as error:
        _log("videoStopCam", error)


def ping():
    """发一个 ping；RTT 在 Java 收包线程算，回来后用 net_stats()['rttMs'] 读。"""
    try:
        return int(_call("ping"))
    except Exception as error:
        return 0


def video_stop():
    try:
        _call("videoStop")
    except Exception as error:
        _log("videoStop", error)


def stop():
    try:
        _call("stop")
    except Exception as error:
        _log("stop", error)
    # 绝不清缓存：缓存钉住 Class 与 ClassLoader，避免旧实例变成孤儿。


def pin_shortcut(label="RTC"):
    """固定桌面图标：点击直接进 RTC 页面（不需 MQTT 指令）。

    逻辑在内嵌 dex 的 ShortcutHelper，不依赖 apk 的 RpcUiController 版本。
    """
    try:
        from android.app import ActivityThread
        context = ActivityThread.currentApplication()
        return str(_call("pinShortcut", context, str(label)))
    except Exception as error:
        _log("pin_shortcut", error)
        return "{\"ok\": false, \"error\": \"%s\"}" % str(error).replace('"', "'")
