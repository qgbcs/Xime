"""桌面图标管理：纯 Python 原生页面，列出并管理 xime 创建的快捷方式。

参照 task_ui.py / dpm_ui.py / filebrowser_ui.py 的约定：
- build_view 在 FeedbackActivity.onCreate 的主线程执行，只建 View；
- ShortcutManager 的查询 / 改名 / 换图标 / 删除全部丢后台线程，结果用 _post 回主线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存。

页面结构：
- 一级页：统计条 + 搜索/筛选 + 图标卡片列表（标签、id、目标、时间、状态）；
- 二级页：单个图标的全部字段与操作（改名 / 换图标 / 启用 / 删除 / 复制 id）；
  点击目标（python_module / python_func / python_args）直接在详情页编辑框里改，
  保存即重建 intent 并 updateShortcuts，桌面位置不变。

新建走 RpcUiController.createActionShortcut：requestPinShortcut 要求 App 在前台，
所以只允许页面内创建；RPC 侧创建时若 App 不在前台，按系统限制返回失败。

实测约定（Android 15 / ColorOS）：
- getShortcuts(FLAG_MATCH_PINNED|DYNAMIC|MANIFEST) 会返回已禁用（Dis）的 pinned 图标，
  便于清理历史遗留图标；
- updateShortcuts 不传 icon 时保留原图标，所以改名只改标签、点击行为不变；
- disableShortcuts 从桌面移除，enableShortcuts 可恢复，manifest 图标不能改/删。

边缘功能：任何异常只降级为状态条文本或 Toast，不影响 MQTT/HTTP 主流程。
"""
import hashlib
import importlib
import json
import os
import re
import sys
import threading
import time

_REQUEST_PICK_IMAGE = 1001  # 与 FeedbackActivity.REQUEST_PICK_IMAGE 保持一致
_PENDING_PICK = {"shortcut_id": None}

_PROXIES = {}
_ACTIVE = {}
_MAIN_HANDLER = [None]
_COLOR_CACHE = {}
_DENSITY = {}

_PAGE_BG = "#F7F8FA"
_BAR_BG = "#FFFFFF"
_INK = "#1F2937"
_MUTED = "#6B7280"
_ACCENT = "#1A73E8"
_SOFT = "#F1F3F5"
_LINE = "#E5E7EB"
_OK = "#16A34A"
_WARN = "#D97706"
_BAD = "#DC2626"

_MODULE_EXTRA = "python_module"
_FUNC_EXTRA = "python_func"
_ARGS_EXTRA = "python_args"

# 允许改点击目标的宿主：动作宿主读 module/func/args，页面宿主读 module + deeplink。
_TARGET_CLASSES = {
    "ShortcutActionActivity": "com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity",
    "FeedbackActivity": "com.kingzcheung.xime.ui.feedback.FeedbackActivity",
}

_FILTERS = (("all", "全部"), ("pinned", "固定"),
            ("disabled", "已禁用"), ("manifest", "系统声明"))


# ---------------------------------------------------------------- 基础工具

def _dp(context, value):
    density = _DENSITY.get(id(context))
    if density is None:
        density = context.getResources().getDisplayMetrics().density
        _DENSITY[id(context)] = density
    return int(value * density + 0.5)


def _status_inset(context):
    """状态栏高度（px）：FeedbackActivity 为 edge-to-edge，顶栏需自行让出状态栏。"""
    try:
        resources = context.getResources()
        ident = resources.getIdentifier("status_bar_height", "dimen", "android")
        return int(resources.getDimensionPixelSize(ident)) if ident > 0 else 0
    except Exception:
        return 0


def _normalize_color(value, default):
    """把 #RRGGBB / #AARRGGBB（可省略 #）解析成 (a, r, g, b)，非法颜色抛 ValueError。"""
    text = str(value or "").strip() or default
    if text.startswith("#"):
        text = text[1:]
    if len(text) == 6:
        text = "FF" + text
    if len(text) != 8:
        raise ValueError("颜色格式应为 #RRGGBB 或 #AARRGGBB")
    try:
        parts = [int(text[i:i + 2], 16) for i in range(0, 8, 2)]
    except Exception:
        raise ValueError("颜色包含非十六进制字符")
    return tuple(parts)


def _save_bitmap_png(context, bitmap, prefix="icon", stamp=True):
    """把 Bitmap 存成应用私有 PNG，返回绝对路径（ShortcutManager 可读）。"""
    from android.graphics import Bitmap
    from java.io import FileOutputStream
    base = str(context.getFilesDir().getAbsolutePath())
    out_dir = os.path.join(base, "icons")
    if not os.path.isdir(out_dir):
        os.makedirs(out_dir)
    name = ("%s_%d" % (prefix, int(time.time() * 1000))) if stamp else str(prefix)
    path = os.path.join(out_dir, name + ".png")
    output = FileOutputStream(path)
    try:
        saved = bool(bitmap.compress(Bitmap.CompressFormat.PNG, 100, output))
    finally:
        output.close()
    if not saved:
        raise RuntimeError("保存 PNG 失败")
    return path


_ICON_BG_DEFAULT = "#1F2937"
_ICON_FG_DEFAULT = "#FFFFFF"


def _color_file_tag(a, r, g, b):
    if a == 255:
        return "#%02X%02X%02X" % (r, g, b)
    return "#%02X%02X%02X%02X" % (a, r, g, b)


def _safe_icon_name(text):
    value = str(text or "").strip() or "纯色"
    value = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", value).strip(". ") or "图标"
    return value[:24]


def _generate_icon_png(context, text="", bg=_ICON_BG_DEFAULT, fg=_ICON_FG_DEFAULT):
    """生成文字图标 PNG；text 为空时就是纯色圆角方块图标。"""
    from android.graphics import Bitmap, Canvas, Paint, Typeface
    size = 192
    bg_a, bg_r, bg_g, bg_b = _normalize_color(bg, _ICON_BG_DEFAULT)
    text = str(text or "").strip()
    fg_a, fg_r, fg_g, fg_b = 255, 255, 255, 255
    if text:
        fg_a, fg_r, fg_g, fg_b = _normalize_color(fg, _ICON_FG_DEFAULT)
    bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
    canvas = Canvas(bitmap)
    paint = Paint(Paint.ANTI_ALIAS_FLAG)
    # Android 15 上 Chaquopy 调 Paint.setColor(int) 会触发 ColorSpace 异常，setARGB 正常
    paint.setARGB(bg_a, bg_r, bg_g, bg_b)
    canvas.drawRoundRect(0.0, 0.0, float(size), float(size), 36.0, 36.0, paint)
    if text:
        paint.setARGB(fg_a, fg_r, fg_g, fg_b)
        paint.setTypeface(Typeface.DEFAULT_BOLD)
        paint.setTextAlign(Paint.Align.CENTER)
        if len(text) <= 1:
            paint.setTextSize(110.0)
        elif len(text) == 2:
            paint.setTextSize(96.0)
        elif len(text) == 3:
            paint.setTextSize(74.0)
        else:
            paint.setTextSize(56.0)
        metrics = paint.getFontMetrics()
        baseline = size / 2.0 - (metrics.ascent + metrics.descent) / 2.0
        canvas.drawText(text, size / 2.0, baseline, paint)
    name = "%s—%s—%s" % (
        _safe_icon_name(text),
        _color_file_tag(bg_a, bg_r, bg_g, bg_b),
        _color_file_tag(fg_a, fg_r, fg_g, fg_b),
    )
    return _save_bitmap_png(context, bitmap, name, stamp=False)


def _resolve_icon_path(context, icon_path="", text="", bg=_ICON_BG_DEFAULT,
                       fg=_ICON_FG_DEFAULT):
    """新建 / 换图标共用：有 PNG 路径就直接用，否则按文字+背景/前景色生成 PNG。"""
    path = str(icon_path or "").strip()
    if path:
        if path.startswith("res/drawable/"):
            raise ValueError("这是 APK 内置资源，不是独立 PNG：%s；留空可按文字/颜色生成 PNG" % path)
        if not os.path.isfile(path):
            raise ValueError("图标文件不存在：%s" % path)
        return path
    bg_text = str(bg or "").strip() or _ICON_BG_DEFAULT
    fg_text = str(fg or "").strip() or _ICON_FG_DEFAULT
    _normalize_color(bg_text, _ICON_BG_DEFAULT)
    if str(text or "").strip():
        _normalize_color(fg_text, _ICON_FG_DEFAULT)
    return _generate_icon_png(context, text, bg_text, fg_text)


def _icon_meta_file(context):
    base = str(context.getFilesDir().getAbsolutePath())
    return os.path.join(base, "icons", "sources.json")


def _load_icon_meta(context):
    try:
        path = _icon_meta_file(context)
        if not os.path.isfile(path):
            return {}
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except Exception as error:
        _log("load icon meta", error)
        return {}


def _save_icon_meta(context, data):
    try:
        path = _icon_meta_file(context)
        directory = os.path.dirname(path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory)
        temp = path + ".tmp"
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=1)
        os.replace(temp, path)
    except Exception as error:
        _log("save icon meta", error)


def _remember_icon(context, shortcut_id, icon_path, meta=None):
    """记录每个图标 id 对应的 PNG 文件与来源（文字/纯色/选图等），供更换图标回显。"""
    sid = str(shortcut_id or "").strip()
    path = str(icon_path or "").strip()
    if not sid or not path:
        return
    data = _load_icon_meta(context)
    entry = dict(meta or {})
    entry["path"] = path
    entry["updated"] = int(time.time() * 1000)
    data[sid] = entry
    _save_icon_meta(context, data)


def _infer_icon_path(context, row):
    """历史图标兜底：先按生成时间戳找 files/icons，再按参数/标签匹配旧 shortcut_icons。"""
    try:
        base = str(context.getFilesDir().getAbsolutePath())
        out_dir = os.path.join(base, "icons")
        ts = int(row.get("ts") or 0)
        best = ""
        best_diff = None
        if ts and os.path.isdir(out_dir):
            for name in os.listdir(out_dir):
                if not name.lower().endswith(".png"):
                    continue
                match = re.search(r"_(\d{13})\.png$", name)
                if not match:
                    continue
                diff = abs(int(match.group(1)) - ts)
                if diff <= 5000 and (best_diff is None or diff < best_diff):
                    best = os.path.join(out_dir, name)
                    best_diff = diff
        if best:
            return best
        legacy_dir = os.path.join(base, "shortcut_icons")
        if not os.path.isdir(legacy_dir):
            return ""
        haystack = ("%s %s" % (row.get("label") or "", row.get("args") or "")).lower()
        best_score = 0
        for name in os.listdir(legacy_dir):
            if not name.lower().endswith((".png", ".jpg", ".jpeg")):
                continue
            stem = os.path.splitext(name)[0].lower()
            score = 0
            for part in re.split(r"[^a-z0-9]+", stem):
                if len(part) < 2:
                    continue
                if part in haystack:
                    score += len(part)
                alpha = re.match(r"([a-z]+)", part)
                if alpha and alpha.group(1) in haystack:
                    score += len(alpha.group(1))
            if score > best_score:
                best = os.path.join(legacy_dir, name)
                best_score = score
        return best
    except Exception as error:
        _log("infer icon path", error)
        return ""


_RESOURCE_ICON_RULES = (
    ("xime_midea_", "ic_shortcut_midea"),
    ("xime_screen_off_", "ic_screen_off"),
    ("screen_off_auto_ip", "ic_screen_off"),
    ("screen_off_manual_ip", "ic_screen_off"),
)


def _resource_icon_source(context, row):
    """识别 APK 内置 drawable 图标（如空调矢量图），返回其在 APK 内的资源路径。"""
    try:
        sid = str(row.get("id") or "")
        resource_name = ""
        for prefix, name in _RESOURCE_ICON_RULES:
            if sid == prefix or sid.startswith(prefix):
                resource_name = name
                break
        if not resource_name:
            return ""
        resources = context.getResources()
        ident = resources.getIdentifier(resource_name, "drawable",
                                        str(context.getPackageName()))
        if ident <= 0:
            return ""
        return "res/drawable/%s.xml" % resource_name
    except Exception as error:
        _log("resource icon source", error)
        return ""


def _apply_icon_meta(context, row, meta_map):
    row["icon_path"] = ""
    row["icon_kind"] = ""
    row["icon_text"] = ""
    row["icon_bg"] = ""
    row["icon_fg"] = ""
    row["icon_resource"] = ""
    entry = meta_map.get(row.get("id") or "") if isinstance(meta_map, dict) else None
    if isinstance(entry, dict):
        row["icon_path"] = str(entry.get("path") or "").strip()
        row["icon_kind"] = str(entry.get("kind") or "").strip()
        row["icon_text"] = str(entry.get("text") or "")
        row["icon_bg"] = str(entry.get("bg") or "")
        row["icon_fg"] = str(entry.get("fg") or "")
        row["icon_resource"] = str(entry.get("resource") or "").strip()
    if not row["icon_path"]:
        resource = _resource_icon_source(context, row)
        if resource:
            row["icon_path"] = resource
            row["icon_kind"] = "resource"
            row["icon_resource"] = resource
        else:
            inferred = _infer_icon_path(context, row)
            if inferred:
                row["icon_path"] = inferred
                row["icon_kind"] = "inferred"
    return row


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
        Log.e("xime-shortcut", detail[:500])
    except Exception:
        print(detail[:500])


def _handler():
    if _MAIN_HANDLER[0] is None:
        from android.os import Handler, Looper
        _MAIN_HANDLER[0] = Handler(Looper.getMainLooper())
    return _MAIN_HANDLER[0]


_POST = {"lock": threading.RLock(), "pending": [], "posted": False, "runnable": None}


def _run_pending():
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
    """投递到主线程并合并相同回调，避免高频新建 dynamic_proxy 代理。"""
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


def _now_text():
    return time.strftime("%H:%M:%S", time.localtime())


def _dump(payload):
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except Exception:
        return str(payload)


def _ts_text(ms):
    try:
        value = float(ms or 0)
        if value <= 0:
            return "—"
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(value / 1000.0))
    except Exception:
        return "—"


# ---------------------------------------------------------------- 代理类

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
                        self.fn()
                    except BaseException as error:
                        _log("long click", error)
                return True

        cls = _PROXIES["long_click"] = OnLongClickProxy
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
                if self.fn is None:
                    return False
                try:
                    return bool(self.fn(view, key_code, event))
                except BaseException as error:
                    _log("key", error)
                    return False

        cls = _PROXIES["key"] = OnKeyProxy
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

            def afterTextChanged(self, _editable):
                if self.fn is not None:
                    try:
                        self.fn()
                    except BaseException as error:
                        _log("watcher", error)

            def beforeTextChanged(self, _text, _start, _count, _after):
                return None

            def onTextChanged(self, _text, _start, _before, _count):
                return None

        cls = _PROXIES["watcher"] = WatcherProxy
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


# ---------------------------------------------------------------- 视图工具

def _rounded(context, fill, radius_dp):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    return drawable


def _lp(width, height, weight=0.0):
    """布局参数：weight 只影响主轴，次轴高度必须保留，否则子视图会被压成 0 高。"""
    from android.widget import LinearLayout
    return LinearLayout.LayoutParams(width, height, weight)


def _ellipsize_end():
    from android.text import TextUtils
    return TextUtils.TruncateAt.END


def _confirm(context, title, message, on_ok, ok_text="确定"):
    """确认弹窗；确认按钮走 onClick 回调，避免额外写 DialogInterface 代理。"""
    try:
        from android.app import AlertDialog
        builder = AlertDialog.Builder(context)
        builder.setTitle(str(title))
        builder.setMessage(str(message))
        builder.setPositiveButton(str(ok_text), None)
        builder.setNegativeButton("取消", None)
        dialog = builder.create()
        dialog.show()

        def fire():
            try:
                dialog.dismiss()
            except Exception as error:
                _log("dialog dismiss", error)
            try:
                on_ok()
            except BaseException as error:
                _log("dialog ok", error)

        dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener(_click_class()(fire))
    except Exception as error:
        _log("confirm", error)


def _dialog_actions(context, title, message, actions):
    """多选项弹窗：actions = [(按钮文本, 回调)]，最多三个（正面/中性/负面各一个）。

    和 _confirm 同样的做法：按钮的 onClick 自己接管，先关弹窗再执行回调，
    所以点“复制/删除”不会因为默认 dismiss 行为丢掉操作。回调传 None 只关窗。
    """
    try:
        from android.app import AlertDialog
        entries = [(str(text), fn) for text, fn in list(actions)[:3]]
        builder = AlertDialog.Builder(context)
        builder.setTitle(str(title))
        builder.setMessage(str(message))
        slots = (("setPositiveButton", AlertDialog.BUTTON_POSITIVE),
                 ("setNeutralButton", AlertDialog.BUTTON_NEUTRAL),
                 ("setNegativeButton", AlertDialog.BUTTON_NEGATIVE))
        for (setter, _which), (text, _fn) in zip(slots, entries):
            getattr(builder, setter)(text, None)
        dialog = builder.create()
        dialog.show()
        for index, (_setter, which) in enumerate(slots[:len(entries)]):
            fn = entries[index][1]

            def fire(_which=which, _fn=fn):
                try:
                    dialog.dismiss()
                except Exception as error:
                    _log("dialog dismiss", error)
                if _fn is None:
                    return
                try:
                    _fn()
                except BaseException as error:
                    _log("dialog action", error)

            dialog.getButton(which).setOnClickListener(_click_class()(fire))
    except Exception as error:
        _log("dialog actions", error)


def _dialog_input(context, title, initial, on_ok, hint=""):
    """单行输入框弹窗；内容在确认时回传，空串也会回调。"""
    try:
        from android.app import AlertDialog
        from android.text import InputType
        from android.widget import EditText, LinearLayout

        edit = EditText(context)
        edit.setText(str(initial or ""))
        edit.setHint(str(hint or ""))
        edit.setSingleLine(True)
        edit.setTextSize(15.0)
        edit.setTextColor(_color(_INK))
        edit.setHintTextColor(_color(_MUTED))
        edit.setInputType(InputType.TYPE_CLASS_TEXT)
        edit.setBackground(_rounded(context, _SOFT, 10))
        edit.setPadding(_dp(context, 12), _dp(context, 8), _dp(context, 12), _dp(context, 8))
        try:
            edit.setSelection(len(str(initial or "")))
        except Exception as error:
            _log("selection", error)

        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 20), _dp(context, 8), _dp(context, 20), 0)
        box.addView(edit, _lp(-1, -2))

        def submit(_dialog, _which):
            value = str(edit.getText().toString()).strip()
            try:
                on_ok(value)
            except BaseException as error:
                _log("dialog input submit", error)

        builder = AlertDialog.Builder(context)
        builder.setTitle(str(title))
        builder.setView(box)
        builder.setPositiveButton("确定", _dialog_click_class()(submit))
        builder.setNegativeButton("取消", None)
        builder.show()
        edit.requestFocus()
    except Exception as error:
        _log("dialog input", error)


def _dialog_form(context, title, fields, on_submit, ok_text="确定",
                 neutral_text=None, on_neutral=None, templates=None):
    """多字段表单弹窗：fields = [(标签, 初值, 提示)]，确认时回传按顺序排列的文本列表。
    templates = [{"label": ..., "values": [...]}] 时在顶部显示模板按钮，点击自动填充各字段。"""
    try:
        from android.app import AlertDialog
        from android.text import InputType
        from android.view import Gravity
        from android.widget import EditText, HorizontalScrollView, LinearLayout, ScrollView, TextView

        edits = []
        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 20), _dp(context, 2), _dp(context, 20), _dp(context, 2))
        if templates:
            tip = TextView(context)
            tip.setText("模板（点一下自动填写）")
            tip.setTextSize(11.0)
            tip.setTextColor(_color(_MUTED))
            tip.setPadding(_dp(context, 2), _dp(context, 8), 0, 0)
            box.addView(tip)
            row = LinearLayout(context)
            row.setOrientation(LinearLayout.HORIZONTAL)
            row.setPadding(0, _dp(context, 2), 0, _dp(context, 2))
            rail = HorizontalScrollView(context)
            rail.setHorizontalScrollBarEnabled(False)
            rail.addView(row)
            box.addView(rail, _lp(-1, -2))
            picked = TextView(context)
            picked.setText("未选择模板，也可直接手动填写")
            picked.setTextSize(11.0)
            picked.setTextColor(_color(_MUTED))
            picked.setPadding(_dp(context, 2), 0, 0, _dp(context, 2))
            box.addView(picked)
            for template in templates:
                values = list(template.get("values") or [])
                name = str(template.get("label") or "模板")

                def apply(vals=values, label=name):
                    try:
                        for index in range(len(edits)):
                            value = vals[index] if index < len(vals) else ""
                            edits[index].setText(str(value or ""))
                        picked.setText("已填入模板：" + label)
                        picked.setTextColor(_color(_OK))
                    except Exception as error:
                        _log("apply template", error)

                button = TextView(context)
                button.setText(name)
                button.setTextSize(12.0)
                button.setTextColor(_color(_ACCENT))
                button.setGravity(Gravity.CENTER)
                button.setSingleLine(True)
                button.setPadding(_dp(context, 10), 0, _dp(context, 10), 0)
                button.setBackground(_rounded(context, _SOFT, 10))
                button.setClickable(True)
                button.setOnClickListener(_click_class()(apply))
                params = _lp(-2, _dp(context, 34))
                params.setMargins(0, 0, _dp(context, 6), 0)
                button.setLayoutParams(params)
                row.addView(button)
        for label, initial, hint in fields:
            is_path = "路径" in str(label or "")
            name = TextView(context)
            name.setText(str(label))
            name.setTextSize(11.0)
            name.setTextColor(_color(_MUTED))
            name.setPadding(_dp(context, 2), _dp(context, 8), 0, 0)
            box.addView(name)
            edit = EditText(context)
            edit.setText(str(initial or ""))
            edit.setHint(str(hint or ""))
            edit.setSingleLine(not is_path)
            edit.setTextSize(14.0)
            edit.setTextColor(_color(_INK))
            edit.setHintTextColor(_color(_MUTED))
            if is_path:
                edit.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_FLAG_MULTI_LINE)
                edit.setSingleLine(False)
                edit.setMaxLines(4)
                edit.setHorizontallyScrolling(False)
            else:
                edit.setInputType(InputType.TYPE_CLASS_TEXT)
            edit.setBackground(_rounded(context, _SOFT, 9))
            edit.setPadding(_dp(context, 10), _dp(context, 6), _dp(context, 10), _dp(context, 6))
            box.addView(edit, _lp(-1, -2))
            edits.append(edit)

        scroll = ScrollView(context)
        scroll.addView(box)

        def submit(_dialog, _which):
            try:
                values = [str(edit.getText().toString()).strip() for edit in edits]
            except Exception as error:
                _log("form read", error)
                return
            try:
                on_submit(values)
            except BaseException as error:
                _log("form submit", error)

        def neutral(_dialog, _which):
            if on_neutral is None:
                return
            try:
                on_neutral()
            except BaseException as error:
                _log("form neutral", error)

        builder = AlertDialog.Builder(context)
        builder.setTitle(str(title))
        builder.setView(scroll)
        builder.setPositiveButton(str(ok_text), _dialog_click_class()(submit))
        if neutral_text:
            builder.setNeutralButton(str(neutral_text), _dialog_click_class()(neutral))
        builder.setNegativeButton("取消", None)
        builder.show()
    except Exception as error:
        _log("dialog form", error)


# ---------------------------------------------------------------- 图标读写

def _app_context():
    """RPC 入口拿不到 Activity 时，用 Chaquopy 的 Application 上下文。"""
    from com.chaquo.python import Python
    return Python.getPlatform().getApplication()


def _manager(context):
    from android.content import Context
    return context.getSystemService(Context.SHORTCUT_SERVICE)


def _java_items(value):
    """java.util.List -> Python list；Chaquopy 不保证支持 len()/切片，统一用 size()/get()。"""
    items = []
    if value is None:
        return items
    try:
        size = int(value.size())
        for index in range(size):
            items.append(value.get(index))
    except Exception as error:
        _log("java list", error)
    return items


def _jstr(value):
    if value is None:
        return ""
    try:
        return str(value)
    except Exception:
        return ""


def _flag(info, name, default=False):
    try:
        return bool(getattr(info, name)())
    except Exception:
        return default


def _component_text(component):
    text = _jstr(component)
    if "{" in text and text.endswith("}"):
        text = text[text.index("{") + 1:-1]
    if "/" in text:
        text = text.split("/", 1)[1]
    return text.split(".")[-1] or text


def _read_extra(container, key, getter):
    try:
        if container is None:
            return ""
        return _jstr(getattr(container, getter)(key))
    except Exception:
        return ""


def _info_row(info):
    """把 ShortcutInfo 收敛成纯 Python dict；单个字段失败只留空，不影响其它图标。"""
    row = {
        "id": _jstr(info.getId()),
        "label": _jstr(info.getShortLabel()),
        "long_label": _jstr(info.getLongLabel()),
        "enabled": _flag(info, "isEnabled", True),
        "pinned": _flag(info, "isPinned"),
        "dynamic": _flag(info, "isDynamic"),
        "manifest": _flag(info, "isDeclaredInManifest"),
        "immutable": _flag(info, "isImmutable"),
        "module": "",
        "func": "",
        "args": "",
        "component": "",
        "disabled_message": "",
        "ts": 0,
        "rank": 0,
    }
    try:
        row["disabled_message"] = _jstr(info.getDisabledMessage())
    except Exception as error:
        _log("disabled message", error)
    try:
        row["ts"] = int(info.getLastChangedTimestamp())
    except Exception:
        pass
    try:
        row["rank"] = int(info.getRank())
    except Exception:
        pass

    intent = None
    try:
        intent = info.getIntent()
    except Exception as error:
        _log("shortcut intent", error)
    if intent is not None:
        try:
            row["component"] = _component_text(intent.getComponent())
        except Exception as error:
            _log("component", error)
        row["module"] = _read_extra(intent, _MODULE_EXTRA, "getStringExtra")
        row["func"] = _read_extra(intent, _FUNC_EXTRA, "getStringExtra")
        row["args"] = _read_extra(intent, _ARGS_EXTRA, "getStringExtra")

    extras = None
    try:
        extras = info.getExtras()
    except Exception as error:
        _log("shortcut extras", error)
    if extras is not None:
        if not row["module"]:
            row["module"] = _read_extra(extras, _MODULE_EXTRA, "getString")
        if not row["func"]:
            row["func"] = _read_extra(extras, _FUNC_EXTRA, "getString")
        if not row["args"]:
            row["args"] = _read_extra(extras, _ARGS_EXTRA, "getString")

    if not row["label"]:
        row["label"] = row["long_label"] or row["id"]
    return row


def _read_shortcuts(context):
    """读取本 App 的全部动态/固定/系统声明图标；已禁用的 pinned 也会返回。"""
    from java import jclass
    manager = _manager(context)
    if manager is None:
        raise RuntimeError("ShortcutManager 不可用")
    sm_cls = jclass("android.content.pm.ShortcutManager")
    flags = (int(sm_cls.FLAG_MATCH_PINNED) | int(sm_cls.FLAG_MATCH_DYNAMIC)
             | int(sm_cls.FLAG_MATCH_MANIFEST))
    rows = []
    meta_map = _load_icon_meta(context)
    for info in _java_items(manager.getShortcuts(flags)):
        try:
            row = _info_row(info)
        except Exception as error:
            _log("read shortcut", error)
            continue
        if row.get("id"):
            _apply_icon_meta(context, row, meta_map)
            rows.append(row)
    rows.sort(key=lambda item: (not item.get("enabled", True),
                                -int(item.get("ts") or 0),
                                item.get("id") or ""))
    return rows


def _find_shortcut(context, shortcut_id):
    from java import jclass
    manager = _manager(context)
    if manager is None:
        return None
    sm_cls = jclass("android.content.pm.ShortcutManager")
    flags = (int(sm_cls.FLAG_MATCH_PINNED) | int(sm_cls.FLAG_MATCH_DYNAMIC)
             | int(sm_cls.FLAG_MATCH_MANIFEST))
    target = str(shortcut_id or "")
    for info in _java_items(manager.getShortcuts(flags)):
        try:
            if str(info.getId()) == target:
                return info
        except Exception as error:
            _log("find shortcut", error)
    return None


def _type_text(row):
    if row.get("manifest"):
        return "系统声明", _MUTED
    if row.get("pinned"):
        return "固定", _ACCENT
    if row.get("dynamic"):
        return "动态", "#7C3AED"
    return "其它", _MUTED


def _target_text(row):
    module = row.get("module") or ""
    func = row.get("func") or ""
    args = row.get("args") or ""
    if module and func:
        return "%s.%s  %s" % (module, func, args or "{}")
    if module:
        return "打开页面 %s" % module
    if row.get("component"):
        return "内置动作 · %s" % row.get("component")
    return "—"


def _can_edit(row):
    """系统声明（manifest）和 immutable 图标不允许修改/删除。"""
    return not row.get("manifest") and not row.get("immutable")


def _is_action_component(row):
    return (row.get("component") or "") == "ShortcutActionActivity"


def _can_retarget(row):
    """只有动作宿主 / 页面宿主能改点击目标；其它内置动作只能改名。"""
    return _can_edit(row) and (row.get("component") or "") in _TARGET_CLASSES


def _build_target_intent(context, row, module, func, args, label=""):
    """按现有宿主的约定重建 intent：动作宿主带 func，页面宿主带 xime://feature/。"""
    from android.content import Intent
    from java import jclass

    kind = row.get("component") or ""
    class_name = _TARGET_CLASSES.get(kind)
    if class_name is None:
        raise ValueError("该图标不支持修改点击目标")
    intent = Intent(context, jclass(class_name))
    intent.setAction(Intent.ACTION_VIEW)
    if kind == "ShortcutActionActivity":
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_CLEAR_TASK))
    else:
        from android.net import Uri
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.setData(Uri.parse("xime://feature/" + module))
        if label:
            intent.putExtra("python_module_label", label)
    intent.putExtra(_MODULE_EXTRA, module)
    if func:
        intent.putExtra(_FUNC_EXTRA, func)
    if args:
        intent.putExtra(_ARGS_EXTRA, args)
    return intent


def _update_shortcut(context, shortcut_id, label=None, icon_path=None, icon_meta=None):
    """按 id 原地更新标签/图标：intent 原样回填，不传 icon 时保留原图标。"""
    from java import jclass
    from java.util import ArrayList

    manager = _manager(context)
    if manager is None:
        return {"ok": False, "error": "ShortcutManager 不可用"}
    info = _find_shortcut(context, shortcut_id)
    if info is None:
        return {"ok": False, "error": "未找到该图标（可能已被系统移除）"}
    try:
        sid = str(info.getId())
        intent = info.getIntent()
    except Exception as error:
        return {"ok": False, "error": "读取图标失败：%s: %s" % (type(error).__name__, error)}
    if intent is None:
        return {"ok": False, "error": "该图标没有可复用的 intent"}

    text = str(label or "").strip()
    if not text:
        text = _jstr(info.getShortLabel()) or _jstr(info.getLongLabel())
    builder_cls = jclass("android.content.pm.ShortcutInfo$Builder")
    builder = builder_cls(context, sid)
    builder.setIntent(intent)
    builder.setShortLabel(text)
    builder.setLongLabel(text)
    try:
        extras = info.getExtras()
        if extras is not None:
            builder.setExtras(extras)
    except Exception as error:
        _log("copy extras", error)

    icon_note = "keep"
    if icon_path:
        try:
            from android.graphics import BitmapFactory
            from android.graphics.drawable import Icon
            bitmap = BitmapFactory.decodeFile(str(icon_path))
            if bitmap is None:
                return {"ok": False, "error": "图标解码失败：%s" % icon_path}
            builder.setIcon(Icon.createWithBitmap(bitmap))
            icon_note = "custom"
        except Exception as error:
            return {"ok": False, "error": "读取图标文件失败：%s: %s" % (type(error).__name__, error)}

    try:
        payload = builder.build()
        batch = ArrayList()
        batch.add(payload)
        ok = bool(manager.updateShortcuts(batch))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    if ok and icon_path:
        _remember_icon(context, sid, icon_path, icon_meta)
    return {"ok": ok, "id": sid, "label": text, "icon": icon_note}


def _update_shortcut_target(context, shortcut_id, module, func="", args="{}", label=None):
    """原地改点击目标：重建 intent 后 updateShortcuts，桌面位置与图标不变。"""
    from java import jclass
    from java.util import ArrayList

    manager = _manager(context)
    if manager is None:
        return {"ok": False, "error": "ShortcutManager 不可用"}
    info = _find_shortcut(context, shortcut_id)
    if info is None:
        return {"ok": False, "error": "未找到该图标（可能已被系统移除）"}
    try:
        sid = str(info.getId())
        intent = info.getIntent()
    except Exception as error:
        return {"ok": False, "error": "读取图标失败：%s: %s" % (type(error).__name__, error)}
    if intent is None:
        return {"ok": False, "error": "该图标没有可改的 intent"}

    component = ""
    try:
        component = _component_text(intent.getComponent())
    except Exception as error:
        _log("target component", error)
    text = str(label or "").strip() or _jstr(info.getShortLabel()) or _jstr(info.getLongLabel())
    module = str(module or "").strip()
    func = str(func or "").strip()
    args = str(args or "").strip() or "{}"
    if not module:
        return {"ok": False, "error": "模块不能为空"}
    if component == "ShortcutActionActivity" and not func:
        return {"ok": False, "error": "动作图标的函数不能为空"}
    try:
        target = _build_target_intent(context, {"component": component},
                                      module, func, args, text)
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}

    builder_cls = jclass("android.content.pm.ShortcutInfo$Builder")
    builder = builder_cls(context, sid)
    builder.setIntent(target)
    builder.setShortLabel(text)
    builder.setLongLabel(text)
    try:
        extras = info.getExtras()
        if extras is not None:
            builder.setExtras(extras)
    except Exception as error:
        _log("copy extras", error)
    try:
        batch = ArrayList()
        batch.add(builder.build())
        ok = bool(manager.updateShortcuts(batch))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    return {"ok": ok, "id": sid, "label": text, "module": module,
            "func": func, "args": args, "component": component}


def _disable_shortcut(context, shortcut_id, reason="已从图标管理删除"):
    """删除：disableShortcuts 会让桌面图标立即消失；动态图标顺带移除。"""
    from java.util import ArrayList

    manager = _manager(context)
    if manager is None:
        return {"ok": False, "error": "ShortcutManager 不可用"}
    sid = str(shortcut_id or "")
    batch = ArrayList()
    batch.add(sid)
    try:
        manager.disableShortcuts(batch, str(reason or "已删除"))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    removed = []
    for name in ("removeDynamicShortcuts", "removeLongLivedShortcuts"):
        try:
            getattr(manager, name)(batch)
            removed.append(name)
        except Exception as error:
            _log(name, error)
    return {"ok": True, "id": sid, "reason": str(reason or "已删除"), "removed": removed}


def _enable_shortcut(context, shortcut_id):
    from java.util import ArrayList

    manager = _manager(context)
    if manager is None:
        return {"ok": False, "error": "ShortcutManager 不可用"}
    sid = str(shortcut_id or "")
    batch = ArrayList()
    batch.add(sid)
    try:
        manager.enableShortcuts(batch)
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    return {"ok": True, "id": sid}


def _action_shortcut_id(module, func, args):
    """与 RpcUiController.createActionShortcut 相同的确定性 id 派生算法。"""
    digest = hashlib.sha256(("%s|%s|%s" % (module, func, args)).encode("utf-8")).digest()
    return "xime_action_" + "".join("%02x" % b for b in bytearray(digest[:4]))


def _create_shortcut(label, module, func, args, icon_path=None, icon_text=None,
                     icon_meta=None):
    """新建：复用 RpcUiController.createActionShortcut（需要前台 Activity 才能固定）。"""
    from java import jclass
    controller = jclass("com.kingzcheung.xime.util.RpcUiController")
    raw = controller.createActionShortcut(
        str(label or "").strip() or "快捷动作",
        None if not icon_path else str(icon_path),
        str(module or "").strip(),
        str(func or "").strip(),
        str(args or "{}").strip() or "{}",
        None if not icon_text else str(icon_text))
    text = _jstr(raw)
    try:
        payload = json.loads(text)
    except Exception:
        return {"ok": False, "error": text or "empty result"}
    if not isinstance(payload, dict):
        return {"ok": False, "error": "unexpected result: " + text[:200]}
    if payload.get("ok") and payload.get("id") and icon_path:
        try:
            _remember_icon(_app_context(), payload.get("id"), icon_path, icon_meta)
        except Exception as error:
            _log("remember created icon", error)
    return payload


def _copy_args(row):
    """取动作图标的参数字典；不是 JSON 对象时返回 None（那种图标没法再衍生一个 id）。"""
    try:
        payload = json.loads(str(row.get("args") or "").strip() or "{}")
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _resource_icon_png(context, resource_path):
    """把 APK 内置 drawable（如空调矢量图）栅格化成私有 PNG，供复制图标复用。"""
    try:
        from android.graphics import Bitmap, Canvas
        name = str(resource_path or "").split("/")[-1].split(".")[0]
        if not name:
            return ""
        resources = context.getResources()
        ident = resources.getIdentifier(name, "drawable", str(context.getPackageName()))
        if ident <= 0:
            return ""
        drawable = resources.getDrawable(ident, None)
        size = 192
        bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
        drawable.setBounds(0, 0, size, size)
        drawable.draw(Canvas(bitmap))
        return _save_bitmap_png(context, bitmap, "copy")
    except Exception as error:
        _log("resource icon png", error)
        return ""


def _icon_text_of(row):
    """复制用的图标文字：先看记住的 icon_text，再从标签里抠数字（制热17℃ -> 17）。"""
    text = str(row.get("icon_text") or "").strip()
    if text:
        return text
    label = str(row.get("label") or "").strip()
    digits = re.findall(r"\d+", label)
    if digits:
        return digits[0]
    return label[:2]


def _icon_palette(row):
    """复制用的配色：模块自己的 shortcut_templates 里有同款就用它（约定式依赖注入）。

    先按完整参数匹配；没有同温度的模板时退一步只按动作（heat/cool/off）匹配，
    这样制热17 也能拿到制热该有的红色，而不是回退成默认深灰。
    """
    module = str(row.get("module") or "").strip()
    if not module:
        return "", ""
    args = _copy_args(row) or {}
    action = str(args.get("action") or "")
    try:
        provider = getattr(importlib.import_module(module), "shortcut_templates", None)
        loose = ("", "")
        for item in (provider() or []):
            wanted = dict(item.get("args") or {})
            bg = str(item.get("bg") or "")
            fg = str(item.get("fg") or "")
            if all(str(args.get(key)) == str(value) for key, value in wanted.items()):
                return bg, fg
            if action and str(wanted.get("action") or "") == action and not loose[0]:
                loose = (bg, fg)
        return loose
    except Exception as error:
        _log("icon palette", error)
    return "", ""


def _inferred_path_plausible(row, path):
    """历史兜底猜的文件带数字时，要求数字对得上这个图标（heat27_red.png 不能配给制热17）。"""
    stem = os.path.splitext(os.path.basename(str(path or "")))[0]
    numbers = re.findall(r"\d+", stem)
    if not numbers:
        return True
    haystack = "%s %s" % (row.get("label") or "", row.get("args") or "")
    return all(number in haystack for number in numbers)


def _copy_icon_path(context, row):
    """复制图标时让新图标和原图标长得一样。

    顺序：记住的图标文件 -> 内置矢量 -> 历史兜底猜的文件 -> 按标签重画。历史兜底只按
    参数模糊匹配，制热17 会命中 heat27_red.png，所以先用数字核对，对不上就重画一张 17。
    """
    path = str(row.get("icon_path") or "").strip()
    if path.startswith("res/drawable/"):
        return _resource_icon_png(context, path)
    if str(row.get("icon_kind") or "") == "inferred":
        if path and os.path.isfile(path) and _inferred_path_plausible(row, path):
            return path
        path = ""
    if path and os.path.isfile(path):
        return path
    text = _icon_text_of(row)
    bg, fg = _icon_palette(row)
    try:
        made = _generate_icon_png(context, text, bg or _ICON_BG_DEFAULT, fg or _ICON_FG_DEFAULT)
        if made:
            return made
    except Exception as error:
        _log("copy icon path", error)
    return ""


def _page_shortcut_id(module):
    """页面图标的复制 id：同一模块可以有多个，用时间戳错开。"""
    digest = hashlib.sha256(("%s|%d" % (module, int(time.time() * 1000))).encode("utf-8")).digest()
    return "xime_page_" + "".join("%02x" % b for b in bytearray(digest[:4]))


def _pin_page_shortcut(context, label, module, icon_path=""):
    """固定一个“打开页面”图标（FeedbackActivity + xime://feature/<module>）。

    RpcUiController.createActionShortcut 只造动作图标，所以页面图标的复制这里自己做；
    requestPinShortcut 会弹系统确认框，和“新建”图标的行为一致。
    """
    from java import jclass
    from java.util import ArrayList

    manager = _manager(context)
    if manager is None:
        return {"ok": False, "error": "ShortcutManager 不可用"}
    try:
        if not bool(manager.isRequestPinShortcutSupported()):
            return {"ok": False, "error": "当前桌面不支持固定图标"}
    except Exception as error:
        _log("pin supported", error)
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    text = str(label or "").strip() or str(module)
    path = str(icon_path or "").strip()
    if not path:
        try:
            path = _generate_icon_png(context, text[:2])
        except Exception as error:
            _log("pin page icon", error)
            path = ""
    try:
        from android.graphics import BitmapFactory
        from android.graphics.drawable import Icon
        bitmap = BitmapFactory.decodeFile(path) if path else None
        if bitmap is None:
            return {"ok": False, "error": "图标解码失败：%s" % path}
        sid = _page_shortcut_id(module)
        target = _build_target_intent(context, {"component": "FeedbackActivity"},
                                      module, "", "{}", text)
        builder_cls = jclass("android.content.pm.ShortcutInfo$Builder")
        builder = builder_cls(context, sid)
        builder.setShortLabel(text)
        builder.setLongLabel(text)
        builder.setIcon(Icon.createWithBitmap(bitmap))
        builder.setIntent(target)
        shortcut = builder.build()
        batch = ArrayList()
        batch.add(shortcut)
        try:
            manager.updateShortcuts(batch)
        except Exception as error:
            _log("update page copy", error)
        requested = bool(manager.requestPinShortcut(shortcut, None))
    except Exception as error:
        return {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
    _remember_icon(context, sid, path, {"kind": "copy", "text": text})
    return {"ok": requested, "requested": requested, "id": sid, "label": text,
            "module": module, "component": "FeedbackActivity", "need_confirm": True}


def _duplicate_shortcut(context, row):
    """复制图标：同标签同目标，另起一个 id 再请求固定到桌面（即“生成第二个”）。

    动作图标的 id 由 module|func|args 派生，所以往 args 里加一个 _copy 序号区分；
    动作函数只读自己认识的字段，多一个 _copy 不影响执行。页面图标则另起 xime_page_* id。
    """
    module = str(row.get("module") or "").strip()
    label = str(row.get("label") or "").strip() or str(row.get("id") or "")
    func = str(row.get("func") or "").strip()
    kind = str(row.get("component") or "")
    if not module:
        return {"ok": False, "error": "该图标没有可复制的 Python 模块"}
    icon_path = _copy_icon_path(context, row)
    if kind != "ShortcutActionActivity":
        return _pin_page_shortcut(context, label, module, icon_path)
    if not func:
        return {"ok": False, "error": "动作图标缺少函数名，无法复制"}
    args = _copy_args(row)
    if args is None:
        return {"ok": False, "error": "参数不是 JSON 对象，暂不支持复制"}
    seq = 0
    try:
        for item in _read_shortcuts(context):
            if str(item.get("module") or "") != module or str(item.get("func") or "") != func:
                continue
            same = _copy_args(item) or {}
            try:
                seq = max(seq, int(same.get("_copy") or 0))
            except Exception:
                continue
    except Exception as error:
        _log("copy sequence", error)
    args["_copy"] = seq + 1
    args_text = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    icon_text = str(row.get("icon_text") or "").strip() or label
    payload = _create_shortcut(label, module, func, args_text, icon_path, icon_text,
                               {"kind": "copy", "text": icon_text})
    if isinstance(payload, dict):
        payload["copy_of"] = str(row.get("id") or "")
        payload["args"] = args_text
    return payload


# 模块改名（feature_xxx -> xxx_ui）：桌面上已固定的图标与输入法菜单项里存的是旧名字。
# feature_admin 是 DPM 的后端 RPC 模块，改名为 feature_dpm；原界面 feature_dpm 改名为 dpm_ui。
_MODULE_ALIASES = {
    "feature_midea": "midea_ui",
    "feature_rtc": "rtc_ui",
    "feature_qrscan": "qrscan_ui",
    "feature_filebrowser": "filebrowser_ui",
    "feature_notification": "notification_ui",
    "feature_task_ui": "task_ui",
    "feature_dpm": "dpm_ui",
    "feature_ble": "ble_ui",
    "feature_admin": "feature_dpm",
}


def _mapped_module(name):
    """旧模块名换成新名字；不是旧名字的返回空串。"""
    return _MODULE_ALIASES.get(str(name or "").strip(), "")


def _migrate_shortcut_modules(context):
    """把桌面上旧模块名的图标原地改到新模块：桌面位置、图标都不变。"""
    migrated, failed = [], []
    for row in _read_shortcuts(context):
        old = str(row.get("module") or "").strip()
        new = _mapped_module(old)
        if not new:
            continue
        sid = str(row.get("id") or "")
        try:
            payload = _update_shortcut_target(context, sid, new, row.get("func") or "",
                                              row.get("args") or "{}", row.get("label") or "")
        except BaseException as exc:
            payload = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        if isinstance(payload, dict) and payload.get("ok"):
            migrated.append({"id": sid, "from": old, "to": new})
        else:
            failed.append({"id": sid, "from": old,
                           "error": (payload or {}).get("error") if isinstance(payload, dict) else payload})
    return {"ok": not failed, "migrated": migrated, "failed": failed}


def _migrate_menu_modules():
    """把输入法菜单项里存着的旧模块名换成新名字（配置持久化在 RpcUiController）。"""
    items = _read_menu_items()
    changed = []
    for item in items:
        if not isinstance(item, dict):
            continue
        old = str(item.get("module") or "").strip()
        new = _mapped_module(old)
        if not new:
            continue
        item["module"] = new
        changed.append({"label": item.get("label"), "from": old, "to": new})
    if not changed:
        return {"ok": True, "updated": 0, "items": []}
    result = _write_menu_items(items)
    result["updated"] = len(changed)
    result["items"] = changed
    return result


def _migrate_modules_quietly():
    """后台跑一次模块名迁移；任何异常只记日志，不影响页面和主流程。"""
    context = _app_context()
    if context is None:
        return
    for name, fn in (("shortcuts", lambda: _migrate_shortcut_modules(context)),
                     ("menu", _migrate_menu_modules)):
        try:
            payload = fn()
            if payload.get("ok") is False:
                _log("migrate %s" % name, payload.get("error"))
        except BaseException as error:
            _log("migrate %s" % name, error)


# ---------------------------------------------------------------- 新建模板

# 通用动作模板放这里；业务能力（如空调不同温度）由对应模块通过 shortcut_templates() 注入。
_BUILTIN_TEMPLATES = (
    {"key": "time", "label": "报时", "icon_text": "时",
     "module": "feature_shortcut", "func": "show_time_action", "args": {}},
    {"key": "screen-off", "label": "关屏", "icon_text": "屏",
     "module": "feature_shortcut", "func": "run_screen_off_action", "args": {}},
)
_TEMPLATE_MODULES = ("midea_ui", "feature_shortcut")


def _provider_templates():
    """发现功能模块通过 shortcut_templates() 声明的桌面图标模板。

    约定式依赖注入：模块自己决定模板名称/参数（例如空调模块提供关机与不同温度），
    图标管理只负责收集、去重和展示；模块缺失、抛异常或格式不对都只跳过，不影响新建页。
    """
    items = []
    names = list(_TEMPLATE_MODULES)
    try:
        for name, module in list(sys.modules.items()):
            if name not in names and callable(getattr(module, "shortcut_templates", None)):
                names.append(name)
    except Exception as error:
        _log("template modules", error)
    for name in names:
        try:
            module = sys.modules.get(name)
            if module is None:
                import importlib
                module = importlib.import_module(name)
            provider = getattr(module, "shortcut_templates", None)
            if not callable(provider):
                continue
            for item in provider() or []:
                if isinstance(item, dict):
                    entry = dict(item)
                    entry.setdefault("source", name)
                    items.append(entry)
        except Exception as error:
            _log("load template provider " + str(name), error)
    return items


def _create_templates():
    """把内置模板与插件模板归一化成新建弹窗可填的 6 个字段值。"""
    templates = []
    seen = set()
    raw_items = _provider_templates()
    raw_items.extend(_BUILTIN_TEMPLATES)
    for item in raw_items:
        try:
            module = str(item.get("module") or "").strip()
            func = str(item.get("func") or "").strip()
            if not module or not func:
                continue
            args = item.get("args")
            if isinstance(args, (dict, list)):
                args_text = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
            else:
                args_text = str(args or "{}").strip() or "{}"
            json.loads(args_text)
            label = str(item.get("label") or "").strip() or module
            icon_text = str(item.get("icon_text") or item.get("icon") or "").strip()
            bg = str(item.get("bg") or _ICON_BG_DEFAULT).strip() or _ICON_BG_DEFAULT
            fg = str(item.get("fg") or _ICON_FG_DEFAULT).strip() or _ICON_FG_DEFAULT
            key = str(item.get("key") or "") or ("%s|%s|%s" % (module, func, args_text))
            if key in seen:
                continue
            seen.add(key)
            templates.append({
                "key": key,
                "label": label,
                "values": [label, icon_text, bg, fg, module, func, args_text, ""],
            })
        except Exception as error:
            _log("normalize template", error)
    return templates


# ---------------------------------------------------------------- 输入法菜单项

_MENU_TARGET = "ime.menu.items"
_MENU_ACTIONS = ("clipboard", "quicksend", "schema", "emoji",
                 "settings", "customize", "reload")


def _read_menu_items():
    """读取 ime.menu.items 当前配置（经 RpcUiController.uiList 取持久化生效值）。"""
    from java import jclass
    raw = _jstr(jclass("com.kingzcheung.xime.util.RpcUiController").uiList())
    if not raw:
        raise RuntimeError("uiList 返回为空")
    data = json.loads(raw)
    if not isinstance(data, dict) or not data.get("ok"):
        raise RuntimeError("uiList 失败：%s" % raw[:160])
    node = (data.get("targets") or {}).get(_MENU_TARGET)
    if not isinstance(node, dict):
        return []
    text = node.get("json") or "[]"
    items = json.loads(text) if isinstance(text, str) else text
    if not isinstance(items, list):
        return []
    return [dict(item) for item in items if isinstance(item, dict)]


def _write_menu_items(items):
    """把完整菜单项列表写回 ime.menu.items（RpcUiController.uiSet 持久化）。"""
    from java import jclass
    payload = json.dumps(items, ensure_ascii=False)
    raw = _jstr(jclass("com.kingzcheung.xime.util.RpcUiController").uiSet(
        _MENU_TARGET, "json", payload))
    try:
        data = json.loads(raw)
    except Exception:
        return {"ok": False, "error": raw[:160] or "uiSet 返回为空"}
    if not isinstance(data, dict) or not data.get("ok"):
        return {"ok": False, "error": str((data or {}).get("error") or raw[:160])
                if isinstance(data, dict) else raw[:160]}
    return {"ok": True, "count": len(items), "persisted": data.get("persisted")}


def _menu_target_text(item):
    module = str(item.get("module") or "").strip()
    action = str(item.get("action") or "").strip()
    if module:
        return "打开页面 %s" % module
    if action.startswith("python:"):
        return "打开页面 %s" % action[len("python:"):].strip()
    if action:
        return "内置动作 %s" % action
    return "未设置目标（回退到反馈页）"


def _menu_order(value, default=45.0):
    try:
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return default
        return int(number) if number == int(number) else number
    except Exception:
        return default


# ---------------------------------------------------------------- 页面

class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self.rows = []
        self.filter = "all"
        self.query = ""
        self.detail_id = None
        self.detail_row = {}
        self.op_text = ""
        self._detail_token = 0
        self.menu_mode = False
        self.menu_items = []
        self.menu_error = None
        self.menu_box = None
        self.menu_status = None
        self.main_bar = None
        self.main_divider = None
        self.main_tools = None
        self._back_dispatcher = None
        self._back_callback = None
        self._build()
        self.reload()

    # ---------------- 基础控件
    def _text(self, text, size, color, bold=False, mono=False):
        from android.widget import TextView
        view = TextView(self.context)
        view.setText(str(text))
        view.setTextSize(float(size))
        view.setTextColor(_color(color))
        if bold:
            try:
                view.setTypeface(None, 1)
            except Exception as error:
                _log("typeface", error)
        if mono:
            try:
                from android.graphics import Typeface
                view.setTypeface(Typeface.MONOSPACE)
            except Exception as error:
                _log("mono typeface", error)
        return view

    def _button(self, text, on_click, fill=_SOFT, fg=_INK, size=13, height=36, radius=10):
        from android.view import Gravity
        view = self._text(text, size, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, radius))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        view.setLayoutParams(_lp(0, _dp(self.context, height), 1.0))
        return view

    def _card(self):
        from android.widget import LinearLayout
        card = LinearLayout(self.context)
        card.setOrientation(LinearLayout.VERTICAL)
        card.setBackground(_rounded(self.context, _BAR_BG, 14))
        card.setPadding(_dp(self.context, 12), _dp(self.context, 9),
                        _dp(self.context, 12), _dp(self.context, 10))
        params = _lp(-1, -2)
        params.setMargins(0, _dp(self.context, 8), 0, 0)
        card.setLayoutParams(params)
        return card

    def _row(self, top=4):
        from android.view import Gravity
        from android.widget import LinearLayout
        row = LinearLayout(self.context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        row.setGravity(Gravity.CENTER_VERTICAL)
        params = _lp(-1, -2)
        params.setMargins(0, _dp(self.context, top), 0, 0)
        row.setLayoutParams(params)
        return row

    def _spacer(self, view):
        view.setLayoutParams(_lp(0, -2, 1.0))
        return view

    def _section(self, title, hint=None):
        card = self._card()
        card.addView(self._text(title, 14, _INK, True))
        if hint:
            view = self._text(hint, 11, _MUTED)
            view.setPadding(0, _dp(self.context, 2), 0, 0)
            card.addView(view)
        return card

    def _field_row(self, label, value):
        from android.widget import LinearLayout
        row = LinearLayout(self.context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        params = _lp(-1, -2)
        params.setMargins(0, _dp(self.context, 3), 0, 0)
        row.setLayoutParams(params)
        name = self._text(label, 11, _MUTED)
        name.setLayoutParams(_lp(_dp(self.context, 84), -2))
        row.addView(name)
        text = self._text(value, 12, _INK)
        text.setTextIsSelectable(True)
        text.setLayoutParams(_lp(0, -2, 1.0))
        row.addView(text)
        return row

    def _edit_box(self, card, label, value, multiline=False, hint=""):
        """详情页内联编辑框：单行用于模块/函数，多行等宽用于 python_args JSON。"""
        from android.text import InputType
        from android.view import Gravity
        from android.widget import EditText

        name = self._text(label, 11, _MUTED)
        name.setPadding(0, _dp(self.context, 7), 0, 0)
        card.addView(name)

        edit = EditText(self.context)
        edit.setText(str(value or ""))
        edit.setHint(str(hint or ""))
        edit.setTextSize(13.0 if not multiline else 12.0)
        edit.setTextColor(_color(_INK))
        edit.setHintTextColor(_color(_MUTED))
        edit.setBackground(_rounded(self.context, _SOFT, 9))
        edit.setPadding(_dp(self.context, 10), _dp(self.context, 5),
                        _dp(self.context, 10), _dp(self.context, 5))
        if multiline:
            try:
                from android.graphics import Typeface
                edit.setSingleLine(False)
                edit.setMinLines(3)
                edit.setGravity(int(Gravity.TOP) | int(Gravity.START))
                edit.setInputType(int(InputType.TYPE_CLASS_TEXT)
                                  | int(InputType.TYPE_TEXT_FLAG_MULTI_LINE))
                edit.setHorizontallyScrolling(False)
                edit.setTypeface(Typeface.MONOSPACE)
            except Exception as error:
                _log("multiline box", error)
        else:
            edit.setSingleLine(True)
            edit.setInputType(int(InputType.TYPE_CLASS_TEXT))
        card.addView(edit, _lp(-1, -2))
        return edit

    def _chip(self, text, color=_MUTED):
        view = self._text(text, 10, color, True)
        view.setBackground(_rounded(self.context, _SOFT, 6))
        view.setPadding(_dp(self.context, 5), _dp(self.context, 2),
                        _dp(self.context, 5), _dp(self.context, 2))
        return view

    def _mono_block(self, text, color=_INK):
        view = self._text(text, 11, color, mono=True)
        view.setTextIsSelectable(True)
        view.setBackground(_rounded(self.context, _SOFT, 8))
        view.setPadding(_dp(self.context, 8), _dp(self.context, 6),
                        _dp(self.context, 8), _dp(self.context, 6))
        params = _lp(-1, -2)
        params.setMargins(0, _dp(self.context, 4), 0, 0)
        view.setLayoutParams(params)
        return view

    # ---------------- 一级页骨架
    def _build(self):
        from android.view import Gravity, View, ViewGroup
        from android.widget import EditText, LinearLayout, ScrollView

        context = self.context
        root = LinearLayout(context)
        root.setOrientation(LinearLayout.VERTICAL)
        root.setBackgroundColor(_color(_PAGE_BG))
        root.setLayoutParams(ViewGroup.LayoutParams(-1, -1))
        self.root = root

        # 通用顶部规范：一级页信息栏顶到最顶部（占系统状态栏位置），不放按钮；
        # 第二行搜索+按钮、第三行筛选，之后才是内容。二级页才需要状态栏 inset 让返回键。
        bar = LinearLayout(context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setGravity(16)
        bar.setBackgroundColor(_color(_BAR_BG))
        bar.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        root.addView(bar, _lp(-1, _dp(context, 48)))

        title = self._text("图标管理", 17, _INK, True)
        title.setGravity(17)
        title.setSingleLine(True)
        bar.addView(title)

        self.chip_summary = self._text("加载中…", 11, _MUTED)
        self.chip_summary.setGravity(17)
        self.chip_summary.setSingleLine(True)
        self.chip_summary.setEllipsize(_ellipsize_end())
        self.chip_summary.setPadding(_dp(context, 8), 0, 0, 0)
        bar.addView(self._spacer(self.chip_summary))
        self.main_bar = bar

        divider = View(context)
        divider.setBackgroundColor(_color(_LINE))
        root.addView(divider, _lp(-1, 1))
        self.main_divider = divider

        tools = LinearLayout(context)
        tools.setOrientation(LinearLayout.VERTICAL)
        tools.setBackgroundColor(_color(_BAR_BG))
        tools.setPadding(_dp(context, 10), _dp(context, 6),
                         _dp(context, 10), _dp(context, 6))
        root.addView(tools, _lp(-1, -2))
        self.main_tools = tools

        search_row = LinearLayout(context)
        search_row.setOrientation(LinearLayout.HORIZONTAL)
        search_row.setGravity(Gravity.CENTER_VERTICAL)
        tools.addView(search_row, _lp(-1, -2))

        self.search = EditText(context)
        self.search.setHint("搜索 标签 / id / 模块 / 函数")
        self.search.setTextSize(13.0)
        self.search.setTextColor(_color(_INK))
        self.search.setHintTextColor(_color(_MUTED))
        self.search.setSingleLine(True)
        self.search.setBackground(_rounded(context, _SOFT, 9))
        self.search.setPadding(_dp(context, 10), _dp(context, 4),
                               _dp(context, 10), _dp(context, 4))
        self.search.addTextChangedListener(_watcher_class()(self._on_query))
        search_row.addView(self.search, _lp(0, _dp(context, 38), 1.0))

        self.btn_create = self._text("新建", 13, _ACCENT, True)
        self.btn_create.setGravity(17)
        self.btn_create.setBackground(_rounded(context, _SOFT, 9))
        self.btn_create.setOnClickListener(_click_class()(self.open_create))
        self.btn_create.setClickable(True)
        create_params = _lp(_dp(context, 50), _dp(context, 38))
        create_params.setMargins(_dp(context, 6), 0, 0, 0)
        search_row.addView(self.btn_create, create_params)

        self.btn_refresh = self._text("刷新", 13, _ACCENT, True)
        self.btn_refresh.setGravity(17)
        self.btn_refresh.setBackground(_rounded(context, _SOFT, 9))
        self.btn_refresh.setOnClickListener(_click_class()(self.reload))
        self.btn_refresh.setClickable(True)
        refresh_params = _lp(_dp(context, 50), _dp(context, 38))
        refresh_params.setMargins(_dp(context, 6), 0, 0, 0)
        search_row.addView(self.btn_refresh, refresh_params)

        self.btn_menu = self._text("菜单项", 12, _ACCENT, True)
        self.btn_menu.setGravity(17)
        self.btn_menu.setBackground(_rounded(context, _SOFT, 9))
        self.btn_menu.setOnClickListener(_click_class()(self.open_menu))
        self.btn_menu.setClickable(True)
        menu_params = _lp(_dp(context, 54), _dp(context, 38))
        menu_params.setMargins(_dp(context, 6), 0, 0, 0)
        search_row.addView(self.btn_menu, menu_params)

        filters = self._row(6)
        tools.addView(filters)
        self.filter_buttons = {}
        for key, label in _FILTERS:
            button = self._button(label, lambda k=key: self.set_filter(k),
                                  size=12, height=32)
            self.filter_buttons[key] = button
            filters.addView(button)

        self.list_scroll = ScrollView(context)
        self.list_scroll.setBackgroundColor(_color(_PAGE_BG))
        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 12))
        self.list_scroll.addView(box, _lp(-1, -2))
        self.list_box = box

        container = LinearLayout(context)
        container.setOrientation(LinearLayout.VERTICAL)
        container.addView(self.list_scroll, _lp(-1, 0, 1.0))
        root.addView(container, _lp(-1, 0, 1.0))
        self.container = container

        self.status = self._text("", 11, _MUTED)
        self.status.setBackgroundColor(_color(_BAR_BG))
        self.status.setPadding(_dp(context, 12), _dp(context, 5),
                               _dp(context, 12), _dp(context, 5))
        root.addView(self.status, _lp(-1, -2))

        self._install_back()

    def _set_main_chrome(self, visible):
        """顶部信息栏 + 搜索筛选 + 列表状态条只在列表页显示；二级页隐藏，内容顶格展示。"""
        for view in (self.main_bar, self.main_divider, self.main_tools, self.status):
            try:
                if view is not None:
                    view.setVisibility(0 if visible else 8)
            except Exception as error:
                _log("toggle main chrome", error)

    # ---------------- 返回 / 关闭
    def _install_back(self):
        try:
            listener = _key_class()(self._on_key)
            self.root.setFocusable(True)
            self.root.setFocusableInTouchMode(True)
            self.root.setOnKeyListener(listener)
            self.root.requestFocus()
            self.search.setOnKeyListener(listener)
        except Exception as error:
            _log("install back handler", error)
        try:
            from android.os import Build
            if int(Build.VERSION.SDK_INT) >= 33:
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

                proxy = BackInvokedProxy(self.handle_back)
                dispatcher = self.context.getOnBackInvokedDispatcher()
                dispatcher.registerOnBackInvokedCallback(
                    int(dispatcher_cls.PRIORITY_DEFAULT), proxy)
                self._back_dispatcher = dispatcher
                self._back_callback = proxy
        except Exception as error:
            _log("install back invoked", error)

    def _on_key(self, _view, key_code, event):
        try:
            if int(key_code) != 4:
                return False
            if self.detail_id:
                if int(event.getAction()) == 0:
                    self.close_detail()
                return True
            if self.menu_mode:
                if int(event.getAction()) == 0:
                    self.close_menu()
                return True
        except Exception as error:
            _log("key handler", error)
        return False

    def handle_back(self):
        if self.detail_id:
            self.close_detail()
            return
        if self.menu_mode:
            self.close_menu()
            return
        try:
            self.context.finish()
        except Exception as error:
            _log("finish", error)

    # ---------------- 数据加载
    def reload(self):
        if self._closed:
            return
        self._set_status("加载中…", _MUTED)

        def worker():
            rows, error = [], None
            try:
                rows = _read_shortcuts(self.context)
            except BaseException as exc:
                error = "%s: %s" % (type(exc).__name__, exc)

            def apply():
                if self._closed:
                    return
                if error:
                    self.chip_summary.setText("读取失败")
                    self._set_status("读取失败：" + error[:160], _BAD)
                    return
                self.rows = rows
                if self.detail_id:
                    found = [item for item in rows if item.get("id") == self.detail_id]
                    if found:
                        self.detail_row = found[0]
                        self.render_detail()
                    else:
                        self.close_detail()
                elif not self.menu_mode:
                    self.render_list()

            _post(apply)

        threading.Thread(target=worker, name="shortcut-reload", daemon=True).start()

    def _set_status(self, text, color=_MUTED):
        def apply():
            try:
                self.status.setText(str(text))
                self.status.setTextColor(_color(color))
            except Exception as error:
                _log("status", error)

        _post(apply)

    def _on_query(self):
        try:
            self.query = str(self.search.getText()).strip().lower()
        except Exception:
            self.query = ""
        self.render_list()

    def set_filter(self, key):
        self.filter = key
        self.render_list()

    def _match(self, row):
        if self.filter == "pinned" and not row.get("pinned"):
            return False
        if self.filter == "dynamic" and not row.get("dynamic"):
            return False
        if self.filter == "disabled" and row.get("enabled"):
            return False
        if self.filter == "manifest" and not row.get("manifest"):
            return False
        if not self.query:
            return True
        haystack = " ".join([
            row.get("id") or "", row.get("label") or "",
            row.get("module") or "", row.get("func") or "",
            row.get("args") or "", row.get("component") or "",
        ]).lower()
        return self.query in haystack

    # ---------------- 一级页渲染
    def render_list(self):
        if self._closed or self.detail_id:
            return
        try:
            box = self.list_box
            box.removeAllViews()
            rows = [item for item in self.rows if self._match(item)]
            total = len(self.rows)
            pinned = sum(1 for item in self.rows if item.get("pinned"))
            disabled = sum(1 for item in self.rows if not item.get("enabled", True))
            self.chip_summary.setText("%d 个图标 · 固定 %d · 禁用 %d" % (total, pinned, disabled))
            self._refresh_filter_style()
            if not rows:
                hint = self._text("没有匹配的图标", 13, _MUTED)
                hint.setGravity(17)
                hint.setPadding(0, _dp(self.context, 28), 0, 0)
                box.addView(hint)
                self._set_status("共 %d 个图标，当前筛选 0 个" % total, _MUTED)
                return
            for row in rows:
                box.addView(self._shortcut_card(row))
            self._set_status("共 %d 个图标，显示 %d 个 · 点卡片看详情，长按直接删除"
                             % (total, len(rows)), _MUTED)
        except Exception as error:
            _log("render list", error)

    def _refresh_filter_style(self):
        for key, button in self.filter_buttons.items():
            try:
                if key == self.filter:
                    button.setBackground(_rounded(self.context, _ACCENT, 10))
                    button.setTextColor(_color("#FFFFFF"))
                else:
                    button.setBackground(_rounded(self.context, _SOFT, 10))
                    button.setTextColor(_color(_INK))
            except Exception as error:
                _log("filter style", error)

    def _shortcut_card(self, row):
        from android.view import Gravity
        from android.widget import LinearLayout

        context = self.context
        card = LinearLayout(context)
        card.setOrientation(LinearLayout.VERTICAL)
        card.setBackground(_rounded(context, _BAR_BG, 14))
        card.setPadding(_dp(context, 12), _dp(context, 9),
                        _dp(context, 12), _dp(context, 10))
        params = _lp(-1, -2)
        params.setMargins(0, _dp(context, 8), 0, 0)
        card.setLayoutParams(params)
        card.setClickable(True)
        card.setOnClickListener(_click_class()(lambda: self.open_detail(row)))
        card.setOnLongClickListener(_long_click_class()(lambda: self._long_press(row)))

        head = LinearLayout(context)
        head.setOrientation(LinearLayout.HORIZONTAL)
        head.setGravity(Gravity.CENTER_VERTICAL)
        card.addView(head)

        name = self._text(row.get("label") or row.get("id"), 15, _INK, True)
        name.setSingleLine(True)
        name.setEllipsize(_ellipsize_end())
        head.addView(self._spacer(name))

        type_text, type_color = _type_text(row)
        head.addView(self._chip(type_text, type_color))
        if row.get("manifest"):
            head.addView(self._chip("只读", _MUTED))
        if row.get("enabled"):
            head.addView(self._chip("启用", _OK))
        else:
            head.addView(self._chip("已禁用", _BAD))

        arrow = self._text("›", 18, _MUTED)
        arrow.setPadding(_dp(context, 6), 0, 0, 0)
        head.addView(arrow)

        sid = self._text(row.get("id") or "", 10.5, _MUTED, mono=True)
        sid.setSingleLine(True)
        sid.setEllipsize(_ellipsize_end())
        sid.setPadding(0, _dp(context, 3), 0, 0)
        card.addView(sid)

        target = self._text(_target_text(row), 11, _INK)
        target.setSingleLine(True)
        target.setEllipsize(_ellipsize_end())
        target.setPadding(0, _dp(context, 2), 0, 0)
        card.addView(target)

        meta = [_ts_text(row.get("ts"))]
        if row.get("rank"):
            meta.append("rank %s" % row.get("rank"))
        if row.get("disabled_message"):
            meta.append("原因 " + row.get("disabled_message"))
        extra = self._text(" · ".join(meta), 10.5,
                           _BAD if not row.get("enabled", True) else _MUTED)
        extra.setSingleLine(True)
        extra.setEllipsize(_ellipsize_end())
        extra.setPadding(0, _dp(context, 2), 0, 0)
        card.addView(extra)
        return card

    def _long_press(self, row):
        if not _can_edit(row):
            _toast(self.context, "系统声明图标不可删除")
            return
        sid = str(row.get("id") or "")
        _dialog_actions(
            self.context, "图标操作",
            "「%s」\nid: %s\n\n复制会生成第二个同样的图标（系统会弹窗确认）。"
            % (row.get("label") or sid, sid),
            (("复制图标", lambda: self._duplicate(row)),
             ("删除", lambda: self._confirm_remove(row)),
             ("取消", None)))

    # ---------------- 二级页（详情）
    def open_detail(self, row):
        sid = str(row.get("id") or "")
        if not sid:
            return
        if self.detail_id != sid:
            self.op_text = ""
        self.detail_id = sid
        self.detail_row = row
        self._detail_token += 1
        self._set_main_chrome(False)
        self.render_detail()

    def close_detail(self):
        self.detail_id = None
        self.detail_row = {}
        self._detail_token += 1
        self._set_main_chrome(True)
        try:
            self.container.removeAllViews()
            self.container.addView(self.list_scroll, _lp(-1, 0, 1.0))
        except Exception as error:
            _log("close detail", error)
        self.reload()

    def _new_detail_view(self):
        from android.widget import LinearLayout
        try:
            self._set_main_chrome(False)
            self.container.removeAllViews()
            view = LinearLayout(self.context)
            view.setOrientation(LinearLayout.VERTICAL)
            self.container.addView(view, _lp(-1, 0, 1.0))
            return view
        except Exception as error:
            _log("new detail view", error)
            return None

    def _detail_bar(self, row):
        from android.widget import LinearLayout

        context = self.context
        inset = _status_inset(context)
        bar = LinearLayout(context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setGravity(16)
        bar.setBackgroundColor(_color(_BAR_BG))
        bar.setPadding(_dp(context, 4), inset, _dp(context, 10), 0)
        bar.setLayoutParams(_lp(-1, _dp(context, 48) + inset))

        back = self._text("←", 21, _INK, True)
        back.setGravity(17)
        back.setLayoutParams(_lp(_dp(context, 40), -1))
        back.setOnClickListener(_click_class()(self.close_detail))
        bar.addView(back)

        title = self._text(row.get("label") or row.get("id"), 15, _INK, True)
        title.setSingleLine(True)
        title.setEllipsize(_ellipsize_end())
        title.setPadding(_dp(context, 4), 0, _dp(context, 6), 0)
        bar.addView(self._spacer(title))

        type_text, type_color = _type_text(row)
        bar.addView(self._chip(type_text, type_color))
        if row.get("enabled"):
            bar.addView(self._chip("启用", _OK))
        else:
            bar.addView(self._chip("已禁用", _BAD))
        return bar

    def _actions_row(self, row):
        if not _can_edit(row):
            hint = self._text("系统声明图标来自 APK 静态 xml，不能改名/换图标/删除", 11, _WARN)
            hint.setBackgroundColor(_color(_BAR_BG))
            hint.setPadding(_dp(self.context, 12), _dp(self.context, 6),
                            _dp(self.context, 12), _dp(self.context, 8))
            return hint
        actions = self._row(6)
        actions.setBackgroundColor(_color(_BAR_BG))
        actions.setPadding(_dp(self.context, 10), _dp(self.context, 4),
                           _dp(self.context, 10), _dp(self.context, 8))
        actions.addView(self._button("改名", lambda: self._rename(row)))
        actions.addView(self._button("换图标", lambda: self._change_icon(row)))
        if row.get("enabled"):
            actions.addView(self._button("删除", lambda: self._confirm_remove(row), _SOFT, _BAD))
        else:
            actions.addView(self._button("启用", lambda: self._confirm_enable(row), _SOFT, _OK))
        actions.addView(self._button("复制 id", lambda: self._copy_id(row)))
        return actions

    def render_detail(self):
        if self._closed or not self.detail_id:
            return
        try:
            from android.widget import ScrollView
            row = self.detail_row or {}
            sid = self.detail_id
            view = self._new_detail_view()
            if view is None:
                return
            view.addView(self._detail_bar(row))
            view.addView(self._actions_row(row))

            self.detail_result = self._text(self.op_text, 11, _MUTED)
            self.detail_result.setBackgroundColor(_color(_BAR_BG))
            self.detail_result.setPadding(_dp(self.context, 12), 0,
                                          _dp(self.context, 12), _dp(self.context, 6))
            view.addView(self.detail_result, _lp(-1, -2))

            scroll = ScrollView(self.context)
            scroll.setLayoutParams(_lp(-1, 0, 1.0))
            view.addView(scroll)
            body = self._new_body()
            scroll.addView(body)

            overview = self._section("概览", "ShortcutManager 返回的全部可见字段")
            overview.addView(self._field_row("图标 id", sid))
            overview.addView(self._field_row("标签", row.get("label") or "—"))
            overview.addView(self._field_row("类型", _type_text(row)[0]))
            overview.addView(self._field_row("状态", "启用" if row.get("enabled") else "已禁用"))
            overview.addView(self._field_row("禁用原因", row.get("disabled_message") or "—"))
            overview.addView(self._field_row("最后变更", _ts_text(row.get("ts"))))
            overview.addView(self._field_row("排序", str(row.get("rank") or 0)))
            body.addView(overview)

            if _can_retarget(row):
                editor = self._section(
                    "编辑目标",
                    "直接改 intent：保存后桌面上这个图标的点击行为立即生效")
                self.edit_label = self._edit_box(editor, "标签", row.get("label"))
                self.edit_module = self._edit_box(
                    editor, "模块 python_module", row.get("module"),
                    hint="Python 模块名，例如 midea_ui")
                func_hint = ("签名 func(applicationContext, argsJson) -> str"
                             if _is_action_component(row) else "页面图标可留空")
                self.edit_func = self._edit_box(
                    editor, "函数 python_func", row.get("func"), hint=func_hint)
                self.edit_args = self._edit_box(
                    editor, "参数 python_args（JSON）", row.get("args") or "{}",
                    multiline=True, hint='{"action": "cool", "temp": 26}')
                buttons = self._row(8)
                buttons.addView(self._button("保存修改", lambda: self._save_target(row),
                                             _ACCENT, "#FFFFFF"))
                buttons.addView(self._button("还原", self.render_detail))
                editor.addView(buttons)
                body.addView(editor)
            else:
                target = self._section("点击目标", "点图标后由系统启动的组件与参数")
                target.addView(self._field_row("组件", row.get("component") or "—"))
                target.addView(self._field_row("模块", row.get("module") or "—"))
                target.addView(self._field_row("函数", row.get("func") or "—"))
                body.addView(target)

                args = str(row.get("args") or "")
                if args:
                    card = self._section("参数 python_args", "%d 字符" % len(args))
                    card.addView(self._mono_block(args))
                    body.addView(card)

            tips = self._section("说明")
            for line in (
                "编辑目标里的模块 / 函数 / 参数直接写进 intent，保存后点击行为立即更新。",
                "改名 / 换图标只更新标签与图标，点击行为不变。",
                "换图标需要 App 可读的 PNG 绝对路径，例如 /data/user/0/com.qgb.xime/files/x.png。",
                "删除 = ShortcutManager.disableShortcuts，桌面图标立即消失；本页仍会列出并可用「启用」恢复。",
                "系统声明图标由 APK 的 res/xml/shortcuts_*.xml 决定，本页只读。",
            ):
                text = self._text("· " + line, 11.5, _MUTED)
                text.setPadding(0, _dp(self.context, 3), 0, 0)
                tips.addView(text)
            body.addView(tips)
        except Exception as error:
            _log("render detail", error)

    def _new_body(self):
        from android.widget import LinearLayout
        body = LinearLayout(self.context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(self.context, 10), 0, _dp(self.context, 10), _dp(self.context, 14))
        body.setLayoutParams(_lp(-1, -2))
        return body

    # ---------------- 操作
    def _set_op_result(self, payload):
        text = "%s → %s" % (_now_text(), _dump(payload))
        if len(text) > 600:
            text = text[:600] + " …"
        self.op_text = text
        ok = isinstance(payload, dict) and payload.get("ok", True)
        view = getattr(self, "detail_result", None)
        if view is not None:
            try:
                view.setText(text)
                view.setTextColor(_color(_OK if ok else _BAD))
            except Exception as error:
                _log("detail result", error)
        self._set_status("%s %s" % (_now_text(), text[:160]), _OK if ok else _BAD)

    def _run_background(self, name, fn):
        """后台执行一次 ShortcutManager 调用；异常收敛成 {ok:False,error}。"""
        def worker():
            try:
                payload = fn()
            except BaseException as exc:
                payload = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
            if not isinstance(payload, dict):
                payload = {"ok": True, "result": payload}

            def apply():
                if self._closed:
                    return
                self._set_op_result(payload)
                self.reload()

            _post(apply)

        threading.Thread(target=worker, name=name, daemon=True).start()

    def _rename(self, row):
        sid = str(row.get("id") or "")

        def worker(label):
            if not label:
                _toast(self.context, "标签不能为空")
                return
            self._run_background("shortcut-rename",
                                 lambda: _update_shortcut(self.context, sid, label=label))

        _dialog_input(self.context, "重命名图标", row.get("label") or "", worker,
                      hint="桌面显示的新名称")

    def _change_icon(self, row):
        sid = str(row.get("id") or "")
        current_path = str(row.get("icon_path") or "").strip()
        current_kind = str(row.get("icon_kind") or "").strip()
        is_resource = (current_kind == "resource"
                       or bool(str(row.get("icon_resource") or "").strip()))
        initial_text = str(row.get("icon_text") or "").strip()
        initial_bg = str(row.get("icon_bg") or "").strip() or _ICON_BG_DEFAULT
        initial_fg = str(row.get("icon_fg") or "").strip() or _ICON_FG_DEFAULT
        path_label = "图片路径（当前来源）"
        path_hint = "当前图标文件路径；改文字/颜色或留空会生成新 PNG，填新路径则直接用文件"
        if is_resource:
            path_label = "图片路径（APK 内置资源）"
            path_hint = "APK 内置矢量资源；留空或改文字/颜色会生成新 PNG 替换"
        elif not current_path:
            path_hint = "当前图标来源未记录；留空则按下面文字/颜色生成 PNG"
        fields = (
            (path_label, current_path, path_hint),
            ("图标文字", initial_text, "留空 = 纯色图标；最多 4 字较清晰"),
            ("背景颜色", initial_bg, "如 #1F2937 或 1F2937"),
            ("前景颜色", initial_fg, "如 #FFFFFF 或 FFFFFF；纯色时忽略"),
        )

        def submit(values):
            values = list(values) + [""] * (4 - len(values))
            path, text, bg, fg = [str(v or "").strip() for v in values[:4]]
            if is_resource and path == current_path and (
                    text, bg, fg) == (initial_text, initial_bg, initial_fg):
                _toast(self.context, "未修改，保留内置资源图标")
                return
            effective = path
            if current_path and path == current_path:
                if (text, bg, fg) != (initial_text, initial_bg, initial_fg):
                    effective = ""
            try:
                icon_path = _resolve_icon_path(self.context, effective, text, bg, fg)
            except Exception as error:
                _toast(self.context, "生成图标失败：%s" % str(error)[:80])
                return
            if not effective:
                icon_kind = "text" if text else "solid"
            elif path and path != current_path:
                icon_kind = "file"
            else:
                icon_kind = current_kind or "file"
            meta = {"kind": icon_kind, "text": text, "bg": bg, "fg": fg}
            self._run_background(
                "shortcut-icon",
                lambda: _update_shortcut(self.context, sid, icon_path=icon_path,
                                         icon_meta=meta))

        def pick_image():
            _PENDING_PICK["shortcut_id"] = sid
            try:
                from android.content import Intent
                intent = Intent(Intent.ACTION_GET_CONTENT)
                intent.setType("image/*")
                intent.addCategory(Intent.CATEGORY_OPENABLE)
                self.context.startActivityForResult(intent, _REQUEST_PICK_IMAGE)
            except Exception as error:
                _PENDING_PICK["shortcut_id"] = None
                _toast(self.context, "打开系统选图失败：%s" % str(error)[:80])

        _dialog_form(self.context, "更换图标", fields, submit, "应用",
                     neutral_text="系统选图", on_neutral=pick_image)

    def _save_target(self, row):
        """详情页保存：读编辑框，重建 intent 后原地更新图标。"""
        try:
            label = str(self.edit_label.getText().toString()).strip()
            module = str(self.edit_module.getText().toString()).strip()
            func = str(self.edit_func.getText().toString()).strip()
            args = str(self.edit_args.getText().toString()).strip() or "{}"
        except Exception as error:
            _log("read target", error)
            _toast(self.context, "读取编辑框失败")
            return
        if not module:
            _toast(self.context, "模块不能为空")
            return
        if _is_action_component(row) and not func:
            _toast(self.context, "动作图标的函数不能为空")
            return
        try:
            json.loads(args)
        except Exception:
            _toast(self.context, "参数不是合法 JSON")
            return
        sid = str(row.get("id") or "")
        self._run_background(
            "shortcut-target",
            lambda: _update_shortcut_target(self.context, sid, module, func, args, label))

    def _confirm_remove(self, row):
        _confirm(self.context, "删除图标",
                 "从桌面移除「%s」？\nid: %s\n\n删除后可在本页用「启用」恢复。"
                 % (row.get("label") or row.get("id"), row.get("id")),
                 lambda: self._run_background(
                     "shortcut-delete",
                     lambda: _disable_shortcut(self.context, row.get("id"))),
                 "删除")

    def _duplicate(self, row):
        """长按菜单的“复制图标”：新 id + 新 intent，请系统固定第二个图标。"""
        self._run_background("shortcut-duplicate",
                             lambda: _duplicate_shortcut(self.context, row))

    def _confirm_enable(self, row):
        _confirm(self.context, "启用图标",
                 "恢复「%s」到桌面？\n部分桌面需要重新拖入图标才会显示。"
                 % (row.get("label") or row.get("id")),
                 lambda: self._run_background(
                     "shortcut-enable",
                     lambda: _enable_shortcut(self.context, row.get("id"))),
                 "启用")

    def _copy_id(self, row):
        def apply():
            try:
                from android.content import ClipData, Context
                manager = self.context.getSystemService(Context.CLIPBOARD_SERVICE)
                manager.setPrimaryClip(ClipData.newPlainText(
                    "shortcut id", str(row.get("id") or "")))
                self._set_op_result({"ok": True, "copied": row.get("id")})
            except Exception as error:
                _log("copy id", error)
                _toast(self.context, "复制失败：" + str(error)[:60])

        _post(apply)

    # ---------------- 输入法菜单项管理
    def open_menu(self):
        if self._closed:
            return
        self.menu_mode = True
        self.detail_id = None
        self.menu_error = None
        for view in (self.main_bar, self.main_divider, self.main_tools, self.status):
            try:
                if view is not None:
                    view.setVisibility(8)
            except Exception as error:
                _log("hide main header", error)
        self._render_menu_shell()
        self._load_menu_items()

    def close_menu(self):
        self.menu_mode = False
        self.menu_items = []
        self.menu_error = None
        for view in (self.main_bar, self.main_divider, self.main_tools, self.status):
            try:
                if view is not None:
                    view.setVisibility(0)
            except Exception as error:
                _log("show main header", error)
        try:
            self.container.removeAllViews()
            self.container.addView(self.list_scroll, _lp(-1, 0, 1.0))
        except Exception as error:
            _log("close menu", error)
        self.reload()

    def _render_menu_shell(self):
        from android.view import Gravity
        from android.widget import LinearLayout, ScrollView

        context = self.context
        try:
            self.container.removeAllViews()
        except Exception as error:
            _log("menu container", error)
        view = LinearLayout(context)
        view.setOrientation(LinearLayout.VERTICAL)
        self.container.addView(view, _lp(-1, 0, 1.0))

        inset = _status_inset(context)
        bar = LinearLayout(context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setGravity(16)
        bar.setBackgroundColor(_color(_BAR_BG))
        bar.setPadding(_dp(context, 4), inset, _dp(context, 10), 0)
        bar.setLayoutParams(_lp(-1, _dp(context, 48) + inset))
        view.addView(bar)

        back = self._text("←", 21, _INK, True)
        back.setGravity(17)
        back.setLayoutParams(_lp(_dp(context, 40), -1))
        back.setOnClickListener(_click_class()(self.close_menu))
        bar.addView(back)

        title = self._text("输入法菜单项", 15, _INK, True)
        title.setSingleLine(True)
        title.setEllipsize(_ellipsize_end())
        title.setPadding(_dp(context, 4), 0, _dp(context, 6), 0)
        bar.addView(self._spacer(title))

        add = self._text("新增", 13, _ACCENT, True)
        add.setGravity(Gravity.CENTER_VERTICAL)
        add.setPadding(_dp(context, 8), 0, _dp(context, 4), 0)
        add.setOnClickListener(_click_class()(self._menu_add))
        bar.addView(add, _lp(-2, -1))

        self.menu_status = self._text("加载中…", 11, _MUTED)
        self.menu_status.setBackgroundColor(_color(_BAR_BG))
        self.menu_status.setPadding(_dp(context, 12), 0, _dp(context, 12), _dp(context, 6))
        view.addView(self.menu_status, _lp(-1, -2))

        scroll = ScrollView(context)
        scroll.setBackgroundColor(_color(_PAGE_BG))
        body = LinearLayout(context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 14))
        scroll.addView(body, _lp(-1, -2))
        view.addView(scroll, _lp(-1, 0, 1.0))
        self.menu_box = body

    def _load_menu_items(self):
        def worker():
            items, error = [], None
            try:
                items = _read_menu_items()
            except BaseException as exc:
                error = "%s: %s" % (type(exc).__name__, exc)

            def apply():
                if self._closed or not self.menu_mode:
                    return
                self.menu_items = items
                self.menu_error = error
                self._render_menu_list()

            _post(apply)

        threading.Thread(target=worker, name="menu-load", daemon=True).start()

    def _render_menu_list(self):
        if self._closed or not self.menu_mode or self.menu_box is None:
            return
        try:
            box = self.menu_box
            box.removeAllViews()
            if self.menu_error:
                self.menu_status.setText("读取失败：" + self.menu_error[:180])
                self.menu_status.setTextColor(_color(_BAD))
                return
            total = len(self.menu_items)
            self.menu_status.setText("共 %d 项 · 保存后输入法菜单即时生效" % total)
            self.menu_status.setTextColor(_color(_MUTED))
            if not total:
                hint = self._text("还没有动态菜单项，点右上角「新增」添加", 13, _MUTED)
                hint.setGravity(17)
                hint.setPadding(0, _dp(self.context, 28), 0, 0)
                box.addView(hint)
            for index in range(total):
                box.addView(self._menu_item_card(index, self.menu_items[index]))
            tips = self._section("说明", "字段语义与 MenuBar.parseDynamicMenuItems 一致")
            for line in (
                "模块 module 非空：点击菜单项打开对应 Python 页面，如 filebrowser_ui。",
                "模块为空时按动作 action 触发内置项：clipboard / quicksend / schema / emoji / settings / customize / reload。",
                "action 写 python:<模块名> 也可打开页面。",
                "排序 order 越小越靠前；内置项为 0/10/20…，动态项默认 45。",
                "可见 visible 为 false 时不在输入法菜单显示，但配置会保留。",
            ):
                text = self._text("· " + line, 11.5, _MUTED)
                text.setPadding(0, _dp(self.context, 3), 0, 0)
                tips.addView(text)
            box.addView(tips)
        except Exception as error:
            _log("render menu list", error)

    def _menu_item_card(self, index, item):
        from android.view import Gravity
        from android.widget import LinearLayout

        context = self.context
        card = self._card()
        head = LinearLayout(context)
        head.setOrientation(LinearLayout.HORIZONTAL)
        head.setGravity(Gravity.CENTER_VERTICAL)
        card.addView(head)

        label = str(item.get("label") or item.get("icon") or "·")
        name = self._text(label, 15, _INK, True)
        name.setSingleLine(True)
        name.setEllipsize(_ellipsize_end())
        head.addView(self._spacer(name))

        glyph = str(item.get("icon") or "").strip()
        if glyph:
            head.addView(self._chip(glyph, _ACCENT))
        head.addView(self._chip("order %s" % _menu_order(item.get("order")), _MUTED))
        visible = bool(item.get("visible", True))
        head.addView(self._chip("显示" if visible else "隐藏", _OK if visible else _BAD))

        target = self._text(_menu_target_text(item), 12, _INK)
        target.setSingleLine(True)
        target.setEllipsize(_ellipsize_end())
        target.setPadding(0, _dp(context, 4), 0, 0)
        card.addView(target)
        if item.get("id"):
            sid = self._text("id: %s" % item.get("id"), 10.5, _MUTED, mono=True)
            sid.setPadding(0, _dp(context, 2), 0, 0)
            card.addView(sid)

        actions = self._row(8)
        actions.addView(self._button("编辑", lambda i=index: self._menu_edit(i),
                                     size=12, height=32))
        actions.addView(self._button("隐藏" if visible else "显示",
                                     lambda i=index: self._menu_toggle(i),
                                     size=12, height=32))
        actions.addView(self._button("删除", lambda i=index: self._menu_delete(i),
                                     _SOFT, _BAD, size=12, height=32))
        card.addView(actions)
        return card

    def _menu_add(self):
        self._menu_edit(None)

    def _menu_edit(self, index):
        if index is not None and not (0 <= index < len(self.menu_items)):
            return
        item = self.menu_items[index] if index is not None else {}
        fields = (
            ("标签 label", str(item.get("label") or ""), "输入法菜单显示文字"),
            ("图标 icon", str(item.get("icon") or ""), "单个 emoji 或字符，留空用标签首字"),
            ("模块 module", str(item.get("module") or ""), "如 filebrowser_ui / shortcut_ui"),
            ("动作 action", str(item.get("action") or ""),
             "module 为空时生效：clipboard/quicksend/emoji/settings/reload 等"),
            ("排序 order", str(item.get("order", 45)), "越小越靠前；内置 0/10/20…，默认 45"),
            ("可见 visible", "true" if item.get("visible", True) else "false", "true 或 false"),
        )

        def submit(values):
            values = list(values) + [""] * (6 - len(values))
            label, icon, module, action, order_text, visible_text = values[:6]
            label = label.strip()
            icon = icon.strip()
            module = module.strip()
            action = action.strip()
            visible_text = visible_text.strip().lower()
            if not label and not icon:
                _toast(self.context, "标签和图标不能同时为空")
                return
            try:
                order = float(order_text or 45)
                if order != order:
                    raise ValueError
            except Exception:
                _toast(self.context, "排序必须是数字")
                return
            order = int(order) if order == int(order) else order
            if visible_text not in ("true", "false"):
                _toast(self.context, "可见只能填 true 或 false")
                return
            if not module and action and action not in _MENU_ACTIONS \
                    and not action.startswith("python:"):
                _toast(self.context, "动作不在支持列表内，请留空或改成已知动作")
                return
            new_item = dict(item)
            new_item["label"] = label
            new_item["icon"] = icon
            new_item["module"] = module
            new_item["action"] = action
            new_item["order"] = order
            new_item["visible"] = visible_text == "true"
            items = [dict(x) for x in self.menu_items]
            if index is None:
                items.append(new_item)
            else:
                items[index] = new_item
            items.sort(key=lambda x: float(_menu_order(x.get("order"))))
            self._menu_apply(items, "保存菜单项")

        _dialog_form(self.context, "编辑菜单项" if index is not None else "新增菜单项",
                     fields, submit, "保存")

    def _menu_toggle(self, index):
        if not (0 <= index < len(self.menu_items)):
            return
        items = [dict(x) for x in self.menu_items]
        items[index]["visible"] = not bool(items[index].get("visible", True))
        self._menu_apply(items, "切换菜单项显示")

    def _menu_delete(self, index):
        if not (0 <= index < len(self.menu_items)):
            return
        item = self.menu_items[index]
        _confirm(self.context, "删除菜单项",
                 "从输入法菜单移除「%s」？" % (item.get("label") or item.get("icon") or "?"),
                 lambda i=index: self._menu_remove(i), "删除")

    def _menu_remove(self, index):
        if not (0 <= index < len(self.menu_items)):
            return
        items = [dict(x) for i, x in enumerate(self.menu_items) if i != index]
        self._menu_apply(items, "删除菜单项")

    def _menu_apply(self, items, verb):
        def worker():
            try:
                payload = _write_menu_items(items)
            except BaseException as exc:
                payload = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

            def apply():
                if self._closed:
                    return
                ok = bool(payload.get("ok"))
                if ok:
                    self.menu_items = items
                    if self.menu_mode:
                        self._render_menu_list()
                    self._set_status("%s成功，共 %d 项" % (verb, len(items)), _OK)
                else:
                    msg = "%s失败：%s" % (verb, payload.get("error") or _dump(payload))
                    self._set_status(msg[:300], _BAD)
                    if self.menu_mode and self.menu_status is not None:
                        try:
                            self.menu_status.setText(msg[:180])
                            self.menu_status.setTextColor(_color(_BAD))
                        except Exception as error:
                            _log("menu status", error)
                    _toast(self.context, msg[:120])

            _post(apply)

        threading.Thread(target=worker, name="menu-write", daemon=True).start()

    # ---------------- 新建
    def open_create(self):
        fields = (
            ("名称", "快捷动作", "桌面显示名"),
            ("图标文字", "", "1-4 个字；留空用名称"),
            ("背景颜色", _ICON_BG_DEFAULT, "如 #1F2937 或 1F2937"),
            ("前景颜色", _ICON_FG_DEFAULT, "如 #FFFFFF 或 FFFFFF"),
            ("模块", "", "Python 模块名，例如 midea_ui"),
            ("函数", "", "签名 func(appContext, argsJson)"),
            ("参数", "{}", "JSON，原样传给函数"),
            ("图标 PNG 路径", "", "可选；填了优先用文件，不按颜色生成"),
        )

        def submit(values):
            values = list(values) + [""] * (8 - len(values))
            label, icon_text, bg, fg, module, func, args, icon_path = [
                str(v or "").strip() for v in values[:8]]
            if not module or not func:
                _toast(self.context, "模块和函数不能为空")
                return
            if args:
                try:
                    json.loads(args)
                except Exception:
                    _toast(self.context, "参数不是合法 JSON")
                    return
            icon_label_text = icon_text or label or "快捷动作"
            try:
                resolved_icon = _resolve_icon_path(
                    self.context, icon_path, icon_label_text, bg, fg)
            except Exception as error:
                _toast(self.context, "生成图标失败：%s" % str(error)[:80])
                return
            if icon_path:
                created_meta = {"kind": "file", "text": icon_text, "bg": bg, "fg": fg}
            else:
                created_meta = {"kind": "text", "text": icon_label_text, "bg": bg, "fg": fg}

            def run():
                try:
                    payload = _create_shortcut(label, module, func, args,
                                               resolved_icon, icon_text or None,
                                               created_meta)
                except BaseException as exc:
                    payload = {"ok": False,
                               "error": "%s: %s" % (type(exc).__name__, exc)}
                ok = bool(payload.get("ok"))
                if ok:
                    text = "已请求固定「%s」id=%s%s" % (
                        label or "快捷动作", payload.get("id") or "?",
                        "（需要系统弹窗确认）" if payload.get("need_confirm") else "")
                else:
                    text = "创建失败：%s" % (payload.get("error") or _dump(payload))
                self._set_status(text[:300], _OK if ok else _BAD)
                self.reload()

            def request_create():
                # requestPinShortcut 需要前台 Activity：放到主线程执行
                _post(run)

            def proceed(sid, existing):
                if existing is None:
                    request_create()
                    return
                _confirm(
                    self.context,
                    "目标已存在",
                    "模块 + 函数 + 参数 与现有图标「%s」完全相同。\n"
                    "继续会原地改名并替换该图标，不会新增第二个图标。\n\n"
                    "现有 id：%s\n如要新建独立图标，请先取消并修改模块/函数/参数。"
                    % (existing.get("label") or existing.get("id"), sid),
                    request_create,
                    "覆盖原图标")

            sid = _action_shortcut_id(module, func, args)

            def check():
                existing = None
                try:
                    for row in _read_shortcuts(self.context):
                        if row.get("id") == sid:
                            existing = row
                            break
                except Exception as error:
                    _log("create collision check", error)
                _post(lambda: proceed(sid, existing))

            threading.Thread(target=check, name="shortcut-create-check", daemon=True).start()

        _dialog_form(self.context, "新建桌面图标", fields, submit, "创建",
                     templates=_create_templates())

    def dispose(self):
        self._closed = True
        self.detail_id = None
        self.menu_mode = False
        self.menu_box = None
        self.menu_status = None
        try:
            if self._back_dispatcher is not None and self._back_callback is not None:
                self._back_dispatcher.unregisterOnBackInvokedCallback(self._back_callback)
        except Exception as error:
            _log("unregister back", error)
        self._back_dispatcher = None
        self._back_callback = None


# ---------------------------------------------------------------- 入口

def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，数据在后台读。"""
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    # 旧模块名（feature_xxx）的桌面图标与菜单项在后台静默迁移，失败只记日志
    threading.Thread(target=_migrate_modules_quietly, name="shortcut-migrate",
                     daemon=True).start()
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


def on_activity_result(context, request_code, result_code, data):
    """FeedbackActivity 回调：系统选图结果 -> 缩到 256px 内 -> 保存 PNG -> 更新当前图标。"""
    try:
        if int(request_code) != _REQUEST_PICK_IMAGE:
            return
    except Exception:
        return
    sid = _PENDING_PICK.get("shortcut_id")
    _PENDING_PICK["shortcut_id"] = None
    if not sid or data is None or int(result_code) != -1:
        return

    def worker():
        try:
            from android.graphics import Bitmap, BitmapFactory
            uri = data.getData()
            if uri is None:
                raise RuntimeError("没有选中图片")
            stream = context.getContentResolver().openInputStream(uri)
            if stream is None:
                raise RuntimeError("无法读取所选图片")
            try:
                bitmap = BitmapFactory.decodeStream(stream)
            finally:
                stream.close()
            if bitmap is None:
                raise RuntimeError("图片解码失败")
            width = int(bitmap.getWidth())
            height = int(bitmap.getHeight())
            limit = 256
            if max(width, height) > limit:
                scale = limit / float(max(width, height))
                bitmap = Bitmap.createScaledBitmap(
                    bitmap, max(1, int(width * scale)), max(1, int(height * scale)), True)
            path = _save_bitmap_png(context, bitmap, "picked")
            result = _update_shortcut(context, sid, icon_path=path,
                                      icon_meta={"kind": "picked"})
        except BaseException as exc:
            result = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}

        def apply():
            page = _ACTIVE.get("page")
            if page is None or getattr(page, "_closed", False):
                return
            page._set_op_result(result)
            page.reload()

        _post(apply)

    threading.Thread(target=worker, name="shortcut-picked-icon", daemon=True).start()


def init(files_dir=None):
    """兼容 app.py 的 feature 初始化调用习惯；本模块无需初始化。"""
    return True


def shortcut_open(application_context, args="{}"):
    """桌面图标目标：打开指定 Python 页面，args = {"module": ..., "label": ...}。

    args 省略时默认打开本模块（图标管理）页面；仍支持带 module 打开其它页面。
    """
    try:
        payload = json.loads(args) if isinstance(args, str) else (args or {})
        if not isinstance(payload, dict):
            payload = {}
        module = str(payload.get("module") or "shortcut_ui").strip() or "shortcut_ui"
        label = str(payload.get("label") or ("图标管理" if module == "shortcut_ui" else "")).strip()
        from android.content import Intent
        from android.net import Uri
        from com.kingzcheung.xime.ui.feedback import FeedbackActivity

        intent = Intent(application_context, FeedbackActivity)
        intent.setData(Uri.parse("xime://feature/" + module))
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_MULTIPLE_TASK)
        intent.putExtra("python_module", module)
        if label:
            intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)


# ---------------------------------------------------------------- RPC 入口

def _rpc(payload):
    return json.dumps(payload, ensure_ascii=False)


def list_menu_items():
    """RPC：列出输入法动态菜单项（ime.menu.items）。"""
    try:
        items = _read_menu_items()
        return _rpc({"ok": True, "count": len(items), "items": items})
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def save_menu_items(items):
    """RPC：整表覆盖输入法动态菜单项（list 或 JSON 字符串）。"""
    try:
        if isinstance(items, str):
            items = json.loads(items)
        if not isinstance(items, list):
            raise ValueError("items 必须是数组")
        clean = [dict(item) for item in items if isinstance(item, dict)]
        return _rpc(_write_menu_items(clean))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def list_shortcuts():
    """RPC：列出本 App 的全部图标（含已禁用的 pinned）。"""
    try:
        rows = _read_shortcuts(_app_context())
        return _rpc({"ok": True, "count": len(rows), "rows": rows})
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def status():
    """RPC：只读总览，便于自动化核对。"""
    try:
        rows = _read_shortcuts(_app_context())
        slim = [{"id": item.get("id"), "label": item.get("label"),
                 "enabled": item.get("enabled"), "pinned": item.get("pinned"),
                 "manifest": item.get("manifest"),
                 "target": _target_text(item)} for item in rows]
        return _rpc({"ok": True, "count": len(rows), "rows": slim})
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def rename_shortcut(shortcut_id, label):
    """RPC：按 id 改标签（图标与点击行为不变）。"""
    try:
        return _rpc(_update_shortcut(_app_context(), shortcut_id, label=label))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def set_shortcut_icon(shortcut_id, icon_path):
    """RPC：按 id 换图标（PNG 绝对路径）。"""
    try:
        return _rpc(_update_shortcut(_app_context(), shortcut_id, icon_path=icon_path))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def generate_icon(text="", bg=_ICON_BG_DEFAULT, fg=_ICON_FG_DEFAULT):
    """RPC：生成文字/纯色图标 PNG，返回应用私有目录绝对路径。"""
    try:
        path = _generate_icon_png(_app_context(), text, bg, fg)
        return _rpc({"ok": True, "path": path})
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def set_shortcut_target(shortcut_id, module, func="", args="{}", label=None):
    """RPC：改图标的点击目标（module / func / args），原地 updateShortcuts。"""
    try:
        return _rpc(_update_shortcut_target(_app_context(), shortcut_id,
                                            module, func, args, label))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def delete_shortcut(shortcut_id, reason="已从图标管理删除"):
    """RPC：从桌面移除图标（disableShortcuts，可用 enable_shortcut 恢复）。"""
    try:
        return _rpc(_disable_shortcut(_app_context(), shortcut_id, reason))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def enable_shortcut(shortcut_id):
    """RPC：恢复被禁用的图标。"""
    try:
        return _rpc(_enable_shortcut(_app_context(), shortcut_id))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def create_shortcut_action(label="快捷动作", module="task_ui",
                           func="shortcut_open", args="{}", icon=None, icon_text=None,
                           bg=_ICON_BG_DEFAULT, fg=_ICON_FG_DEFAULT):
    """RPC：新建动作图标；App 不在前台时系统会拒绝固定。
    未传 icon 时与页面新建/换图标共用 _resolve_icon_path，按文字+背景/前景色生成。"""
    try:
        context = _app_context()
        icon_label_text = icon_text or label or "快捷动作"
        path = _resolve_icon_path(context, icon, icon_label_text, bg, fg)
        meta = {"kind": "file" if icon else "text",
                "text": icon_text if icon else icon_label_text,
                "bg": bg, "fg": fg}
        return _rpc(_create_shortcut(label, module, func, args, path, icon_text, meta))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def duplicate_shortcut(shortcut_id):
    """RPC：复制一个图标（生成第二个），返回新 id 与固定请求结果。"""
    try:
        context = _app_context()
        info = _find_shortcut(context, shortcut_id)
        if info is None:
            return _rpc({"ok": False, "error": "未找到该图标"})
        row = _apply_icon_meta(context, _info_row(info), _load_icon_meta(context))
        return _rpc(_duplicate_shortcut(context, row))
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def migrate_modules():
    """RPC：把桌面图标与输入法菜单项里的旧模块名（feature_xxx）迁到新名字。"""
    try:
        context = _app_context()
        result = {"ok": True}
        try:
            result["shortcuts"] = _migrate_shortcut_modules(context)
        except BaseException as exc:
            result["shortcuts"] = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        try:
            result["menu"] = _migrate_menu_modules()
        except BaseException as exc:
            result["menu"] = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
        result["ok"] = bool(result["shortcuts"].get("ok") and result["menu"].get("ok"))
        return _rpc(result)
    except BaseException as exc:
        return _rpc({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})


def close_page():
    """RPC：让当前图标管理页自行退出（热更新 reload 前先调，避免与后台线程竞态）。"""
    page = _ACTIVE.get("page")
    if page is None:
        return _rpc({"ok": False})
    page._closed = True
    _post(page.context.finish)
    return _rpc({"ok": True})
