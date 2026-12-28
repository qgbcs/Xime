"""文件浏览器：全部界面元素由 Python 调用 Android 原生控件绘制。

界面参照 Material Files：顶部标题栏 + 面包屑 + 紧凑文件列表 + 底部操作栏。
约束沿用 feature_feedback.py：
- build_view 在主线程执行，只建 View；目录扫描、复制、删除等耗时操作全部放后台线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存，避免二次建类导致回调崩溃。

不联网、不上传任何内容，只读写本机文件系统。
"""
import json
import math
import os
import shutil
import threading
import time

_ROOT = "/storage/emulated/0"
_MAX_RENDER = 300          # 单次最多渲染条目，超出给“加载更多”
_RENDER_CHUNK = 10         # 每块建行数：单行约 10ms JNI，块太大首屏/滚动会卡；分块后首帧就能看到前几行
_SEARCH_LIMIT = 300        # 搜索结果上限
_SEARCH_VISIT = 30000      # 搜索最多访问的目录项，避免卡死

_PAGE_BG = "#F7F8FA"
_BAR_BG = "#FFFFFF"
_INK = "#1F2937"

# 临时验证开关：在顶栏标出 adb 点不到的高度（0 表示直接取状态栏 inset）
_DBG_MARK_UNTOUCHABLE = True
_DBG_CUTOFF = 0
_MUTED = "#6B7280"
_ACCENT = "#1A73E8"
_LINE = "#ECEFF3"
_SOFT = "#F1F3F5"
_SELECT_BG = "#E8F0FE"

_DIR_COLOR = "#F0B429"
_BADGE_GROUPS = (
    ("#43A047", "jpg jpeg png gif webp bmp heic svg ico"),
    ("#E53935", "mp4 mkv avi mov 3gp webm flv"),
    ("#8E24AA", "mp3 flac wav ogg m4a aac amr"),
    ("#FB8C00", "zip rar 7z tar gz xz bz2"),
    ("#3949AB", "apk xapk"),
    ("#607D8B", "txt md json py js ts kt java xml html css yml yaml sh log ini conf toml"),
    ("#1E88E5", "doc docx pdf ppt pptx xls xlsx csv"),
)
_EXT_COLOR = {}
for _color_value, _names in _BADGE_GROUPS:
    for _each in _names.split():
        _EXT_COLOR[_each] = _color_value

_PROXIES = {}
_ACTIVE = {}
_CLIP = {"mode": None, "paths": []}   # 跨页面共享的复制/移动剪贴板
_CLIP_LOCK = threading.RLock()
_MAIN_HANDLER = [None]
_DENSITY = {}
_COLOR_CACHE = {}
_START_PATH = [0.0, None]   # 桌面图标带来的直达目录：[时间戳, 路径]


def _take_start_path():
    """取一次「桌面图标」带来的直达目录；3 秒内有效，避免之后的普通打开被带偏。"""
    stamp, path = _START_PATH
    _START_PATH[0] = 0.0
    _START_PATH[1] = None
    if not path or time.time() - stamp > 3.0:
        return None
    return path if os.path.isdir(path) else None


def _emoji_icon(context, text="📁", size_dp=48):
    """桌面图标：白底圆角 + 居中 emoji，和输入法菜单里「📁 文件浏览」的图标一致。"""
    from android.graphics import Bitmap, Canvas, Paint, Typeface
    from android.graphics.drawable import Icon

    px = _dp(context, size_dp)
    bitmap = Bitmap.createBitmap(px, px, Bitmap.Config.ARGB_8888)
    canvas = Canvas(bitmap)
    paint = Paint()
    paint.setAntiAlias(True)
    paint.setARGB(255, 255, 255, 255)   # 不透明白底；用 setARGB 绕开 setColor 的 ColorSpace 校验
    canvas.drawRoundRect(0.0, 0.0, float(px), float(px), px * 0.22, px * 0.22, paint)
    paint.setTextSize(px * 0.62)
    paint.setTextAlign(Paint.Align.CENTER)
    paint.setTypeface(Typeface.DEFAULT)
    metrics = paint.getFontMetrics()
    canvas.drawText(text, px / 2.0, px / 2.0 - (metrics.ascent + metrics.descent) / 2.0, paint)
    return Icon.createWithBitmap(bitmap)


def _pin_shortcut(context, path, label):
    """给目录创建桌面图标（Android 8+ 的固定快捷方式）。

    图标 Intenter 指向宿主无界面的 ShortcutActionActivity，再由它调回
    shortcut_open(path=...) 打开本页面，所以不需要改宿主、不新增 Activity。
    任何失败都只返回文案，绝不抛给主流程。
    """
    from android.content import Intent
    from android.content.pm import ShortcutInfo
    from com.kingzcheung.xime.ui.shortcut import ShortcutActionActivity

    manager = context.getSystemService("shortcut")
    if manager is None:
        return "系统不支持"
    if not manager.isRequestPinShortcutSupported():
        return "桌面不支持固定图标"

    intent = Intent(context, ShortcutActionActivity)
    intent.setAction(Intent.ACTION_VIEW)
    intent.putExtra("python_module", "filebrowser_ui")
    intent.putExtra("python_func", "shortcut_open")
    intent.putExtra("python_args", json.dumps({"path": path, "label": label}, ensure_ascii=False))

    builder = ShortcutInfo.Builder(context, "fb-" + str(abs(hash(path))))
    builder.setShortLabel(label[:8])
    builder.setLongLabel(label[:60])
    builder.setIcon(_emoji_icon(context))
    builder.setIntent(intent)
    if manager.requestPinShortcut(builder.build(), None):
        return "已放桌面：%s" % label
    return "桌面拒绝创建：%s" % label


# ---------------------------------------------------------------- 基础工具

def _dp(context, value):
    density = _DENSITY.get(id(context))
    if density is None:
        density = context.getResources().getDisplayMetrics().density
        _DENSITY[id(context)] = density
    return int(value * density + 0.5)


def _status_bar(context):
    """状态栏高度（px）：edge-to-edge 下顶栏要留出这段，避免压住电量/时间。"""
    try:
        resources = context.getResources()
        ident = resources.getIdentifier("status_bar_height", "dimen", "android")
        if ident > 0:
            return int(resources.getDimensionPixelSize(ident))
    except Exception:
        pass
    return _dp(context, 24)


def _signed(value):
    """Java int 是 32 位有符号：0xFF00E676 / 0x80000000 这类要先转负数，否则 OverflowError。"""
    value = int(value) & 0xFFFFFFFF
    return value - 0x100000000 if value > 0x7FFFFFFF else value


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
    try:
        from android.util import Log
        Log.e("xime-filebrowser", detail[:500])
    except Exception:
        print(detail[:500])


def _trace(message):
    try:
        from android.util import Log
        Log.i("xime-filebrowser", message)
    except Exception:
        print(message)


def _handler():
    if _MAIN_HANDLER[0] is None:
        from android.os import Handler, Looper
        _MAIN_HANDLER[0] = Handler(Looper.getMainLooper())
    return _MAIN_HANDLER[0]


def _post(fn):
    """投递到主线程：RPC/后台线程直接改 View 会崩，必须走 Handler。"""
    _handler().post(_runnable_class()(fn))


def _toast(context, text):
    try:
        from android.widget import Toast
        Toast.makeText(context, str(text), Toast.LENGTH_SHORT).show()
    except Exception as error:
        _log("toast", error)


_ROUNDED_CACHE = {}


def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    key = (fill, radius_dp, stroke, stroke_dp)
    hit = _ROUNDED_CACHE.get(key)
    if hit is not None:
        return hit      # 圆角背景是静态的，同类共享一个 drawable，省掉每行新建的开销
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    if len(_ROUNDED_CACHE) < 64:
        _ROUNDED_CACHE[key] = drawable
    return drawable


def _fmt_size(size):
    value = float(size or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            if unit == "B":
                return "%d B" % int(value)
            return "%.1f %s" % (value, unit)
        value /= 1024.0
    return "%d B" % int(size or 0)


def _fmt_time(mtime_ms):
    if not mtime_ms:
        return ""
    try:
        stamp = time.localtime(int(mtime_ms) / 1000.0)
        if stamp.tm_year == time.localtime().tm_year:
            return time.strftime("%m-%d %H:%M", stamp)
        return time.strftime("%Y-%m-%d", stamp)
    except Exception:
        return ""


def _ext_of(name):
    ext = os.path.splitext(str(name))[1].lower().lstrip(".")
    return ext


def _badge_text(item):
    if item.get("dir"):
        return "DIR"
    ext = _ext_of(item.get("name") or "")
    if not ext:
        return "·"
    return ext[:4].upper()


def _badge_color(item):
    if item.get("dir"):
        return _DIR_COLOR
    return _EXT_COLOR.get(_ext_of(item.get("name") or ""), "#90A4AE")


def _norm(path):
    text = str(path or "").strip()
    if not text:
        return ""
    return os.path.normpath(text)


def _parent(path):
    path = _norm(path)
    if not path or path == "/":
        return "/"
    return os.path.dirname(path) or "/"


def _friendly(path):
    path = _norm(path)
    if path == _ROOT:
        return "内部存储"
    if path == "/":
        return "根目录"
    return os.path.basename(path) or path


def _crumbs(path):
    """面包屑：[(显示名, 完整路径)]；过深时折叠中间层级。"""
    path = _norm(path)
    crumbs = []
    if path == _ROOT or path.startswith(_ROOT + os.sep):
        crumbs.append(("内部存储", _ROOT))
        rest = path[len(_ROOT):].strip("/")
        base = _ROOT
        if rest:
            for part in rest.split("/"):
                if not part:
                    continue
                base = base + "/" + part
                crumbs.append((part, base))
    elif path == "/":
        crumbs = [("根目录", "/")]
    else:
        crumbs = [("根目录", "/")]
        base = ""
        for part in path.strip("/").split("/"):
            if not part:
                continue
            base = base + "/" + part
            crumbs.append((part, base))
    if len(crumbs) > 5:
        crumbs = crumbs[:1] + [("…", None)] + crumbs[-3:]
    return crumbs


_BRIEF_CACHE = {}
_BRIEF_LIMIT = 2000        # 单个文件夹最多数 2000 个直接子项
_BRIEF_PATHS = 4096        # 缓存条目上限
_BRIEF_BATCH = 24          # 每批量提交多少个 meta 文本（减少主线程重排次数）

_VIEW_CACHE = {}           # path -> 已建好的行视图 + 滚动位置；回退时直接复用，不用再建 view
_VIEW_CACHE_DIRS = 6       # 最多缓存几个目录
_VIEW_CACHE_ROWS = 1600    # 缓存的总行数上限，超了整体丢弃
_FIRST_ROWS = 16           # 进目录先建多少行（一屏 15 行 + 1），其余等滚动到接近底部再建
_GROW_ROWS = 8             # 每次续建多少行
_GROW_AHEAD = 2400         # 距底部还有多少像素就开始续建（约一屏）
_GROW_EDGE = 260           # 已经贴到底部时，即使手指还在滑也补一批，否则滚不动
_GROW_TICK = 80            # 续建轮询间隔（毫秒），避免一次性占满主线程


def _dir_brief(path, stamp):
    """只读一层：返回 (直接子项数, 直接文件大小合计, 是否被截断)。

    不递归；目录 mtime 未变时复用缓存，刷新列表不会重复扫。
    """
    hit = _BRIEF_CACHE.get(path)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    count = 0
    size = 0
    more = False
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if count >= _BRIEF_LIMIT:
                    more = True
                    break
                count += 1
                try:
                    if not entry.is_dir(follow_symlinks=False):
                        size += int(entry.stat(follow_symlinks=False).st_size)
                except OSError:
                    pass
    except OSError:
        return None
    brief = (count, size, more)
    if len(_BRIEF_CACHE) >= _BRIEF_PATHS:
        _BRIEF_CACHE.clear()
    _BRIEF_CACHE[path] = (stamp, brief)
    return brief


def _scan(path, show_hidden=False, dir_info=False):
    items = []
    with os.scandir(path) as entries:
        for entry in entries:
            name = entry.name
            if not show_hidden and name.startswith("."):
                continue
            try:
                is_dir = bool(entry.is_dir(follow_symlinks=False))
                info = entry.stat(follow_symlinks=False)
                size = int(info.st_size)
                mtime = int(info.st_mtime * 1000)
            except OSError:
                is_dir = False
                size = 0
                mtime = 0
            item = {"name": name, "path": entry.path, "dir": is_dir,
                    "size": size, "mtime": mtime}
            if is_dir and dir_info:
                item["brief"] = _dir_brief(entry.path, mtime)
            items.append(item)
    return items


def _same_items(old, new):
    """判断两次扫描结果是否完全一致：一致就不用重建任何一行。"""
    if len(old) != len(new):
        return False
    for left, right in zip(old, new):
        if (left.get("path") != right.get("path")
                or left.get("size") != right.get("size")
                or left.get("mtime") != right.get("mtime")
                or bool(left.get("dir")) != bool(right.get("dir"))):
            return False
    return True


def _sorted(items, key, asc):
    def sort_key(item):
        if key == "size":
            return item.get("size") or 0
        if key == "time":
            return item.get("mtime") or 0
        if key == "type":
            return _ext_of(item.get("name") or "")
        return str(item.get("name") or "").lower()

    dirs = [item for item in items if item.get("dir")]
    files = [item for item in items if not item.get("dir")]
    dirs.sort(key=sort_key, reverse=not asc)
    files.sort(key=sort_key, reverse=not asc)
    return dirs + files


def _unique_dest(target):
    """目标已存在时追加 (1)(2)…，避免覆盖。"""
    if not os.path.exists(target):
        return target
    folder, name = os.path.split(target)
    stem, ext = os.path.splitext(name)
    index = 1
    while True:
        candidate = os.path.join(folder, "%s (%d)%s" % (stem, index, ext))
        if not os.path.exists(candidate):
            return candidate
        index += 1


def _remove_any(path):
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def _copy_any(src, dest):
    if os.path.isdir(src) and not os.path.islink(src):
        shutil.copytree(src, dest)
    else:
        shutil.copy2(src, dest)


def _mime_of(path):
    try:
        from android.webkit import MimeTypeMap
        ext = _ext_of(path)
        if ext:
            mime = MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)
            if mime:
                return str(mime)
    except Exception as error:
        _log("mime", error)
    return "application/octet-stream"


def _relax_file_uri():
    """targetSdk>=24 后 file:// 分享会被 StrictMode 拦截；本页只做本机浏览，放宽即可。"""
    try:
        from android.os import StrictMode
        StrictMode.setVmPolicy(StrictMode.VmPolicy.Builder().build())
    except Exception as error:
        _log("relax file uri", error)


_BOOKMARK_FILE = "filebrowser_bookmarks.json"


def _bookmarks_path(context):
    try:
        return os.path.join(str(context.getFilesDir().getAbsolutePath()), _BOOKMARK_FILE)
    except Exception:
        return None


def _default_bookmarks():
    return [{"name": "内部存储", "path": _ROOT},
            {"name": "Download", "path": os.path.join(_ROOT, "Download")},
            {"name": "DCIM", "path": os.path.join(_ROOT, "DCIM")},
            {"name": "Pictures", "path": os.path.join(_ROOT, "Pictures")},
            {"name": "Documents", "path": os.path.join(_ROOT, "Documents")}]


def _load_bookmarks(context):
    path = _bookmarks_path(context)
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and item.get("path")]
        except Exception as error:
            _log("load bookmarks", error)
    return _default_bookmarks()


def _save_bookmarks(context, bookmarks):
    path = _bookmarks_path(context)
    if not path:
        return
    temp = path + ".tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(bookmarks, handle, ensure_ascii=False)
        os.replace(temp, path)
    except Exception as error:
        _log("save bookmarks", error)


# 记住的打开方式：后缀 -> {package, activity}
_OPEN_WITH_FILE = "filebrowser_open_with.json"


def _open_with_path(context):
    try:
        return os.path.join(str(context.getFilesDir().getAbsolutePath()), _OPEN_WITH_FILE)
    except Exception:
        return None


def _load_open_with(context):
    path = _open_with_path(context)
    if path and os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict):
                return {str(key).lower(): value for key, value in data.items()
                        if isinstance(value, dict)}
        except Exception as error:
            _log("load open with", error)
    return {}


def _save_open_with(context, mapping):
    path = _open_with_path(context)
    if not path:
        return
    temp = path + ".tmp"
    try:
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(mapping, handle, ensure_ascii=False, indent=2)
        os.replace(temp, path)
    except Exception as error:
        _log("save open with", error)


def _install_back_handler(context, page):
    """把返回键挂到内容根视图：根视图持有焦点，按键先经过它，Kotlin 宿主无需改动。"""
    try:
        root = page.root
        listener = _key_class()(page._on_key)
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(listener)
        root.requestFocus()
        # 搜索框会抢焦点，也必须挂监听，否则返回键会落到 Activity 默认行为直接退出
        search_edit = getattr(page, "search_edit", None)
        if search_edit is not None:
            search_edit.setOnKeyListener(listener)
        # 路径编辑框同样会抢焦点：长按/点空白进入编辑态后，返回键必须落到这里逐级收敛
        path_edit = getattr(page, "path_edit", None)
        if path_edit is not None:
            path_edit.setOnKeyListener(listener)
    except Exception as error:
        _log("install back handler", error)


def _install_back_invoked(page, context):
    """API 33+ 手势返回：注册系统 Back 回调，避免 Activity 直接 finish。"""
    try:
        from android.os import Build
        if int(Build.VERSION.SDK_INT) < 33:
            return
        from java import dynamic_proxy, jclass
        callback_cls = jclass("android.window.OnBackInvokedCallback")
        dispatcher_cls = jclass("android.window.OnBackInvokedDispatcher")

        class BackInvokedProxy(dynamic_proxy(callback_cls)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onBackInvoked(self):
                if self.fn is not None:
                    try:
                        self.fn()
                    except BaseException as error:
                        _log("back invoked", error)

        proxy = BackInvokedProxy(page.handle_back)
        dispatcher = context.getOnBackInvokedDispatcher()
        dispatcher.registerOnBackInvokedCallback(int(dispatcher_cls.PRIORITY_DEFAULT), proxy)
        page._back_dispatcher = dispatcher
        page._back_callback = proxy
    except Exception as error:
        _log("install back invoked", error)


def _apply_fullscreen(context):
    """风格统一：状态栏保留且透明（能看见电量/时间），只隐藏导航栏；内容延伸到状态栏后面。"""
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
                 | int(View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY)
                 | int(View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR))  # 白底顶栏 → 深色状态栏图标
        decor.setSystemUiVisibility(flags)
        try:
            window.clearFlags(0x00000400)  # 去掉 FLAG_FULLSCREEN，别把状态栏一起藏了
            # 0x04000000 是 FLAG_TRANSLUCENT_STATUS：系统会在状态栏后面糊一层灰蒙层，
            # 看着就是"没顶住全屏"。真正要的是 0x80000000 FLAG_DRAWS_SYSTEM_BAR_BACKGROUNDS。
            window.clearFlags(0x04000000)
            window.addFlags(_signed(0x80000000))  # 超过 int32，必须传负数
            window.setStatusBarColor(0x00000000)
            # 关掉系统给状态栏加的黑色对比度蒙层，否则顶部一条灰带，看着像没顶住全屏
            window.setStatusBarContrastEnforced(False)
            window.setNavigationBarContrastEnforced(False)
        except Exception as error:
            _log("status bar color", error)
    except Exception as error:
        _log("apply fullscreen", error)


def _install_fullscreen(page, context):
    """内容画到 y=0（被系统状态栏盖住，如 Android 15 强制 edge-to-edge）时才真正全屏。"""
    try:
        root = page.root
        holder = {"listener": None, "done": False}

        def check():
            try:
                if holder.get("done"):
                    return
                holder["done"] = True
                listener = holder.get("listener")
                if listener is not None:
                    try:
                        root.getViewTreeObserver().removeOnGlobalLayoutListener(listener)
                    except Exception:
                        pass
                    holder["listener"] = None
                location = [0, 0]
                root.getLocationOnScreen(location)
                if int(location[1]) <= 0:
                    _apply_fullscreen(context)
                    # 内容顶到 y=0（顶住全屏）；顶栏自己让出状态栏，按钮随之下移但仍紧凑
                    try:
                        page.apply_status_inset()
                    except Exception as error:
                        _log("status inset", error)
            except Exception as error:
                _log("fullscreen layout", error)

        listener = _global_layout_class()(check)
        holder["listener"] = listener
        root.getViewTreeObserver().addOnGlobalLayoutListener(listener)
    except Exception as error:
        _log("install fullscreen", error)


# ---------------------------------------------------------------- 回调代理

def _click_class():
    cls = _PROXIES.get("click")
    if cls is None:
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

        cls = _PROXIES["click"] = OnClickProxy
    return cls


def _long_click_class():
    cls = _PROXIES.get("long_click")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class OnLongClickProxy(dynamic_proxy(View.OnLongClickListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onLongClick(self, _view):
                if self.fn is not None:
                    try:
                        return bool(self.fn())
                    except BaseException as error:
                        _log("long click", error)
                return False

        cls = _PROXIES["long_click"] = OnLongClickProxy
    return cls


def _editor_class():
    cls = _PROXIES.get("editor")
    if cls is None:
        from android.widget import TextView
        from java import dynamic_proxy

        class OnEditorProxy(dynamic_proxy(TextView.OnEditorActionListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onEditorAction(self, view, action_id, event):
                if self.fn is not None:
                    try:
                        return bool(self.fn(view, action_id, event))
                    except BaseException as error:
                        _log("editor action", error)
                return False

        cls = _PROXIES["editor"] = OnEditorProxy
    return cls


def _focus_class():
    cls = _PROXIES.get("focus")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class OnFocusProxy(dynamic_proxy(View.OnFocusChangeListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onFocusChange(self, view, has_focus):
                if self.fn is not None:
                    try:
                        self.fn(view, bool(has_focus))
                    except BaseException as error:
                        _log("focus change", error)

        cls = _PROXIES["focus"] = OnFocusProxy
    return cls


def _shared_click_class():
    """整张列表共用一个 OnClickListener：每行新建 proxy 在 Chaquopy 上约 9ms，太贵。"""
    cls = _PROXIES.get("shared_click")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class OnClickShared(dynamic_proxy(View.OnClickListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onClick(self, view):
                if self.fn is not None:
                    try:
                        self.fn(view)
                    except BaseException as error:
                        _log("click", error)

        cls = _PROXIES["shared_click"] = OnClickShared
    return cls


def _shared_long_class():
    cls = _PROXIES.get("shared_long")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class OnLongShared(dynamic_proxy(View.OnLongClickListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onLongClick(self, view):
                if self.fn is not None:
                    try:
                        return bool(self.fn(view))
                    except BaseException as error:
                        _log("long click", error)
                return False

        cls = _PROXIES["shared_long"] = OnLongShared
    return cls


def _touch_class():
    cls = _PROXIES.get("touch")
    if cls is None:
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

        cls = _PROXIES["touch"] = OnTouchProxy
    return cls


def _key_class():
    cls = _PROXIES.get("key")
    if cls is None:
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

        cls = _PROXIES["key"] = OnKeyProxy
    return cls


def _global_layout_class():
    cls = _PROXIES.get("layout")
    if cls is None:
        from android.view import ViewTreeObserver
        from java import dynamic_proxy

        class LayoutProxy(dynamic_proxy(ViewTreeObserver.OnGlobalLayoutListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onGlobalLayout(self):
                if self.fn is not None:
                    try:
                        self.fn()
                    except BaseException as error:
                        _log("global layout", error)

        cls = _PROXIES["layout"] = LayoutProxy
    return cls


def _runnable_class():
    cls = _PROXIES.get("runnable")
    if cls is None:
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

        cls = _PROXIES["runnable"] = RunnableProxy
    return cls


def _watcher_class():
    cls = _PROXIES.get("watcher")
    if cls is None:
        from android.text import TextWatcher
        from java import dynamic_proxy

        class WatcherProxy(dynamic_proxy(TextWatcher)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def beforeTextChanged(self, _text, _start, _count, _after):
                return None

            def onTextChanged(self, _text, _start, _before, _count):
                return None

            def afterTextChanged(self, text):
                if self.fn is not None:
                    try:
                        self.fn(str(text or ""))
                    except BaseException as error:
                        _log("text watcher", error)

        cls = _PROXIES["watcher"] = WatcherProxy
    return cls


def _dialog_click_class():
    cls = _PROXIES.get("dialog_click")
    if cls is None:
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

        cls = _PROXIES["dialog_click"] = DialogClickProxy
    return cls


# ---------------------------------------------------------------- 对话框

def _dialog_confirm(context, title, message, on_ok, ok_text="确定"):
    try:
        from android.app import AlertDialog

        builder = AlertDialog.Builder(context)
        builder.setTitle(title)
        builder.setMessage(message)
        builder.setPositiveButton(ok_text, _dialog_click_class()(lambda _d, _w: on_ok()))
        builder.setNegativeButton("取消", None)
        builder.show()
    except Exception as error:
        _log("dialog confirm", error)


def _dialog_input(context, title, initial, on_ok):
    try:
        from android.app import AlertDialog
        from android.text import InputType
        from android.view import ViewGroup
        from android.widget import EditText, LinearLayout
        from android.graphics import Typeface

        edit = EditText(context)
        edit.setText(str(initial or ""))
        edit.setSingleLine(True)
        edit.setTextSize(15)
        edit.setInputType(InputType.TYPE_CLASS_TEXT)
        edit.setBackground(_rounded(context, _SOFT, 10))
        edit.setPadding(_dp(context, 12), _dp(context, 8), _dp(context, 12), _dp(context, 8))
        try:
            edit.setTypeface(Typeface.DEFAULT)
            edit.setSelection(len(str(initial or "")))
        except Exception:
            pass

        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 20), _dp(context, 8), _dp(context, 20), 0)
        box.addView(edit, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))

        holder = {"dialog": None}

        def submit(_dialog, _which):
            value = str(edit.getText().toString()).strip()
            
            on_ok(value)

        builder = AlertDialog.Builder(context)
        builder.setTitle(title)
        builder.setView(box)
        builder.setPositiveButton("确定", _dialog_click_class()(submit))
        builder.setNegativeButton("取消", None)
        holder["dialog"] = builder.show()
        edit.requestFocus()
    except Exception as error:
        _log("dialog input", error)


def _dialog_choice(context, title, options, current, on_pick):
    """options: [(显示名, key)]；点一行后关闭并回调。"""
    try:
        from android.app import AlertDialog
        from android.graphics import Typeface
        from android.view import Gravity, ViewGroup
        from android.widget import LinearLayout, TextView

        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(0, _dp(context, 6), 0, _dp(context, 6))
        holder = {"dialog": None}

        def make_handler(key):
            def handle():
                dialog = holder.get("dialog")
                if dialog is not None:
                    try:
                        dialog.dismiss()
                    except Exception:
                        pass
                on_pick(key)
            return handle

        for label, key in options:
            row = TextView(context)
            row.setText(label)
            row.setTextSize(15)
            row.setTextColor(_color(_ACCENT if key == current else _INK))
            row.setTypeface(Typeface.DEFAULT, Typeface.BOLD if key == current else Typeface.NORMAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            row.setPadding(_dp(context, 22), _dp(context, 11), _dp(context, 22), _dp(context, 11))
            row.setOnClickListener(_click_class()(make_handler(key)))
            box.addView(row, LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))

        builder = AlertDialog.Builder(context)
        builder.setTitle(title)
        builder.setView(box)
        holder["dialog"] = builder.show()
    except Exception as error:
        _log("dialog choice", error)


# ---------------------------------------------------------------- 页面

class _Page:
    def __init__(self, context):
        self.context = context
        start = _take_start_path()
        self.path = start or (_ROOT if os.path.isdir(_ROOT) else "/")
        self.entries = []
        self.selected = []
        self.mode = "browse"
        self.search_query = ""
        self.sort_key = "name"
        self.sort_asc = True
        self.show_hidden = False
        self.loading = False
        self.searching = False
        self.truncated = 0
        self._closed = False
        self._global_layout_listener = None
        self._render_items = []
        self._rendered_total = 0
        self._render_token = 0
        self._footer = None
        self._gen = 0
        self._rows = {}
        self._metas = {}
        self._row_index = {}
        self._listen_click = _shared_click_class()(self._on_shared_click)
        self._listen_long = _shared_long_class()(self._on_shared_long)
        self._listen_touch = _touch_class()(self._on_shared_touch)
        self._grow_runnable = _runnable_class()(self._grow_tick)
        self._grow_pending = False
        self._last_grow_scroll = -1
        self._grow_miss = 0
        self._scroll_memory = {}
        self._saved_scroll = 0
        self._row_pitch = 1
        self._box_swallow = False
        self._box_base = []
        self._box_raw = {}
        self._box_row = None
        self._box_index = 0
        self._box_lo = None
        self._box_hi = None
        self._box_low = None
        self._box_high = None
        self._box_scrolling = False
        self._box_scroll_runnable = _runnable_class()(self._box_scroll_tick)
        self._last_back = 0.0
        self._back_stamp = 0.0
        self._back_dispatcher = None
        self._back_callback = None
        self._search_runnable = _runnable_class()(self._run_search)
        self._clear_status_runnable = None
        self._reveal = None          # 待定位的目标路径（跳目录后滚动到它）
        self._search_back = None     # 「所在文件夹」跳走前的搜索现场（返回时恢复）
        self._restoring_search = False
        self._trace_init = True
        self._build()
        self.navigate(self.path, keep_scroll=False)

    # ---------------- 视图搭建
    def _build(self):
        from android.view import Gravity, View, ViewGroup
        from android.widget import EditText, HorizontalScrollView, LinearLayout, ScrollView, TextView

        context = self.context
        match = ViewGroup.LayoutParams.MATCH_PARENT
        wrap = ViewGroup.LayoutParams.WRAP_CONTENT
        self._match = match
        self._wrap = wrap

        root = LinearLayout(context)
        root.setOrientation(LinearLayout.VERTICAL)
        root.setBackgroundColor(_color(_PAGE_BG))
        root.setLayoutParams(ViewGroup.LayoutParams(match, match))
        self.root = root

        # 顶部标题栏：上排是状态栏区域（标题常显），下排是操作按钮，按钮紧贴状态栏下沿
        bar = LinearLayout(context)
        bar.setOrientation(LinearLayout.VERTICAL)
        bar.setBackgroundColor(_color(_BAR_BG))
        inset0 = _status_bar(context)
        root.addView(bar, LinearLayout.LayoutParams(match, inset0 + _dp(context, 34)))
        self.bar = bar

        # 状态栏区域：标题"内部存储 · N 项"常显，有没有路径编辑框都不变
        self.title_row = LinearLayout(context)
        self.title_row.setOrientation(LinearLayout.HORIZONTAL)
        self.title_row.setGravity(Gravity.CENTER)
        # 左右留出系统状态栏时钟/信号电池的位置，标题落在中间空档里居中，不被图标压住
        # 右侧再多留 40px：让标题整体再左移 20px（居中下右边界加 40 = 中心左移 20）
        self.title_row.setPadding(_dp(context, 48), 0, _dp(context, 140) + 40, 0)
        bar.addView(self.title_row, LinearLayout.LayoutParams(match, inset0))

        self.title = TextView(context)
        self.title.setTextSize(13)
        self.title.setTextColor(_color(_INK))
        self.title.setSingleLine(True)
        self.title.setEllipsize(_ellipsize_middle())
        self.title.setGravity(Gravity.CENTER)
        self.title_row.addView(self.title, LinearLayout.LayoutParams(wrap, wrap))

        # 操作行：返回 + 路径框(编辑时) + 收藏/主页/搜索/排序，紧贴状态栏下沿（不留缝）
        self.action_row = LinearLayout(context)
        self.action_row.setOrientation(LinearLayout.HORIZONTAL)
        self.action_row.setGravity(Gravity.CENTER_VERTICAL)
        self.action_row.setPadding(_dp(context, 8), 0, _dp(context, 6), 0)
        bar.addView(self.action_row, LinearLayout.LayoutParams(match, _dp(context, 34)))

        self.back = self._icon_button("←", 20)
        self.back.setOnClickListener(_click_class()(self.go_back))
        self.action_row.addView(self.back, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        # 长按底部状态栏：操作行里插入可编辑的完整路径（可复制、可粘贴、回车跳转）
        self.path_edit = EditText(context)
        self.path_edit.setTextSize(13)
        self.path_edit.setTextColor(_color(_INK))
        self.path_edit.setSingleLine(True)
        self.path_edit.setVisibility(View.GONE)
        self.path_edit.setImeOptions(6)  # IME_ACTION_DONE
        self.path_edit.setOnEditorActionListener(_editor_class()(self._commit_path_edit))
        self.path_edit.setOnFocusChangeListener(_focus_class()(self._on_path_edit_focus))
        # 多选态下路径框只是展示，用户明确点它才进入编辑（弹键盘）
        self.path_edit.setOnClickListener(_click_class()(self._focus_path_edit))
        self.action_row.addView(self.path_edit, LinearLayout.LayoutParams(0, wrap, 1.0))
        self._path_editing = False
        self._open_with_cache = None    # 后缀 -> 记住的打开方式（懒加载）
        self._open_dialog = None

        # 弹性占位：不编辑时把按钮顶到右侧；编辑时让位给路径框
        self.bar_spacer = View(context)
        self.action_row.addView(self.bar_spacer, LinearLayout.LayoutParams(0, 1, 1.0))

        self.bookmark_btn = self._icon_button("★", 17)
        self.bookmark_btn.setOnClickListener(_click_class()(self.bookmarks_dialog))
        self.bookmark_btn.setOnLongClickListener(_long_click_class()(self._add_current_bookmark_click))
        self.action_row.addView(self.bookmark_btn, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        self.home = self._icon_button("⌂", 18)
        self.home.setOnClickListener(_click_class()(
            lambda: self.navigate(_ROOT if os.path.isdir(_ROOT) else "/")))
        self.action_row.addView(self.home, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        self.search_btn = self._icon_button("⌕", 19)
        self.search_btn.setOnClickListener(_click_class()(self.enter_search))
        self.action_row.addView(self.search_btn, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        self.sort_btn = self._icon_button("⇅", 17)
        self.sort_btn.setOnClickListener(_click_class()(self.sort_dialog))
        self.action_row.addView(self.sort_btn, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        # 面包屑
        self.crumb_scroll = HorizontalScrollView(context)
        self.crumb_scroll.setHorizontalScrollBarEnabled(False)
        self.crumb_scroll.setBackgroundColor(_color(_BAR_BG))
        self.crumbs = LinearLayout(context)
        self.crumbs.setOrientation(LinearLayout.HORIZONTAL)
        self.crumbs.setGravity(Gravity.CENTER_VERTICAL)
        self.crumbs.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        # 显式白底：crumbs 可点击后不会沿用主题按压高亮，退出编辑时不留灰条
        self.crumbs.setBackgroundColor(_color(_BAR_BG))
        self.crumb_scroll.addView(self.crumbs, ViewGroup.LayoutParams(wrap, match))
        root.addView(self.crumb_scroll, LinearLayout.LayoutParams(match, _dp(context, 24)))
        # 像 Windows 资源管理器：点蓝色分段跳转，点这一行空白处变成可编辑路径框。
        # 面包屑容器最小宽度撑满屏宽，空白处才落在可点击的 crumbs 上（ScrollView 自己不吃 click）。
        try:
            self.crumbs.setMinimumWidth(int(context.getResources().getDisplayMetrics().widthPixels))
        except Exception as error:
            _log("crumbs min width", error)
        blank_click = _click_class()(self._edit_path)
        self.crumb_scroll.setOnClickListener(blank_click)
        self.crumbs.setOnClickListener(blank_click)

        # 搜索栏
        self.search_bar = LinearLayout(context)
        self.search_bar.setOrientation(LinearLayout.HORIZONTAL)
        self.search_bar.setGravity(Gravity.CENTER_VERTICAL)
        self.search_bar.setBackgroundColor(_color(_BAR_BG))
        self.search_bar.setPadding(_dp(context, 12), _dp(context, 4), _dp(context, 8), _dp(context, 4))
        self.search_bar.setVisibility(View.GONE)
        self.search_edit = EditText(context)
        self.search_edit.setHint("搜索当前目录（含子目录）…")
        self.search_edit.setTextSize(14)
        self.search_edit.setTextColor(_color(_INK))
        self.search_edit.setSingleLine(True)
        self.search_edit.setBackground(_rounded(context, _SOFT, 9))
        self.search_edit.setPadding(_dp(context, 12), _dp(context, 6), _dp(context, 12), _dp(context, 6))
        self.search_edit.addTextChangedListener(_watcher_class()(self._on_search_text))
        self.search_bar.addView(self.search_edit, LinearLayout.LayoutParams(0, _dp(context, 36), 1.0))
        self.search_close = self._icon_button("✕", 15)
        self.search_close.setOnClickListener(_click_class()(self.exit_search))
        self.search_bar.addView(self.search_close, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))
        root.addView(self.search_bar, LinearLayout.LayoutParams(match, _dp(context, 44)))

        divider = View(context)
        divider.setBackgroundColor(_color(_LINE))
        root.addView(divider, LinearLayout.LayoutParams(match, 1))

        # 文件列表
        self.scroll = ScrollView(context)
        self.scroll.setFillViewport(True)
        # 行高（含 1px 分隔线）用于把双指事件的纵向像素换算成行号
        self._row_pitch = max(1, _dp(context, 46) + 1)
        # 关闭多点事件拆分：让第二根手指的事件仍送到第一根手指所在的行，
        # 行内 OnTouchListener 才能看到 pointerCount >= 2。
        self.scroll.setMotionEventSplittingEnabled(False)
        self.list_box = LinearLayout(context)
        self.list_box.setOrientation(LinearLayout.VERTICAL)
        self.list_box.setBackgroundColor(_color(_BAR_BG))
        self.list_box.setMotionEventSplittingEnabled(False)
        self.scroll.addView(self.list_box, ViewGroup.LayoutParams(match, wrap))
        # 列表与底栏叠在同一个 Frame 里：底栏半透明，滚动到的条目能从它下面透出来
        from android.widget import FrameLayout

        self.list_frame = FrameLayout(context)
        self.list_frame.addView(self.scroll, FrameLayout.LayoutParams(match, match))
        root.addView(self.list_frame, LinearLayout.LayoutParams(match, 0, 1.0))

        # 状态栏（操作结果提示）
        self.status = TextView(context)
        self.status.setTextSize(11)
        self.status.setTextColor(_color(_MUTED))
        self.status.setPadding(_dp(context, 12), _dp(context, 3), _dp(context, 12), _dp(context, 3))
        self.status.setVisibility(View.GONE)
        root.addView(self.status, LinearLayout.LayoutParams(match, wrap))

        line = View(context)
        line.setBackgroundColor(_color(_LINE))
        root.addView(line, LinearLayout.LayoutParams(match, 1))

        # 底部操作栏
        bottom = LinearLayout(context)
        bottom.setOrientation(LinearLayout.HORIZONTAL)
        bottom.setGravity(Gravity.CENTER_VERTICAL)
        # 底栏悬浮在列表之上、80% 不透明：滚动的条目从下面隐隐透出，按钮文字仍然清楚
        bottom.setBackgroundColor(_color("#CCFFFFFF"))
        bottom.setPadding(_dp(context, 2), _dp(context, 2), _dp(context, 2), _dp(context, 2))
        self.bottom_lp = FrameLayout.LayoutParams(match, _dp(context, 46), Gravity.BOTTOM)
        self.list_frame.addView(bottom, self.bottom_lp)
        self.bottom = bottom
        # 列表底部留出底栏高度，最后几条不会被底栏永远遮住
        self.list_box.setPadding(0, 0, 0, _dp(context, 46))

        self.normal_box = LinearLayout(context)
        self.normal_box.setOrientation(LinearLayout.HORIZONTAL)
        self.normal_box.setGravity(Gravity.CENTER_VERTICAL)
        bottom.addView(self.normal_box, LinearLayout.LayoutParams(0, match, 1.0))

        self.btn_new = self._bar_button("＋ 新建")
        self.btn_new.setOnClickListener(_click_class()(self.new_folder))
        self.normal_box.addView(self.btn_new, LinearLayout.LayoutParams(0, match, 1.0))

        self.btn_paste = self._bar_button("粘贴")
        self.btn_paste.setOnClickListener(_click_class()(self.paste))
        self.normal_box.addView(self.btn_paste, LinearLayout.LayoutParams(0, match, 1.0))

        self.btn_all = self._bar_button("全选")
        self.btn_all.setOnClickListener(_click_class()(self.select_all))
        self.normal_box.addView(self.btn_all, LinearLayout.LayoutParams(0, match, 1.0))

        self.btn_refresh = self._bar_button("刷新")
        self.btn_refresh.setOnClickListener(_click_class()(lambda: self.navigate(self.path)))
        self.normal_box.addView(self.btn_refresh, LinearLayout.LayoutParams(0, match, 1.0))

        # 多选操作栏：两行分类铺开，所有动作常显，不藏进「更多」菜单
        # 第一行＝定位 / 查看 / 选择，第二行＝文件操作
        self.select_box = LinearLayout(context)
        self.select_box.setOrientation(LinearLayout.VERTICAL)
        self.select_box.setVisibility(View.GONE)
        bottom.addView(self.select_box, LinearLayout.LayoutParams(0, match, 1.0))

        # 上排＝文件操作，下排＝选择与定位
        self.select_row_ops = LinearLayout(context)
        self.select_row_ops.setOrientation(LinearLayout.HORIZONTAL)
        self.select_row_ops.setGravity(Gravity.CENTER_VERTICAL)
        self.select_box.addView(self.select_row_ops, LinearLayout.LayoutParams(match, 0, 1.0))

        self.select_row_sel = LinearLayout(context)
        self.select_row_sel.setOrientation(LinearLayout.HORIZONTAL)
        self.select_row_sel.setGravity(Gravity.CENTER_VERTICAL)
        self.select_box.addView(self.select_row_sel, LinearLayout.LayoutParams(match, 0, 1.0))

        # 上排：复制 / 移动 / 改名 / 删除 / 打开方式
        for label, handler, color in (("复制", self.do_copy, None),
                                      ("移动", self.do_move, None),
                                      ("改名", self.do_rename, None),
                                      ("删除", self.do_delete, "#D93025"),
                                      ("打开方式", self.open_with_selected, None)):
            button = self._bar_button(label)
            if color:
                button.setTextColor(_color(color))
            button.setOnClickListener(_click_class()(handler))
            self.select_row_ops.addView(button, LinearLayout.LayoutParams(0, match, 1.0))

        # 下排：已选 / 全选 / 反选 / [所在文件夹] / 分享 / 取消
        self.sel_count = self._bar_button("已选 0")
        self.sel_count.setTextColor(_color(_ACCENT))
        self.select_row_sel.addView(self.sel_count, LinearLayout.LayoutParams(0, match, 1.2))

        for label, handler in (("全选", self.select_all), ("反选", self.invert_selection)):
            button = self._bar_button(label)
            button.setOnClickListener(_click_class()(handler))
            self.select_row_sel.addView(button, LinearLayout.LayoutParams(0, match, 1.0))

        # 「所在文件夹」只在搜索模式出现：搜索结果跳目录才有意义
        self.btn_reveal = self._bar_button("所在文件夹")
        self.btn_reveal.setTextColor(_color(_ACCENT))
        self.btn_reveal.setOnClickListener(_click_class()(self.open_containing_folder))
        self.btn_reveal.setVisibility(View.GONE)
        self.select_row_sel.addView(self.btn_reveal, LinearLayout.LayoutParams(0, match, 1.6))

        for label, handler, color in (("分享", self.do_share, None),
                                      ("取消", self.clear_selection, _MUTED)):
            button = self._bar_button(label)
            if color:
                button.setTextColor(_color(color))
            button.setOnClickListener(_click_class()(handler))
            self.select_row_sel.addView(button, LinearLayout.LayoutParams(0, match, 1.0))

        # 长按底部（含各按钮）→ 顶部换成可编辑的完整路径；点面包屑空白处同样是编辑（见上）
        for holder in (self.status, self.crumb_scroll, bottom, self.normal_box, self.select_box):
            holder.setOnLongClickListener(_long_click_class()(self._edit_path))
        for box in (self.normal_box, self.select_box, self.select_row_ops, self.select_row_sel):
            for index in range(box.getChildCount()):
                box.getChildAt(index).setOnLongClickListener(_long_click_class()(self._edit_path))

    # ---------------- 顶栏让位 / 路径编辑

    def apply_status_inset(self):
        """顶住全屏后，顶栏背景铺到最上沿：状态栏那一段放常显标题，操作按钮紧贴其下沿。"""
        try:
            context = self.context
            inset = _status_bar(context)
            row = self.title_row.getLayoutParams()
            row.height = inset
            self.title_row.setLayoutParams(row)
            params = self.bar.getLayoutParams()
            params.height = inset + _dp(context, 34)
            self.bar.setLayoutParams(params)
            if _DBG_MARK_UNTOUCHABLE:
                self._mark_untouchable(_DBG_CUTOFF if _DBG_CUTOFF > 0 else inset)
        except Exception as error:
            _log("apply status inset", error)

    def _mark_untouchable(self, cutoff):
        """临时验证：把 adb 点不到的那一段用淡蓝标出来，边界用 1px 细线卡准。"""
        try:
            from android.graphics.drawable import ColorDrawable

            decor = self.context.getWindow().getDecorView()
            overlay = decor.getOverlay()
            width = int(decor.getWidth())
            if width <= 0:
                width = int(self.root.getWidth())
            band = ColorDrawable(_signed(0x1A5B8DEF))   # 淡蓝 10%：adb 点不到
            band.setBounds(0, 0, width, cutoff)
            edge = ColorDrawable(_signed(0x552F6FDB))   # 细线：可点击的第一行
            edge.setBounds(0, cutoff, width, cutoff + 1)
            overlay.add(band)
            overlay.add(edge)
            self._dbg_overlay = (overlay, band, edge)
            _trace("mark untouchable 0..%d w=%d" % (cutoff, width))
        except Exception as error:
            _log("mark untouchable", error)

    def _show_ime(self, view):
        try:
            from android.view.inputmethod import InputMethodManager
            from java import jclass
            manager = view.getContext().getSystemService(
                jclass("android.content.Context").INPUT_METHOD_SERVICE)
            if manager is not None:
                manager.showSoftInput(view, 0)
        except Exception as error:
            _log("show ime", error)

    def _hide_ime(self, view):
        try:
            from android.view.inputmethod import InputMethodManager
            from java import jclass
            manager = view.getContext().getSystemService(
                jclass("android.content.Context").INPUT_METHOD_SERVICE)
            if manager is not None:
                manager.hideSoftInputFromWindow(view.getWindowToken(), 0)
        except Exception as error:
            _log("hide ime", error)

    def _edit_path(self, target=None, show_ime=False):
        """把操作行里的路径框换成完整路径（可复制、可编辑、回车跳转）。

        target 为空时用当前目录；长按某个文件时传入该文件全路径，输入框里带文件名。
        默认不弹软键盘、不抢焦点：键盘一旦弹起，第一次返回会被输入法吃掉，又要按两次。
        用户点一下路径框（_focus_path_edit）才真正进入输入。
        """
        from android.view import View

        try:
            path = target or self.path
            self._path_editing = True
            self._path_edit_touched = False
            self.path_edit.setText(path)
            self.path_edit.setSelection(len(path))
            self.path_edit.setVisibility(View.VISIBLE)
            self.bar_spacer.setVisibility(View.GONE)
            self.path_edit.clearFocus()
            if show_ime:
                self.path_edit.requestFocus()
                self._show_ime(self.path_edit)
            self._push_edit_back()
        except Exception as error:
            _log("edit path", error)
        return True

    def _focus_path_edit(self):
        """用户明确点击路径框：进入编辑并弹软键盘。"""
        try:
            self._path_edit_touched = True
            self.path_edit.requestFocus()
            self.path_edit.setSelection(self.path_edit.getText().length())
            self._show_ime(self.path_edit)
        except Exception as error:
            _log("focus path edit", error)
        return True

    def _sync_edit_path(self, path):
        """多选态：路径框跟着最后一次点选的行走（不抢焦点、不动键盘）。"""
        if not getattr(self, "_path_editing", False):
            return
        try:
            self.path_edit.setText(path or self.path)
            if self.path_edit.hasFocus():
                self.path_edit.setSelection(self.path_edit.getText().length())
        except Exception as error:
            _log("sync edit path", error)

    def _push_edit_back(self):
        """编辑路径期间接管返回键：一次完成——收起编辑框并继续返回（上级/退出）。"""
        self._pop_edit_back()
        try:
            from android.os import Build
            if int(Build.VERSION.SDK_INT) < 33:
                return
            from java import dynamic_proxy, jclass
            callback_cls = jclass("android.window.OnBackInvokedCallback")
            dispatcher_cls = jclass("android.window.OnBackInvokedDispatcher")
            page = self

            class EditBackProxy(dynamic_proxy(callback_cls)):
                def onBackInvoked(self):
                    try:
                        page._back_after_edit()
                    except BaseException as error:
                        _log("edit back", error)

            proxy = EditBackProxy()
            dispatcher = self.context.getOnBackInvokedDispatcher()
            dispatcher.registerOnBackInvokedCallback(
                int(dispatcher_cls.PRIORITY_OVERLAY), proxy)
            self._edit_dispatcher = dispatcher
            self._edit_callback = proxy
        except Exception as error:
            _log("push edit back", error)

    def _pop_edit_back(self):
        try:
            dispatcher = getattr(self, "_edit_dispatcher", None)
            proxy = getattr(self, "_edit_callback", None)
            self._edit_dispatcher = None
            self._edit_callback = None
            if dispatcher is not None and proxy is not None:
                dispatcher.unregisterOnBackInvokedCallback(proxy)
        except Exception as error:
            _log("pop edit back", error)

    def _on_path_edit_focus(self, _view, has_focus):
        if has_focus:
            # 用户明确点了路径框，之后失焦才算"确认"
            self._path_edit_touched = True
            return
        if self._path_editing:
            self._end_path_edit(commit=bool(getattr(self, "_path_edit_touched", False)))

    def _commit_path_edit(self, _view=None, _action_id=None, _event=None):
        self._end_path_edit(commit=True)
        return True

    def _end_path_edit(self, commit=True):
        """收起路径输入框：提交时按输入内容跳转，否则只还原标题。"""
        from android.view import View

        if not self._path_editing:
            return
        self._path_editing = False
        self._pop_edit_back()
        target = ""
        try:
            target = _norm(str(self.path_edit.getText().toString()))
        except Exception as error:
            _log("read path edit", error)
        try:
            self._hide_ime(self.path_edit)
            self.path_edit.clearFocus()
            self.path_edit.setVisibility(View.GONE)
            self.bar_spacer.setVisibility(View.VISIBLE)
            # 焦点还给根视图，后续返回键仍由页面的 handle_back 逐级处理
            self.root.requestFocus()
        except Exception as error:
            _log("end path edit", error)
        if not commit or not target:
            self._sync_title()
            return
        if os.path.isdir(target):
            self.navigate(target)
        elif os.path.exists(target):
            self.open_file(target)
        else:
            self.set_status("路径不存在：%s" % target)
            self._sync_title()

    def _back_after_edit(self):
        """编辑路径时按返回：一次完成——收起输入框，并继续执行正常的返回（上级/退出）。"""
        try:
            self._end_path_edit(commit=False)
        except Exception as error:
            _log("back after edit", error)
        return self._back_step(from_edit=True)

    def _back_step(self, from_edit=False):
        """返回的公共逻辑：多选 → 退出搜索 → 上级目录 → 顶级目录退出。"""
        if self.selected:
            self.clear_selection()
            return True
        if self.mode == "search":
            self.exit_search()
            return True
        if self._restore_search_back():
            return True
        if self.path in ("/", "", _ROOT):
            if from_edit:
                # 收起编辑框这一下已经算过"第一次返回"，直接退出，不用再按第二次
                self.context.finish()
            elif time.time() - self._last_back <= 2.0:
                self.context.finish()
            else:
                self._last_back = time.time()
                self.set_status("已到顶级目录，再按一次返回退出")
                _toast(self.context, "再按一次返回退出")
            return True
        self.navigate(_parent(self.path))
        return True

    def _icon_button(self, text, size):
        from android.view import Gravity
        from android.widget import TextView
        from android.graphics import Typeface

        button = TextView(self.context)
        button.setText(text)
        button.setTextSize(size)
        button.setTextColor(_color(_INK))
        button.setTypeface(Typeface.DEFAULT)
        button.setGravity(Gravity.CENTER)
        button.setBackground(_rounded(self.context, _SOFT, 16))
        return button

    def _bar_button(self, text):
        from android.view import Gravity
        from android.widget import TextView

        button = TextView(self.context)
        button.setText(text)
        button.setTextSize(12)
        button.setTextColor(_color(_INK))
        button.setGravity(Gravity.CENTER)
        button.setSingleLine(True)
        button.setClickable(True)
        return button

    # ---------------- 导航与加载
    def navigate(self, path, keep_scroll=None):
        if self._closed:
            return
        path = _norm(path)
        if not path:
            return
        if not os.path.isdir(path):
            self.set_status("目录不存在：%s" % path)
            return
        # 离开当前目录前记住滚动位置，回来时再恢复（进子目录再退回不会跳回顶部）
        self._remember_scroll()
        self._snapshot()
        cache = _VIEW_CACHE.get(path)
        if keep_scroll is True:
            target = self._saved_scroll
        elif keep_scroll is False:
            target = 0
        else:
            target = self._scroll_memory.get(path, 0)
        self._saved_scroll = int(target or 0)
        self._gen += 1
        gen = self._gen
        self.path = path
        self.mode = "browse"
        self.selected = []
        self.searching = False
        self._last_back = 0.0
        self._hide_search()
        self._sync_breadcrumb()
        self._apply_bottom()
        if cache is not None:
            # 命中缓存：先原样贴回上次的行和位置，立刻能看能滚，再后台核对目录内容
            self._saved_scroll = int(cache.get("scroll") or 0)
            self._restore_snapshot(cache)
            if self._saved_scroll:
                self.scroll.post(_runnable_class()(self._restore_scroll))
            self._kick_grow()
        else:
            self.loading = True
            self.entries = []
            self._sync_title()
            self._render(keep_scroll)

        def work():
            try:
                items = _sorted(_scan(path, self.show_hidden), self.sort_key, self.sort_asc)
                error = None
            except Exception as exc:
                items = []
                error = exc
            changed = self._apply_load(gen, items, error, keep_scroll, cache, path)
            if error is None and changed:
                self._fill_briefs(gen, items)

        threading.Thread(target=work, daemon=True).start()

    def _apply_load(self, gen, items, error, keep_scroll, cached=None, path=None):
        """返回 True 表示列表需要重新补 brief（缓存未命中或目录内容有变化）。"""
        if error is not None:
            def apply_error():
                if gen != self._gen or self._closed:
                    return
                self.loading = False
                self.set_status("无法读取目录：%s" % error)
                self.entries = []
                self._render(keep_scroll)
                self._sync_title()
            _post(apply_error)
            return False

        if cached is not None and _same_items(cached.get("items") or [], items):
            # 目录内容没变：保留缓存里的行（含 brief 文本）和滚动位置，一次 view 都不重建
            return False

        def apply():
            if gen != self._gen or self._closed:
                return
            self.loading = False
            self.entries = items
            self._render(keep_scroll)
            self._sync_title()
            self._apply_reveal()
        _post(apply)
        return True

    def reload(self):
        self.navigate(self.path, keep_scroll=True)

    def _remember_scroll(self):
        try:
            path = self.path
            if not path:
                return
            if len(self._scroll_memory) >= 256:
                self._scroll_memory.clear()
            self._scroll_memory[path] = int(self.scroll.getScrollY())
        except Exception as error:
            _log("remember scroll", error)

    def _snapshot(self):
        """离开目录前把已经建好的行和滚动位置留在内存里，返回时直接复用（不再重建 view）。"""
        try:
            path = self.path
            if not path or self._closed or self.mode != "browse":
                return
            if self.loading or not self._render_items or self._rendered_total <= 0:
                return
            views = []
            count = int(self.list_box.getChildCount())
            for index in range(count):
                child = self.list_box.getChildAt(index)
                if child is self._footer:
                    continue
                views.append(child)
            if not views:
                return
            total = 0
            for entry in _VIEW_CACHE.values():
                total += len(entry.get("views") or ())
            if total + len(views) > _VIEW_CACHE_ROWS:
                _VIEW_CACHE.clear()
            while len(_VIEW_CACHE) >= _VIEW_CACHE_DIRS and path not in _VIEW_CACHE:
                _VIEW_CACHE.pop(next(iter(_VIEW_CACHE)))
            _VIEW_CACHE[path] = {
                "views": views,
                "items": self.entries,
                "scroll": int(self.scroll.getScrollY()),
                "rows": self._rows,
                "metas": self._metas,
                "index": self._row_index,
                "render_items": self._render_items,
                "rendered": len(views),
            }
        except Exception as error:
            _log("snapshot", error)

    def _restore_snapshot(self, entry):
        """把缓存的行走复用到列表里：只是 addView 已有 view，毫秒级。"""
        from android.widget import LinearLayout

        self.list_box.removeAllViews()
        for view in entry.get("views") or ():
            self.list_box.addView(view, LinearLayout.LayoutParams(self._match, self._wrap))
        self.entries = entry.get("items") or []
        self._rows = entry.get("rows") or {}
        self._metas = entry.get("metas") or {}
        # 行索引必须一起恢复：共享监听器靠 view.hashCode() 反查行，漏了就成了「点了没反应」
        self._row_index = entry.get("index") or {}
        self._render_items = entry.get("render_items") or []
        self._rendered_total = int(entry.get("rendered") or 0)
        self.truncated = max(0, len(self.entries) - len(self._render_items))
        self.loading = False
        self._sync_title()
        self._sync_footer()

    def _restore_scroll(self):
        """补滚到记忆位置；一旦真的滚到位就清掉目标，避免之后每批建行都把用户拉回去。"""
        target = self._saved_scroll
        if not target:
            return
        try:
            self.scroll.scrollTo(0, target)
            if int(self.scroll.getScrollY()) >= target:
                self._saved_scroll = 0
        except Exception:
            pass

    def _fill_briefs(self, gen, items):
        """后台逐目录补「第一层项数 / 大小」：首屏建完后再算，算一批提一批。"""
        time.sleep(0.25)      # 先让首屏行建完，不要跟主线程抢 GIL
        batch = []
        for item in items:
            if gen != self._gen or self._closed:
                return
            if not item.get("dir"):
                continue
            try:
                brief = _dir_brief(item["path"], item.get("mtime") or 0)
            except Exception as error:
                _log("dir brief", error)
                brief = None
            time.sleep(0.001)   # /sdcard 是 FUSE，stat 很贵，算一个让一下
            if not brief:
                continue
            item["brief"] = brief
            batch.append(item)
            if len(batch) >= _BRIEF_BATCH:
                self._post_patch(gen, batch)
                batch = []
        if batch:
            self._post_patch(gen, batch)

    def _post_patch(self, gen, batch):
        _post(lambda items=batch, g=gen: self._patch_metas(g, items))

    def _patch_metas(self, gen, items):
        """一次主线程任务里批量改文本：逐个 setText 会每行都请求重排，几十行就把主线程堵住。"""
        if gen != self._gen or self._closed:
            return
        for item in items:
            meta = self._metas.get(item.get("path"))
            if meta is None:
                continue
            try:
                meta.setText(self._meta_text(item))
            except Exception as error:
                _log("patch meta", error)

    def go_back(self):
        self.handle_back()

    def handle_back(self):
        """返回：多选先取消多选；搜索态先退出搜索；非顶级目录逐级向上；顶级目录双击才退出。"""
        now = time.time()
        if now - self._back_stamp < 0.15:  # 按键回调和系统回调可能同时到达，去重
            return True
        self._back_stamp = now
        if getattr(self, "_path_editing", False):
            return self._back_after_edit()
        return self._back_step()

    # ---------------- 渲染
    def _render(self, keep_scroll=False):
        if self._closed:
            return
        from android.view import ViewGroup
        from android.widget import LinearLayout

        match = self._match
        wrap = self._wrap
        self._rows = {}
        self._metas = {}
        self._row_index = {}
        self._render_token += 1
        self._rendered_total = 0
        self._render_items = []
        self._footer = None
        self.list_box.removeAllViews()

        if self.loading:
            self.list_box.addView(self._hint("读取中…"), LinearLayout.LayoutParams(match, wrap))
            return

        if self.mode == "search" and not self.entries:
            if self.searching:
                text = "搜索中…"
            elif not self.search_query:
                text = "输入关键词开始搜索"
            else:
                text = "没有匹配项"
            self.list_box.addView(self._hint(text), LinearLayout.LayoutParams(match, wrap))
            return

        if not self.entries:
            self.list_box.addView(self._hint("空目录"), LinearLayout.LayoutParams(match, wrap))
            return

        self._render_items = self.entries[:_MAX_RENDER]
        self.truncated = max(0, len(self.entries) - len(self._render_items))
        self._render_first()

    def _append_rows(self, start, end):
        from android.widget import LinearLayout

        items = self._render_items
        for offset, item in enumerate(items[start:end]):
            self.list_box.addView(
                self._row(item, start + offset), LinearLayout.LayoutParams(self._match, self._wrap))

    def _render_first(self):
        """先只建一屏的行：一屏 15 行，建满一屏就能看、能滚，其余等滚近底部再续建。"""
        items = self._render_items
        end = min(_FIRST_ROWS, len(items))
        self._remove_footer()
        self._append_rows(0, end)
        self._rendered_total = end
        if self._saved_scroll:
            self.scroll.post(_runnable_class()(self._restore_scroll))
        else:
            self.scroll.post(_runnable_class()(lambda: self.scroll.scrollTo(0, 0)))
        self._sync_footer()
        self._kick_grow()

    def _kick_grow(self, delay=None):
        if self._grow_pending:
            return
        self._grow_pending = True
        try:
            self.scroll.postDelayed(self._grow_runnable, _GROW_TICK if delay is None else delay)
        except Exception:
            self._grow_pending = False

    def _grow_tick(self):
        """滚动时绝不建行，手指停下才补；已经贴到底部时例外，否则会滚不动。"""
        self._grow_pending = False
        if self._closed or self._rendered_total >= len(self._render_items):
            return
        try:
            scroll_y = int(self.scroll.getScrollY())
            used = scroll_y + int(self.scroll.getHeight())
            total = int(self.list_box.getHeight())
        except Exception:
            return
        if total <= 0:
            self._kick_grow()
            return
        idle = scroll_y == self._last_grow_scroll
        self._last_grow_scroll = scroll_y
        left = total - used
        before = self._rendered_total
        did_build = False
        if left <= _GROW_AHEAD and (idle or left <= _GROW_EDGE):
            did_build = True
            self._render_chunk(self._render_token)

        # 建不动就降频重试，绝不彻底停（停了就是用户看到的「卡住」）
        if did_build:
            if self._rendered_total <= before:
                self._grow_miss += 1
            else:
                self._grow_miss = 0

        if self._rendered_total < len(self._render_items):
            self._kick_grow(_GROW_TICK if self._grow_miss < 5 else _GROW_TICK * 8)

    def _render_chunk(self, token):
        """建下一小批行（滚动触发的懒加载与搜索增量都用它）。"""
        if self._closed or token != self._render_token:
            return
        items = self._render_items
        start = self._rendered_total
        end = min(start + _GROW_ROWS, len(items))
        if start >= end:
            self._sync_footer()
            return
        self._remove_footer()
        self._append_rows(start, end)
        self._rendered_total = end
        if self._saved_scroll and end < len(items):
            self._restore_scroll()   # 行还没建够，逐批补滚，避免停在顶部
        self._sync_footer()

    def _remove_footer(self):
        if self._footer is None:
            return
        try:
            self.list_box.removeView(self._footer)
        except Exception:
            pass
        self._footer = None

    def _sync_footer(self):
        if self._closed:
            return
        self._remove_footer()
        view = None
        if self.truncated:
            view = self._hint("仅显示前 %d 项，点此展开更多（还有 %d 项）" % (self._rendered_total, self.truncated))
            view.setTextColor(_color(_ACCENT))
            view.setOnClickListener(_click_class()(self._show_more))
        elif self.mode == "search" and self.searching:
            view = self._hint("搜索中… 已找到 %d 项" % len(self.entries))
            view.setTextColor(_color(_ACCENT))
        if view is not None:
            from android.widget import LinearLayout
            self.list_box.addView(view, LinearLayout.LayoutParams(self._match, self._wrap))
            self._footer = view

    def _append_search(self):
        """搜索流式结果只追加新行，避免每次刷新重建整张列表。"""
        if self._closed:
            return
        shown = self.entries[:_MAX_RENDER]
        self.truncated = max(0, len(self.entries) - len(shown))
        if not shown or not self._render_items or len(shown) < self._rendered_total:
            self._render(keep_scroll=True)
            return
        self._remove_footer()
        self._render_items = shown
        self._render_chunk(self._render_token)
        if self._rendered_total >= len(shown):
            self._sync_footer()

    def _show_more(self):
        global _MAX_RENDER
        _MAX_RENDER += 300
        self._render(keep_scroll=True)

    def _hint(self, text):
        from android.view import Gravity
        from android.widget import TextView

        hint = TextView(self.context)
        hint.setText(text)
        hint.setTextSize(12)
        hint.setTextColor(_color(_MUTED))
        hint.setGravity(Gravity.CENTER)
        hint.setPadding(_dp(self.context, 12), _dp(self.context, 18),
                        _dp(self.context, 12), _dp(self.context, 18))
        return hint

    def _row(self, item, index=0):
        from android.graphics import Typeface
        from android.view import Gravity, View, ViewGroup
        from android.widget import LinearLayout, TextView

        context = self.context
        match = self._match
        wrap = self._wrap
        selected = item["path"] in self.selected

        row = LinearLayout(context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        row.setGravity(Gravity.CENTER_VERTICAL)
        row.setPadding(_dp(context, 12), 0, _dp(context, 8), 0)
        row.setBackgroundColor(_color(_SELECT_BG if selected else _BAR_BG))
        row.setOnClickListener(self._listen_click)
        row.setOnLongClickListener(self._listen_long)
        row.setOnTouchListener(self._listen_touch)
        try:
            self._row_index[int(row.hashCode())] = (item, index)
        except Exception as error:
            _log("row index", error)

        badge = TextView(context)
        badge.setText(_badge_text(item))
        badge.setTextSize(9)
        badge.setTextColor(_color("#FFFFFF"))
        badge.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
        badge.setGravity(Gravity.CENTER)
        badge.setBackground(_rounded(context, _badge_color(item), 8))
        row.addView(badge, LinearLayout.LayoutParams(_dp(context, 34), _dp(context, 34)))

        column = LinearLayout(context)
        column.setOrientation(LinearLayout.VERTICAL)
        column.setPadding(_dp(context, 10), 0, 0, 0)

        name = TextView(context)
        name.setText(item["name"])
        name.setTextSize(14)
        name.setTextColor(_color(_INK))
        name.setSingleLine(True)
        name.setEllipsize(_ellipsize_middle())
        column.addView(name, LinearLayout.LayoutParams(match, wrap))

        meta = TextView(context)
        meta.setText(self._meta_text(item))
        meta.setTextSize(10)
        meta.setTextColor(_color(_MUTED))
        meta.setSingleLine(True)
        meta.setEllipsize(_ellipsize_end())
        meta.setPadding(0, _dp(context, 1), 0, 0)
        column.addView(meta, LinearLayout.LayoutParams(match, wrap))

        row.addView(column, LinearLayout.LayoutParams(0, wrap, 1.0))

        trail = TextView(context)
        trail.setText("✓" if selected else ("›" if item["dir"] else ""))
        trail.setTextSize(15)
        trail.setTextColor(_color(_ACCENT if selected else _MUTED))
        trail.setGravity(Gravity.CENTER)
        row.addView(trail, LinearLayout.LayoutParams(_dp(context, 18), wrap))

        wrapper = LinearLayout(context)
        wrapper.setOrientation(LinearLayout.VERTICAL)
        wrapper.setMotionEventSplittingEnabled(False)
        wrapper.addView(row, LinearLayout.LayoutParams(match, _dp(context, 46)))
        line = View(context)
        line.setBackgroundColor(_color(_LINE))
        wrapper.addView(line, LinearLayout.LayoutParams(match, 1))
        self._rows[item["path"]] = (row, trail, item)
        self._metas[item["path"]] = meta
        return wrapper

    def _meta_text(self, item):
        stamp = _fmt_time(item.get("mtime"))
        if item.get("dir"):
            head = "文件夹"
            brief = item.get("brief")
            if brief:
                count, size, more = brief
                head = "文件夹 · %s项 · %s" % (
                    "%d+" % count if more else count, _fmt_size(size))
        else:
            head = _fmt_size(item.get("size"))
        if self.mode == "search":
            parent = _friendly(os.path.dirname(item["path"]))
            return "%s · %s · %s" % (head, stamp, parent) if stamp else "%s · %s" % (head, parent)
        return "%s · %s" % (head, stamp) if stamp else head

    # ---------------- 标题 / 面包屑 / 底栏
    def _sync_title(self):
        # 标题在状态栏那一行常显，和操作行里的路径框互不干扰，编辑时也照样更新
        try:
            if self.mode == "search":
                suffix = " · 搜索中…" if self.searching else ""
                self.title.setText("搜索：%s · %d 项%s" % (self.search_query, len(self.entries), suffix))
            else:
                self.title.setText("%s · %d 项" % (_friendly(self.path), len(self.entries)))
        except Exception as error:
            _log("sync title", error)

    def _sync_breadcrumb(self):
        from android.view import Gravity
        from android.widget import LinearLayout, TextView

        self.crumbs.removeAllViews()
        if self.mode == "search":
            return
        for index, (label, target) in enumerate(_crumbs(self.path)):
            if index:
                sep = TextView(self.context)
                sep.setText("/")
                # 与蓝字同字号并垂直居中，基线才对得齐；否则 10sp 的斜杠会明显偏下
                sep.setTextSize(11)
                sep.setTextColor(_color(_MUTED))
                sep.setGravity(Gravity.CENTER_VERTICAL)
                sep.setPadding(_dp(self.context, 3), 0, _dp(self.context, 3), 0)
                self.crumbs.addView(sep, LinearLayout.LayoutParams(
                    self._wrap, self._match))
            chip = TextView(self.context)
            chip.setText(label)
            chip.setTextSize(11)
            chip.setTextColor(_color(_ACCENT if target is not None else _MUTED))
            chip.setGravity(Gravity.CENTER_VERTICAL)
            chip.setSingleLine(True)
            if target is not None:
                chip.setOnClickListener(_click_class()(
                    lambda path=target: self.navigate(path)))
            self.crumbs.addView(chip, LinearLayout.LayoutParams(self._wrap, self._match))

    def _apply_bottom(self):
        from android.view import View

        selecting = bool(self.selected)
        self.normal_box.setVisibility(View.GONE if selecting else View.VISIBLE)
        self.select_box.setVisibility(View.VISIBLE if selecting else View.GONE)
        # 两行操作栏多占一行高度：46dp（浏览态） <-> 88dp（多选态）
        try:
            self.bottom_lp.height = _dp(self.context, 88 if selecting else 46)
            self.list_box.setPadding(0, 0, 0, self.bottom_lp.height)
            self.bottom.requestLayout()
        except Exception as error:
            _log("bottom height", error)
        if selecting:
            self.sel_count.setText("已选 %d" % len(self.selected))
            # 「所在文件夹」只在搜索模式出现
            self.btn_reveal.setVisibility(
                View.VISIBLE if self.mode == "search" else View.GONE)
        with _CLIP_LOCK:
            ready = bool(_CLIP.get("paths"))
        self.btn_paste.setTextColor(_color(_INK if ready else "#B9C0C8"))

    def set_status(self, text):
        from android.view import View

        try:
            self.status.setText(str(text or ""))
            self.status.setVisibility(View.VISIBLE if text else View.GONE)
            handler = _handler()
            if self._clear_status_runnable is not None:
                handler.removeCallbacks(self._clear_status_runnable)
            self._clear_status_runnable = _runnable_class()(self._clear_status)
            handler.postDelayed(self._clear_status_runnable, 3200)
        except Exception as error:
            _log("set status", error)

    def _clear_status(self):
        from android.view import View
        try:
            self.status.setVisibility(View.GONE)
        except Exception:
            pass

    # ---------------- 条目交互
    def _on_key(self, _view, key_code, event):
        """返回键：顶层根视图持有焦点时先收到；消费掉避免 Activity 自行退出。"""
        from android.view import KeyEvent

        if int(key_code) != int(KeyEvent.KEYCODE_BACK):
            return False
        if int(event.getAction()) == int(KeyEvent.ACTION_DOWN):
            self.handle_back()
        return True

    def _on_item_click(self, item):
        if self.selected:
            self._toggle(item)
        elif item.get("dir"):
            self.navigate(item["path"])
        else:
            self.open_file(item["path"])

    def _row_hit(self, view):
        try:
            return self._row_index.get(int(view.hashCode()))
        except Exception:
            return None

    def _on_shared_click(self, view):
        hit = self._row_hit(view)
        if hit is not None:
            self._on_item_click(hit[0])

    def _on_shared_long(self, view):
        hit = self._row_hit(view)
        if hit is None:
            return False
        return self._on_item_long(hit[0])

    def _on_shared_touch(self, view, event):
        hit = self._row_hit(view)
        if hit is None:
            return False
        return self._on_row_touch(view, event, hit[1])

    def _on_item_long(self, item):
        self._toggle(item)
        # 长按只进多选：顶部显示该文件全路径，但不弹软键盘（点路径框才编辑）
        self._edit_path(item.get("path"), show_ime=False)
        return True

    def _toggle(self, item):
        path = item["path"]
        if path in self.selected:
            self.selected.remove(path)
        else:
            self.selected.append(path)
        ref = self._rows.get(path)
        if ref is not None:
            row, trail, _item = ref
            chosen = path in self.selected
            row.setBackgroundColor(_color(_SELECT_BG if chosen else _BAR_BG))
            trail.setText("✓" if chosen else ("›" if item.get("dir") else ""))
            trail.setTextColor(_color(_ACCENT if chosen else _MUTED))
        # 多选态：顶部路径框始终显示最后一次点选的完整路径
        self._sync_edit_path(path)
        self._apply_bottom()

    # ---------------- 双指框选（单指仍为滚动 / 点击 / 长按）
    def _paint_row(self, path):
        ref = self._rows.get(path)
        if ref is None:
            return
        row, trail, item = ref
        chosen = path in self.selected
        row.setBackgroundColor(_color(_SELECT_BG if chosen else _BAR_BG))
        trail.setText("✓" if chosen else ("›" if item.get("dir") else ""))
        trail.setTextColor(_color(_ACCENT if chosen else _MUTED))

    def _start_box(self, row, event, index):
        self._box_swallow = True
        self._box_raw = {}
        self._box_row = row
        self._box_index = index
        self._box_base = list(self.selected)
        self._box_lo = None
        self._box_hi = None
        self._box_low = None
        self._box_high = None
        try:
            row.setPressed(False)
            row.cancelLongPress()
            parent = row.getParent()
            if parent is not None:
                parent.requestDisallowInterceptTouchEvent(True)
        except Exception as error:
            _log("box select start", error)
        self._apply_box(row, event, index)
        self._box_kick_scroll()
        self.set_status("双指框选：拖动选择多行，拖到边缘自动滚动，松手生效")

    def _on_row_touch(self, row, event, index):
        """行内触摸：单指一律放行（点击/长按/滚动不变），双指同时触摸改为框选。"""
        from android.view import MotionEvent

        try:
            action = int(event.getActionMasked())
            pointers = int(event.getPointerCount())
            if action == int(MotionEvent.ACTION_DOWN):
                self._box_swallow = False
                self._box_raw = {}
                if pointers >= 2:
                    self._start_box(row, event, index)
                    return True
                return False
            if self._box_swallow:
                if action in (int(MotionEvent.ACTION_MOVE), int(MotionEvent.ACTION_POINTER_UP)):
                    self._apply_box(row, event, index)
                    self._box_kick_scroll()
                if action in (int(MotionEvent.ACTION_UP), int(MotionEvent.ACTION_CANCEL)):
                    self._box_swallow = False
                    self._box_raw = {}
                    self._box_row = None
                    self._box_base = []
                    self._box_lo = None
                    self._box_hi = None
                    self._apply_bottom()
                return True
            if action == int(MotionEvent.ACTION_POINTER_DOWN) and pointers >= 2:
                self._start_box(row, event, index)
                return True
        except BaseException as error:
            _log("row touch", error)
        return False

    def _box_top_screen(self):
        if self._box_row is None:
            return 0.0
        try:
            location = [0, 0]
            self._box_row.getLocationOnScreen(location)
            return float(location[1])
        except Exception:
            return 0.0

    def _apply_box(self, row, event, index):
        try:
            for pointer in range(int(event.getPointerCount())):
                self._box_raw[int(event.getPointerId(pointer))] = float(event.getRawY(pointer))
        except Exception as error:
            _log("box raw", error)
        self._apply_box_units()

    def _apply_box_units(self):
        """按手指当前屏幕位置重算框选范围；自动滚动的每一帧也走这里。"""
        entries = self.entries
        if not entries or not self._box_raw:
            return
        pitch = float(self._row_pitch or 1)
        top = self._box_top_screen()
        units = [self._box_index + (raw - top) / pitch for raw in self._box_raw.values()]
        low = min(units)
        high = max(units)
        # 框选范围只扩不缩：两指一起往下拖时不会丢掉已覆盖的行，避免出现「跳格」
        if self._box_low is None or low < self._box_low:
            self._box_low = low
        if self._box_high is None or high > self._box_high:
            self._box_high = high
        tail = len(entries) - 1
        first = max(0, min(tail, int(math.floor(self._box_low))))
        last = max(0, min(tail, int(math.floor(self._box_high))))
        chosen = list(self._box_base)
        for pos in range(first, last + 1):
            path = entries[pos]["path"]
            if path not in chosen:
                chosen.append(path)
        old_first = first if self._box_lo is None else min(first, self._box_lo)
        old_last = last if self._box_hi is None else max(last, self._box_hi)
        self._box_lo = first
        self._box_hi = last
        self.selected = chosen
        for pos in range(max(0, old_first), min(len(entries), old_last + 1)):
            self._paint_row(entries[pos]["path"])
        self._apply_bottom()

    def _box_edge_scroll(self):
        """手指靠近列表上下边缘时返回 (方向, 每帧像素)，否则 (0, 0)。"""
        if not self._box_raw:
            return 0, 0
        try:
            location = [0, 0]
            self.scroll.getLocationOnScreen(location)
            top = float(location[1])
            bottom = top + float(self.scroll.getHeight())
        except Exception:
            return 0, 0
        band = float(_dp(self.context, 80))
        step = float(_dp(self.context, 14))
        if band <= 0 or bottom <= top:
            return 0, 0
        lowest = max(self._box_raw.values())
        highest = min(self._box_raw.values())
        if lowest > bottom - band:
            ratio = min(1.0, (lowest - (bottom - band)) / band)
            return 1, max(2.0, step * ratio)
        if highest < top + band:
            ratio = min(1.0, ((top + band) - highest) / band)
            return -1, max(2.0, step * ratio)
        return 0, 0

    def _box_kick_scroll(self):
        if self._box_scrolling:
            return
        if not self._box_edge_scroll()[0]:
            return
        self._box_scrolling = True
        self.scroll.postDelayed(self._box_scroll_runnable, 16)

    def _box_scroll_tick(self):
        self._box_scrolling = False
        if not self._box_swallow or self._closed:
            return
        direction, amount = self._box_edge_scroll()
        if not direction:
            return
        before = int(self.scroll.getScrollY())
        self.scroll.scrollBy(0, int(direction * amount))
        if int(self.scroll.getScrollY()) == before:
            return
        self._apply_box_units()
        self._box_scrolling = True
        self.scroll.postDelayed(self._box_scroll_runnable, 16)

    def clear_selection(self):
        "退出多选：只重绘受影响的行，不重建列表（保持滚动位置）"
        if getattr(self, "_path_editing", False):
            self._end_path_edit(commit=False)
        paths = list(self.selected)
        self.selected = []
        for path in paths:
            self._paint_row(path)
        self._apply_bottom()

    def select_all(self):
        self.selected = [item["path"] for item in self.entries]
        for item in self.entries:
            self._paint_row(item["path"])
        self._apply_bottom()

    def invert_selection(self):
        "反选：已选的取消，未选的全选上"
        chosen = set(self.selected)
        self.selected = [item["path"] for item in self.entries
                         if item["path"] not in chosen]
        for item in self.entries:
            self._paint_row(item["path"])
        self._apply_bottom()

    # ---------------- 打开 / 分享
    def _suffix_of(self, path):
        """打开方式记忆的键：小写后缀（带点），没有后缀用空串。"""
        return os.path.splitext(os.path.basename(path))[1].lower()

    def _open_with_map(self):
        if self._open_with_cache is None:
            self._open_with_cache = _load_open_with(self.context)
        return self._open_with_cache

    def _open_targets(self, path):
        """能打开该文件的应用：[(标签, 包名, Activity)]，取不到就返回空列表。"""
        from android.content import Intent
        from android.net import Uri
        from java.io import File

        items = []
        try:
            package_manager = self.context.getPackageManager()
            intent = Intent(Intent.ACTION_VIEW)
            intent.setDataAndType(Uri.fromFile(File(path)), _mime_of(path))
            infos = package_manager.queryIntentActivities(intent, 0)
            for index in range(int(infos.size())):
                info = infos.get(index)
                activity = info.activityInfo
                try:
                    label = str(info.loadLabel(package_manager))
                except Exception:
                    label = str(activity.packageName)
                items.append((label, str(activity.packageName), str(activity.name)))
        except Exception as error:
            _log("open targets", error)
        return items

    def _launch_view(self, path, package=None, name=None):
        from android.content import ComponentName, Intent
        from android.net import Uri
        from java.io import File

        _relax_file_uri()
        intent = Intent(Intent.ACTION_VIEW)
        intent.setDataAndType(Uri.fromFile(File(path)), _mime_of(path))
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        intent.addFlags(0x00000001)  # FLAG_GRANT_READ_URI_PERMISSION
        if package and name:
            intent.setComponent(ComponentName(package, name))
        self.context.startActivity(intent)

    def open_file(self, path, choose=None):
        """点文件：有记住的打开方式就直接用；没有（或指定 choose）就弹自己的选择框。"""
        try:
            if not os.path.isfile(path):
                self.set_status("文件不存在")
                return
            suffix = self._suffix_of(path)
            if choose is None:
                # 先按后缀直接打开；记住的组件失效了就清掉，回落到选择框
                choose = self._open_with_map().get(suffix)
                if choose:
                    try:
                        self._launch_view(path, choose.get("package"), choose.get("activity"))
                        return
                    except Exception as error:
                        _log("open remembered", error)
                        self._open_with_map().pop(suffix, None)
                        _save_open_with(self.context, self._open_with_map())
            self._open_with_dialog(path, suffix)
        except Exception as error:
            _log("open file", error)
            self.set_status("没有可打开该文件的应用")

    def _open_with_dialog(self, path, suffix):
        """打开方式选择框：勾选"记住"后，同后缀的文件以后点一下就直接用它打开。"""
        from android.app import AlertDialog
        from android.view import ViewGroup
        from android.widget import CheckBox, LinearLayout, ScrollView, TextView

        context = self.context
        targets = self._open_targets(path)
        if not targets:
            self.set_status("没有可打开该文件的应用")
            return
        remembered = self._open_with_map().get(suffix) or {}
        current = (str(remembered.get("package") or ""), str(remembered.get("activity") or ""))

        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 18), _dp(context, 10), _dp(context, 18), _dp(context, 6))

        check = CheckBox(context)
        check.setText("记住，以后 %s 都用它打开" % (suffix or "这类文件"))
        check.setChecked(True)
        check.setTextSize(12)
        check.setTextColor(_color(_INK))
        box.addView(check, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                                                    ViewGroup.LayoutParams.WRAP_CONTENT))

        holder = {"dialog": None}

        def pick(package, name):
            if check.isChecked():
                self._open_with_map()[suffix] = {"package": package, "activity": name}
                _save_open_with(self.context, self._open_with_map())
            dialog = holder.get("dialog")
            if dialog is not None:
                try:
                    dialog.dismiss()
                except Exception:
                    pass
            try:
                self._launch_view(path, package, name)
            except Exception as error:
                _log("open with pick", error)
                self.set_status("打开失败：%s" % error)

        for label, package, name in targets:
            row = LinearLayout(context)
            row.setOrientation(LinearLayout.VERTICAL)
            row.setPadding(_dp(context, 6), _dp(context, 8), _dp(context, 6), _dp(context, 8))
            row.setBackground(_rounded(context, _SOFT, 12))

            text = TextView(context)
            text.setText(label + ("（已记住）" if (package, name) == current else ""))
            text.setTextSize(14)
            text.setTextColor(_color(_INK if (package, name) != current else _ACCENT))
            text.setSingleLine(True)
            text.setEllipsize(_ellipsize_end())
            row.addView(text, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                                                        ViewGroup.LayoutParams.WRAP_CONTENT))

            where = TextView(context)
            where.setText(package)
            where.setTextSize(10)
            where.setTextColor(_color(_MUTED))
            where.setSingleLine(True)
            where.setEllipsize(_ellipsize_middle())
            row.addView(where, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                                                         ViewGroup.LayoutParams.WRAP_CONTENT))

            row.setOnClickListener(_click_class()(
                lambda package=package, name=name: pick(package, name)))
            params = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                                              ViewGroup.LayoutParams.WRAP_CONTENT)
            params.topMargin = _dp(context, 4)
            box.addView(row, params)

        scroll = ScrollView(context)
        scroll.addView(box, ViewGroup.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                                                   ViewGroup.LayoutParams.WRAP_CONTENT))

        builder = AlertDialog.Builder(context)
        builder.setTitle("打开方式：%s" % os.path.basename(path))
        builder.setView(scroll)
        builder.setNegativeButton("取消", None)
        holder["dialog"] = builder.show()
        self._open_dialog = holder

    def open_with_selected(self):
        """多选态底部「打开方式」：强制弹选择框，用来改掉已经记住的打开方式。"""
        files = [path for path in self.selected if os.path.isfile(path)]
        if not files:
            self.set_status("只支持对单个文件选择打开方式")
            return
        if len(files) > 1:
            self.set_status("只能对单个文件选择打开方式")
            return
        self.open_file(files[0], choose=True)

    def do_share(self):
        paths = [path for path in self.selected if os.path.isfile(path)]
        if not paths:
            self.set_status("只支持分享文件")
            return
        try:
            from android.content import Intent
            from android.net import Uri
            from java.io import File
            from java.util import ArrayList

            _relax_file_uri()
            uris = ArrayList()
            for path in paths:
                uris.add(Uri.fromFile(File(path)))
            if len(paths) == 1:
                intent = Intent(Intent.ACTION_SEND)
                intent.putExtra(Intent.EXTRA_STREAM, uris.get(0))
            else:
                intent = Intent(Intent.ACTION_SEND_MULTIPLE)
                intent.putParcelableArrayListExtra(Intent.EXTRA_STREAM, uris)
            intent.setType(_mime_of(paths[0]) if len(paths) == 1 else "*/*")
            intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            intent.addFlags(0x00000001)
            self.context.startActivity(Intent.createChooser(intent, "分享"))
        except Exception as error:
            _log("share", error)
            self.set_status("分享失败：%s" % error)

    # ---------------- 复制 / 移动 / 粘贴
    def do_copy(self):
        self._set_clip("copy")

    def do_move(self):
        self._set_clip("move")

    def _set_clip(self, mode):
        if not self.selected:
            return
        with _CLIP_LOCK:
            _CLIP["mode"] = mode
            _CLIP["paths"] = list(self.selected)
        count = len(self.selected)
        self.selected = []
        self._render(keep_scroll=True)
        self._apply_bottom()
        self.set_status("已%s %d 项，进入目标目录后点“粘贴”" % ("复制" if mode == "copy" else "剪切", count))

    def paste(self):
        with _CLIP_LOCK:
            mode = _CLIP.get("mode")
            paths = list(_CLIP.get("paths") or [])
        if not paths:
            self.set_status("剪贴板为空：先长按选择并点复制/移动")
            return
        target_dir = self.path
        self.set_status("处理中…")

        def work():
            done = 0
            failed = []
            for src in paths:
                try:
                    if not os.path.exists(src):
                        failed.append(os.path.basename(src) + "（源已不存在）")
                        continue
                    if os.path.isdir(src) and (target_dir == src or target_dir.startswith(src + os.sep)):
                        failed.append(os.path.basename(src) + "（不能粘贴到自身）")
                        continue
                    dest = _unique_dest(os.path.join(target_dir, os.path.basename(src)))
                    if mode == "move":
                        shutil.move(src, dest)
                    else:
                        _copy_any(src, dest)
                    done += 1
                except Exception as error:
                    failed.append("%s（%s）" % (os.path.basename(src), error))
            with _CLIP_LOCK:
                if mode == "move" and not failed:
                    _CLIP["mode"] = None
                    _CLIP["paths"] = []
            def apply():
                self.set_status("已%s %d 项" % ("移动" if mode == "move" else "复制", done)
                                + ("，失败 %d 项：%s" % (len(failed), "；".join(failed[:2])) if failed else ""))
                self.reload()
            _post(apply)

        threading.Thread(target=work, daemon=True).start()

    # ---------------- 删除 / 改名 / 新建
    def do_delete(self):
        if not self.selected:
            return
        count = len(self.selected)
        _dialog_confirm(self.context, "删除", "确定删除 %d 项？删除后不可恢复。" % count,
                        self._delete_selected, "删除")

    def _delete_selected(self):
        paths = list(self.selected)
        self.set_status("正在删除…")

        def work():
            done = 0
            failed = []
            for path in paths:
                try:
                    _remove_any(path)
                    done += 1
                except Exception as error:
                    failed.append("%s（%s）" % (os.path.basename(path), error))
            def apply():
                self.selected = []
                self._apply_bottom()
                self.set_status("已删除 %d 项" % done
                                + ("，失败 %d 项：%s" % (len(failed), "；".join(failed[:2])) if failed else ""))
                self.reload()
            _post(apply)

        threading.Thread(target=work, daemon=True).start()

    def do_rename(self):
        if len(self.selected) != 1:
            self.set_status("改名需要且只能选择 1 项")
            return
        path = self.selected[0]
        _dialog_input(self.context, "重命名", os.path.basename(path),
                      lambda name: self._rename(path, name))

    def _rename(self, path, name):
        if not name:
            return
        if "/" in name:
            self.set_status("名称不能包含 /")
            return
        target = os.path.join(os.path.dirname(path), name)
        if target == path:
            return
        try:
            if os.path.exists(target):
                self.set_status("同名文件已存在")
                return
            os.rename(path, target)
            self.selected = []
            self._apply_bottom()
            self.set_status("已重命名为 %s" % name)
            self.reload()
        except Exception as error:
            _log("rename", error)
            self.set_status("重命名失败：%s" % error)

    def new_folder(self):
        _dialog_input(self.context, "新建文件夹",time.strftime('%Y-%m-%d'),
                      lambda name: self._make_dir(name))

    def make_shortcut(self):
        """把当前目录创建成桌面图标：点图标直接用本页面打开该目录。"""
        path = self.path
        if not os.path.isdir(path):
            self.set_status("当前不是文件夹")
            return
        label = os.path.basename(path.rstrip("/")) or path
        try:
            result = _pin_shortcut(self.context, path, label)
        except BaseException as error:
            _log("pin shortcut", error)
            result = "失败：%s" % type(error).__name__
        self.set_status("%s · %s" % (label, result))

    def _make_dir(self, name):
        if not name:
            return
        if "/" in name:
            self.set_status("名称不能包含 /")
            return
        target = os.path.join(self.path, name)
        try:
            os.makedirs(target)
            self.set_status("已创建 %s" % name)
            self.reload()
        except FileExistsError:
            self.set_status("同名文件夹/文件已存在")
        except Exception as error:
            _log("make dir", error)
            self.set_status("新建失败：%s" % error)

    # ---------------- 书签
    def _pin_bookmark(self, path, name):
        """书签行右侧 📁：直接把这个目录放到桌面（系统会弹一次「添加至桌面」确认）。"""
        from android.widget import Toast

        if not path:
            return
        label = str(name or "").strip() or os.path.basename(str(path).rstrip("/")) or str(path)
        try:
            result = _pin_shortcut(self.context, str(path), label)
        except BaseException as error:
            _log("pin bookmark", error)
            result = "创建失败：%s" % type(error).__name__
        try:
            Toast.makeText(self.context, result, Toast.LENGTH_SHORT).show()
        except Exception:
            pass

    def _add_current_bookmark_click(self):
        self._add_current_bookmark()
        return True

    def _add_current_bookmark(self):
        try:
            bookmarks = _load_bookmarks(self.context)
            path = self.path
            if any(item.get("path") == path for item in bookmarks):
                self.set_status("当前目录已在书签中")
                return
            bookmarks.append({"name": _friendly(path), "path": path})
            _save_bookmarks(self.context, bookmarks)
            self.set_status("已收藏：%s" % _friendly(path))
        except Exception as error:
            _log("add bookmark", error)

    def _remove_bookmark(self, path):
        try:
            bookmarks = [item for item in _load_bookmarks(self.context)
                         if item.get("path") != path]
            _save_bookmarks(self.context, bookmarks)
            self.set_status("已移除书签")
        except Exception as error:
            _log("remove bookmark", error)

    def _confirm_remove_bookmark(self, path, label=None):
        _dialog_confirm(self.context, "移除书签",
                        "确定移除“%s”？" % (label or _friendly(path)),
                        lambda: self._remove_bookmark(path), "移除")

    def bookmarks_dialog(self):
        """书签面板：点击跳转，长按移除，顶部可收藏当前目录。"""
        from android.app import AlertDialog
        from android.view import Gravity, ViewGroup
        from android.widget import LinearLayout, TextView

        context = self.context
        match = ViewGroup.LayoutParams.MATCH_PARENT
        wrap = ViewGroup.LayoutParams.WRAP_CONTENT
        bookmarks = _load_bookmarks(context)
        paths = [item.get("path") for item in bookmarks]
        holder = {"dialog": None}

        def close():
            dialog = holder.get("dialog")
            if dialog is not None:
                try:
                    dialog.dismiss()
                except Exception:
                    pass

        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(0, _dp(context, 6), 0, _dp(context, 6))

        if self.path not in paths:
            add = TextView(context)
            add.setText("＋ 收藏当前目录：%s" % _friendly(self.path))
            add.setTextSize(13)
            add.setTextColor(_color(_ACCENT))
            add.setPadding(_dp(context, 22), _dp(context, 10), _dp(context, 22), _dp(context, 10))
            def add_current():
                # 收藏完立刻重开面板：列表当场多出一条，而不是整个对话框消失
                close()
                self._add_current_bookmark()
                self.bookmarks_dialog()

            add.setOnClickListener(_click_class()(add_current))
            box.addView(add, LinearLayout.LayoutParams(match, wrap))

        if not bookmarks:
            empty = TextView(context)
            empty.setText("还没有书签：长按顶部 ★ 可收藏当前目录")
            empty.setTextSize(12)
            empty.setTextColor(_color(_MUTED))
            empty.setPadding(_dp(context, 22), _dp(context, 12), _dp(context, 22), _dp(context, 12))
            box.addView(empty, LinearLayout.LayoutParams(match, wrap))

        for item in bookmarks:
            row = LinearLayout(context)
            row.setOrientation(LinearLayout.HORIZONTAL)
            row.setGravity(Gravity.CENTER_VERTICAL)
            row.setPadding(_dp(context, 22), _dp(context, 8), _dp(context, 22), _dp(context, 8))

            column = LinearLayout(context)
            column.setOrientation(LinearLayout.VERTICAL)
            name = TextView(context)
            name.setText(str(item.get("name") or _friendly(item.get("path"))))
            name.setTextSize(15)
            name.setTextColor(_color(_INK))
            name.setSingleLine(True)
            column.addView(name, LinearLayout.LayoutParams(match, wrap))
            where = TextView(context)
            where.setText(str(item.get("path") or ""))
            where.setTextSize(10)
            where.setTextColor(_color(_MUTED))
            where.setSingleLine(True)
            where.setEllipsize(_ellipsize_middle())
            column.addView(where, LinearLayout.LayoutParams(match, wrap))
            row.addView(column, LinearLayout.LayoutParams(0, wrap, 1.0))

            target = item.get("path")
            label = item.get("name")
            pin = TextView(context)
            pin.setText("📁")
            pin.setTextSize(18)
            pin.setGravity(Gravity.CENTER)
            pin.setPadding(_dp(context, 12), _dp(context, 6), _dp(context, 4), _dp(context, 6))
            pin.setOnClickListener(_click_class()(
                lambda path=target, name=label: self._pin_bookmark(path, name)))
            row.addView(pin, LinearLayout.LayoutParams(wrap, wrap))
            row.setOnClickListener(_click_class()(lambda path=target: (close(), self.navigate(path))))
            row.setOnLongClickListener(_long_click_class()(
                lambda path=target, name=label: (close(), self._confirm_remove_bookmark(path, name))))
            box.addView(row, LinearLayout.LayoutParams(match, wrap))

        builder = AlertDialog.Builder(context)
        builder.setTitle("书签")
        builder.setView(box)
        builder.setNegativeButton("关闭", None)
        holder["dialog"] = builder.show()

    # ---------------- 排序
    def sort_dialog(self):
        options = [("名称 %s" % ("↑" if self.sort_asc else "↓") if self.sort_key == "name" else "名称", "name"),
                   ("大小 %s" % ("↑" if self.sort_asc else "↓") if self.sort_key == "size" else "大小", "size"),
                   ("修改时间 %s" % ("↑" if self.sort_asc else "↓") if self.sort_key == "time" else "修改时间", "time"),
                   ("类型 %s" % ("↑" if self.sort_asc else "↓") if self.sort_key == "type" else "类型", "type"),
                   ("显示隐藏文件：%s" % ("开" if self.show_hidden else "关"), "hidden")]

        def pick(key):
            if key == "hidden":
                self.show_hidden = not self.show_hidden
            elif key == self.sort_key:
                self.sort_asc = not self.sort_asc
            else:
                self.sort_key = key
                self.sort_asc = True
            self.reload()

        _dialog_choice(self.context, "排序与显示", options, self.sort_key, pick)

    # ---------------- 搜索结果定位
    def open_containing_folder(self):
        """跳到选中条目所在目录，并在列表里定位到它。

        搜索结果是跨目录的，光跳到目录没用，
        所以跳过去之后把目标行滚动到视野内。
        """
        if not self.selected:
            return
        target = self.selected[-1]
        folder = _parent(target)
        if not os.path.isdir(folder):
            self.set_status("所在目录不存在：%s" % folder)
            return
        name = os.path.basename(target.rstrip("/")) or target
        if self.mode == "search":
            # 记住搜索现场：跳走之后按返回还能回到搜索结果和滚动位置
            self._search_back = {"query": self.search_query,
                                 "scroll": int(self.scroll.getScrollY()),
                                 "entries": self.entries}
        self.clear_selection()
        if self.mode == "search":
            self.mode = "browse"
            self._hide_search()
        self.set_status("打开 %s 所在文件夹" % name)
        self._reveal = target
        self.navigate(folder, keep_scroll=False)

    def _apply_reveal(self):
        """跳到所在目录后，把目标行滚到视野内。"""
        target = getattr(self, "_reveal", None)
        if not target:
            return
        self._reveal = None
        ref = self._rows.get(target)
        if ref is None:
            return
        try:
            self.scroll.smoothScrollTo(0, max(0, int(ref[0].getTop()) - self._row_pitch))
        except Exception as error:
            _log("reveal scroll", error)

    def _restore_search_back(self):
        """从「所在文件夹」跳出去之后按返回：回到搜索态，带原关键词和滚动位置。"""
        state = getattr(self, "_search_back", None)
        if not state:
            return False
        self._search_back = None
        query = state.get("query") or ""
        if not query:
            return False
        from android.view import View

        self.mode = "search"
        self.search_query = query
        self.crumb_scroll.setVisibility(View.GONE)
        self.search_bar.setVisibility(View.VISIBLE)
        self._restoring_search = True
        try:
            self.search_edit.setText(query)
            self.search_edit.clearFocus()
        except Exception as error:
            _log("restore search text", error)
        finally:
            self._restoring_search = False
        self.entries = state.get("entries") or []
        self.selected = []
        self.searching = False
        self._render()
        self._apply_bottom()
        self._sync_title()
        self._saved_scroll = int(state.get("scroll") or 0)
        self._kick_grow()
        self.set_status("已回到搜索结果：%s" % query)
        return True

    # ---------------- 搜索
    def enter_search(self):
        from android.view import View

        self.mode = "search"
        self.crumb_scroll.setVisibility(View.GONE)
        self.search_bar.setVisibility(View.VISIBLE)
        self.entries = []
        self.selected = []
        self._apply_bottom()
        self._render()
        self._sync_title()
        self.search_edit.requestFocus()

    def exit_search(self):
        self.search_query = ""
        try:
            self.search_edit.setText("")
        except Exception:
            pass
        self.navigate(self.path)
        try:
            from android.view.inputmethod import InputMethodManager
            from android.content import Context
            manager = self.context.getSystemService(Context.INPUT_METHOD_SERVICE)
            manager.hideSoftInputFromWindow(self.search_edit.getWindowToken(), 0)
        except Exception as error:
            _log("hide ime", error)
        try:
            self.root.requestFocus()
        except Exception:
            pass

    def _hide_search(self):
        from android.view import View

        try:
            self.search_edit.setText("")
        except Exception:
            pass
        self.search_query = ""
        self.searching = False
        self.crumb_scroll.setVisibility(View.VISIBLE)
        self.search_bar.setVisibility(View.GONE)
        try:
            self.root.requestFocus()
        except Exception:
            pass

    def _on_search_text(self, text):
        if getattr(self, "_restoring_search", False):
            return      # 从「所在文件夹」返回时回填文字，不要触发重新搜索
        self.search_query = str(text or "").strip()
        handler = _handler()
        handler.removeCallbacks(self._search_runnable)
        if not self.search_query:
            self.searching = False
            self.entries = []
            self._render()
            self._sync_title()
            return
        handler.postDelayed(self._search_runnable, 350)

    def _run_search(self):
        query = self.search_query.lower()
        if not query:
            return
        base = self.path
        show_hidden = self.show_hidden
        self._gen += 1
        gen = self._gen
        self.loading = True
        self.searching = True
        self.entries = []
        self._render()
        self._sync_title()

        def work():
            results = []
            visited = 0
            last_flush = [0.0]
            lock = threading.Lock()

            def flush(done=False):
                now = time.time()
                if not done and now - last_flush[0] < 0.3:
                    return
                last_flush[0] = now
                with lock:
                    snapshot = list(results)
                self._apply_search(gen, snapshot, done)

            folders = [base]
            cursor = 0
            deadline = time.time() + 30.0
            error = None
            try:
                while cursor < len(folders) and len(results) < _SEARCH_LIMIT and visited < _SEARCH_VISIT:
                    if self._closed or time.time() > deadline:
                        break
                    folder = folders[cursor]
                    cursor += 1
                    try:
                        entries = os.scandir(folder)
                    except OSError:
                        continue
                    with entries:
                        for item in entries:
                            visited += 1
                            if visited > _SEARCH_VISIT or len(results) >= _SEARCH_LIMIT:
                                break
                            if self._closed or time.time() > deadline:
                                break
                            name = item.name
                            if not show_hidden and name.startswith("."):
                                continue
                            try:
                                is_dir = bool(item.is_dir(follow_symlinks=False))
                            except OSError:
                                is_dir = False
                            if is_dir:
                                folders.append(item.path)
                            if query not in name.lower():
                                continue
                            size = 0
                            mtime = 0
                            try:
                                info = item.stat(follow_symlinks=False)
                                size = int(info.st_size)
                                mtime = int(info.st_mtime * 1000)
                            except OSError:
                                pass
                            with lock:
                                results.append({"name": name, "path": item.path,
                                                "dir": is_dir, "size": size, "mtime": mtime})
                            if len(results) % 10 == 0:
                                flush()
                    flush()
            except Exception as exc:
                error = exc
            flush(True)
            if (visited >= _SEARCH_VISIT or len(results) >= _SEARCH_LIMIT) and not self._closed:
                _post(lambda: self.set_status("搜索已达扫描上限，结果可能不全"))
            if error is not None:
                self._apply_search(gen, [], True, str(error))

        threading.Thread(target=work, daemon=True).start()

    def _apply_search(self, gen, results, done=False, error=None):
        """搜索流式渲染：每找到一批就刷新，不等全部扫完。"""
        def apply():
            if gen != self._gen or self._closed:
                return
            self.loading = False
            self.searching = not done
            self.entries = results
            if error:
                self.set_status("搜索出错：%s" % error)
            if self.mode == "search":
                self._append_search()
            else:
                self._render(keep_scroll=True)
            self._sync_title()
        _post(apply)

    def dispose(self):
        self._closed = True
        _VIEW_CACHE.clear()      # 视图缓存带着旧 Activity 的 context，销毁时必须清掉
        try:
            if self._back_dispatcher is not None and self._back_callback is not None:
                self._back_dispatcher.unregisterOnBackInvokedCallback(self._back_callback)
        except Exception as error:
            _log("unregister back", error)
        self._back_dispatcher = None
        self._back_callback = None
        try:
            handler = _handler()
            handler.removeCallbacks(self._search_runnable)
            if self._clear_status_runnable is not None:
                handler.removeCallbacks(self._clear_status_runnable)
        except Exception as error:
            _log("dispose", error)


def _ellipsize_middle():
    from android.text import TextUtils
    return TextUtils.TruncateAt.MIDDLE


def _ellipsize_end():
    from android.text import TextUtils
    return TextUtils.TruncateAt.END


# ---------------------------------------------------------------- 对外入口

def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，目录扫描走后台线程。"""
    _VIEW_CACHE.clear()      # 新 Activity 新 context，旧缓存视图不能复用，顺便防止泄漏
    page = _Page(context)
    _trace("build 1: page ready")
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _install_back_handler(context, page)
    _trace("build 2: key handler")
    _install_back_invoked(page, context)
    _trace("build 3: back invoked")
    _install_fullscreen(page, context)
    _trace("build 4: fullscreen")
    return page.root


def release_page(context=None):
    """Activity 销毁时解绑活跃页面，避免后台任务写进已销毁的 View。"""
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


def shortcut_open(application_context, args="{}"):
    """ShortcutActionActivity 动作入口：打开 FeedbackActivity 的文件浏览页面。"""
    try:
        label = "文件浏览"
        target = None
        try:
            payload = json.loads(args) if isinstance(args, str) else (args or {})
            if isinstance(payload, dict):
                if str(payload.get("label") or "").strip():
                    label = str(payload.get("label")).strip()
                raw = str(payload.get("path") or "").strip()
                if raw and os.path.isdir(raw):
                    target = raw
        except Exception:
            pass
        if target:
            # 已存在活跃页面时 Activity 会被复用（不重建、不消费 _START_PATH），
            # 所以两条路都铺：既记给新页面，也直接让老页面跳过去。
            _START_PATH[0] = time.time()
            _START_PATH[1] = target
            page = _ACTIVE.get("page")
            if page is not None and not getattr(page, "_closed", False):
                _post(lambda: page.navigate(target, False))
        from android.content import Intent
        from android.net import Uri
        from com.kingzcheung.xime.ui.feedback import FeedbackActivity

        intent = Intent(application_context, FeedbackActivity)
        intent.setData(Uri.parse("xime://feature/filebrowser_ui"))
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.putExtra("python_module", "filebrowser_ui")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        _log("shortcut_open", exc)
        return "error: %s: %s" % (type(exc).__name__, exc)


def close_page():
    """RPC：让当前反馈页自行退出（热更新 reload 前先调，避免与后台线程竞态）。"""
    page = _ACTIVE.get("page")
    if page is None:
        return {"ok": False}
    page._closed = True
    _post(page.context.finish)
    return {"ok": True}


def init(files_dir=None):
    """兼容 app.py 的 feature_feedback.init 调用习惯；本模块无需初始化。"""
    return True


def on_activity_result(context, request_code, result_code, data):
    """本页不使用系统选文件回调。"""
    return None


# ---------------------------------------------------------------- RPC 入口

def _rpc(payload):
    return json.dumps(payload, ensure_ascii=False)


def file_list(path=None, show_hidden=False):
    """RPC：列出目录，返回名称/大小/时间。"""
    try:
        target = _norm(path) or _ROOT
        items = _sorted(_scan(target, bool(show_hidden), dir_info=True), "name", True)
        return _rpc({"ok": True, "path": target, "count": len(items), "entries": items})
    except Exception as error:
        return _rpc({"ok": False, "error": str(error)})


def state():
    """RPC：当前页面状态。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": True, "open": False})
    return _rpc({"ok": True, "open": True, "path": page.path, "mode": page.mode,
                 "count": len(page.entries), "loading": page.loading,
                 "selected": list(page.selected), "sort": [page.sort_key, page.sort_asc],
                 "show_hidden": page.show_hidden, "query": page.search_query})


def navigate(path):
    """RPC：让当前页面跳到指定目录。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    _post(lambda: page.navigate(path))
    return _rpc({"ok": True, "path": _norm(path)})


def _launch_host(module="filebrowser_ui"):
    """用 Application context 启动 Python 页面宿主，优先走宿主 Companion.start（和扫码页一致）。"""
    try:
        from android.app import ActivityThread

        application = ActivityThread.currentApplication()
        if application is None:
            return False
        app_cls = application.getClassLoader().loadClass(
            "com.kingzcheung.xime.ui.feedback.FeedbackActivity")
        companion = app_cls.getDeclaredField("Companion")
        companion.setAccessible(True)
        companion.get(None).start(application, module, "文件浏览")
        return True
    except Exception as error:
        _log("launch host companion", error)
    try:
        from android.app import ActivityThread
        from android.content import Intent
        from java import jclass

        application = ActivityThread.currentApplication()
        if application is None:
            return False
        host = jclass("com.kingzcheung.xime.ui.feedback.FeedbackActivity")
        intent = Intent(application, host)
        intent.addFlags(0x10000000)  # FLAG_ACTIVITY_NEW_TASK
        intent.putExtra("python_module", module)
        intent.putExtra("python_module_label", "文件浏览")
        application.startActivity(intent)
        return True
    except Exception as error:
        _log("launch host", error)
        return False


def open_path(path=None, wait=8.0):
    """RPC：打开文件浏览页并直接跳到指定目录；页面未开时自动启动宿主 Activity。"""
    target = _norm(path) or _ROOT
    page = _ACTIVE.get("page")
    if page is not None:
        _post(lambda: page.navigate(target))
        return _rpc({"ok": True, "path": target, "launched": False})
    if not _launch_host("filebrowser_ui"):
        return _rpc({"ok": False, "error": "launch_failed"})

    def waiter():
        deadline = time.time() + float(wait or 8.0)
        while time.time() < deadline:
            time.sleep(0.2)
            current = _ACTIVE.get("page")
            if current is not None:
                _post(lambda: current.navigate(target))
                return

    threading.Thread(target=waiter, daemon=True).start()
    return _rpc({"ok": True, "path": target, "launched": True})


def sort_by(key="name", asc=None):
    """RPC：设置排序字段/方向（key: name/size/time/type）。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    key = str(key or "name")
    if key not in ("name", "size", "time", "type"):
        return _rpc({"ok": False, "error": "bad_key"})
    _post(lambda: (setattr(page, "sort_key", key),
                   setattr(page, "sort_asc", page.sort_asc if asc is None else bool(asc)),
                   page.reload()))
    return _rpc({"ok": True, "key": key})


def set_hidden(flag=True):
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    _post(lambda: (setattr(page, "show_hidden", bool(flag)), page.reload()))
    return _rpc({"ok": True, "show_hidden": bool(flag)})


def search(query, path=None):
    """RPC：在当前页目录（或指定目录）递归搜索文件名。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    text = str(query or "").strip()
    if not text:
        return _rpc({"ok": False, "error": "empty_query"})

    def kick():
        page.enter_search()
        page.search_edit.setText(text)
    _post(kick)
    return _rpc({"ok": True, "query": text})


def make_dir(name, parent=None):
    """RPC：新建文件夹（默认当前目录）。"""
    try:
        folder = _norm(parent) or (_ACTIVE["page"].path if _ACTIVE.get("page") else _ROOT)
        name = str(name or "").strip()
        if not name or "/" in name:
            return _rpc({"ok": False, "error": "bad_name"})
        target = os.path.join(folder, name)
        os.makedirs(target)
        _refresh_page()
        return _rpc({"ok": True, "path": target})
    except Exception as error:
        return _rpc({"ok": False, "error": str(error)})


def rename(path, new_name):
    """RPC：重命名单个文件/目录。"""
    try:
        source = _norm(path)
        name = str(new_name or "").strip()
        if not source or not name or "/" in name:
            return _rpc({"ok": False, "error": "bad_args"})
        target = os.path.join(os.path.dirname(source), name)
        if os.path.exists(target):
            return _rpc({"ok": False, "error": "target_exists"})
        os.rename(source, target)
        _refresh_page()
        return _rpc({"ok": True, "path": target})
    except Exception as error:
        return _rpc({"ok": False, "error": str(error)})


def delete(paths):
    """RPC：删除一组路径；拒绝删除根级目录。"""
    try:
        targets = _as_paths(paths)
        for path in targets:
            if path in ("/", "/storage", "/storage/emulated", _ROOT):
                return _rpc({"ok": False, "error": "refuse_root", "path": path})
        done = []
        failed = []
        for path in targets:
            try:
                _remove_any(path)
                done.append(path)
            except Exception as error:
                failed.append({"path": path, "error": str(error)})
        _refresh_page()
        return _rpc({"ok": not failed, "done": done, "failed": failed})
    except Exception as error:
        return _rpc({"ok": False, "error": str(error)})


def copy(paths):
    """RPC：把路径放入复制剪贴板（页面内点粘贴或调 paste 生效）。"""
    targets = _as_paths(paths)
    with _CLIP_LOCK:
        _CLIP["mode"] = "copy"
        _CLIP["paths"] = targets
    return _rpc({"ok": True, "mode": "copy", "paths": targets})


def move(paths):
    targets = _as_paths(paths)
    with _CLIP_LOCK:
        _CLIP["mode"] = "move"
        _CLIP["paths"] = targets
    return _rpc({"ok": True, "mode": "move", "paths": targets})


def paste(target_dir=None):
    """RPC：把剪贴板内容粘贴到当前目录或指定目录。"""
    try:
        with _CLIP_LOCK:
            mode = _CLIP.get("mode")
            sources = list(_CLIP.get("paths") or [])
        if not sources:
            return _rpc({"ok": False, "error": "empty_clipboard"})
        page = _ACTIVE.get("page")
        folder = _norm(target_dir) or (page.path if page else _ROOT)
        done = []
        failed = []
        for source in sources:
            try:
                if not os.path.exists(source):
                    failed.append({"path": source, "error": "missing"})
                    continue
                if os.path.isdir(source) and (folder == source or folder.startswith(source + os.sep)):
                    failed.append({"path": source, "error": "into_itself"})
                    continue
                dest = _unique_dest(os.path.join(folder, os.path.basename(source)))
                if mode == "move":
                    shutil.move(source, dest)
                else:
                    _copy_any(source, dest)
                done.append(dest)
            except Exception as error:
                failed.append({"path": source, "error": str(error)})
        with _CLIP_LOCK:
            if mode == "move" and not failed:
                _CLIP["mode"] = None
                _CLIP["paths"] = []
        _refresh_page()
        return _rpc({"ok": not failed, "mode": mode, "done": done, "failed": failed})
    except Exception as error:
        return _rpc({"ok": False, "error": str(error)})


def open_file(path):
    """RPC：用系统应用打开文件（等价点击列表里的文件）。"""
    page = _ACTIVE.get("page")
    target = _norm(path)
    if page is not None:
        _post(lambda: page.open_file(target))
        return _rpc({"ok": True, "posted": True, "path": target})
    return _rpc({"ok": False, "error": "page_not_open"})


def bookmarks():
    """RPC：列出书签。"""
    page = _ACTIVE.get("page")
    context = page.context if page is not None else None
    if context is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    return _rpc({"ok": True, "bookmarks": _load_bookmarks(context)})


def add_bookmark(path=None, name=None):
    """RPC：收藏指定目录（默认当前目录）。"""
    page = _ACTIVE.get("page")
    context = page.context if page is not None else None
    if context is None:
        return _rpc({"ok": False, "error": "page_not_open"})
    target = _norm(path) if path else page.path
    items = _load_bookmarks(context)
    if any(item.get("path") == target for item in items):
        return _rpc({"ok": True, "exists": True, "bookmarks": items})
    items.append({"name": str(name or _friendly(target)), "path": target})
    _save_bookmarks(context, items)
    return _rpc({"ok": True, "bookmarks": items})


def remove_bookmark(path):
    """RPC：移除指定路径的书签。"""
    page = _ACTIVE.get("page")
    context = page.context if page is not None else None
    target = _norm(path)
    if context is None or not target:
        return _rpc({"ok": False, "error": "page_not_open"})
    items = [item for item in _load_bookmarks(context) if item.get("path") != target]
    _save_bookmarks(context, items)
    return _rpc({"ok": True, "bookmarks": items})


def _as_paths(paths):
    if isinstance(paths, str):
        items = [part for part in paths.replace("\n", "|").split("|") if part.strip()]
    elif isinstance(paths, (list, tuple, set)):
        items = [str(part) for part in paths]
    else:
        items = []
    return [_norm(part) for part in items if _norm(part)]


def _refresh_page():
    page = _ACTIVE.get("page")
    if page is not None:
        _post(page.reload)
