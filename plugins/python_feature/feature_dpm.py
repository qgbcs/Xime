"""DPM 设备管理：纯 Python 原生界面，覆盖 feature_admin 的全部 DevicePolicyManager 能力。

参照 feature_filebrowser.py / feature_midea.py 的约定：
- build_view 在 FeedbackActivity.onCreate 的主线程执行，只建 View；
- DPM 调用、状态刷新、安装卸载等耗时操作全部丢到后台线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存。

页面内容：状态卡 + 应用冻结/挂起 + 权限 + 装卸 + 设备控制 + 系统 UI + Kiosk +
用户限制 + Settings + 密码策略 + 网络/其它 + 通用反射 + 日志（每条操作带耗时与结果）。

桌面图标由 RpcUiController.createActionShortcut 固定，目标函数是 shortcut_open()。
"""
import json
import os
import threading
import time

_LOG = []
_LOG_LIMIT = 160
_PROXIES = {}
_ACTIVE = {}
_MAIN_HANDLER = [None]
_COLOR_CACHE = {}
_DENSITY = {}
_ICON_CACHE = {}
_ICON_QUEUE = []
_ICON_LOCK = threading.Lock()
_ICON_WORKER = [None]
_PREFS_NAME = "xime_dpm"
_VIEW_STATE = {"page": "main"}
_PAGE_SIZE = 20

_PAGE_BG = "#F7F8FA"
_BAR_BG = "#FFFFFF"
_INK = "#1F2937"
_MUTED = "#6B7280"
_ACCENT = "#1A73E8"
_SOFT = "#F1F3F5"
_OK = "#16A34A"
_WARN = "#D97706"
_BAD = "#DC2626"


# ---------------------------------------------------------------- 基础工具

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


def _trace(message):
    _note("trace", str(message), ok=True, detail="")
    try:
        from android.util import Log
        Log.i("xime-dpm", str(message)[:500])
    except Exception:
        print(message)


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    _note(where, "界面/回调异常", ok=False, detail=detail[:600])
    try:
        from android.util import Log
        Log.e("xime-dpm", detail[:500])
    except Exception:
        print(detail[:500])


def _note(op, args, ok, detail=""):
    """记录一条操作日志：时间、操作、参数、结果/耗时，供页面日志卡展示。"""
    stamp = time.strftime("%H:%M:%S", time.localtime())
    milli = int((time.time() % 1) * 1000)
    entry = {
        "ts": "%s.%03d" % (stamp, milli),
        "op": str(op)[:80],
        "args": str(args)[:240],
        "ok": bool(ok),
        "detail": str(detail)[:900],
    }
    _LOG.append(entry)
    if len(_LOG) > _LOG_LIMIT:
        del _LOG[:len(_LOG) - _LOG_LIMIT]
    return entry


def _prefs(context):
    from android.content import Context
    return context.getSharedPreferences(_PREFS_NAME, Context.MODE_PRIVATE)


def _show_icons(context):
    """是否在应用列表显示原始图标（持久化开关，读失败按显示处理）。"""
    try:
        return bool(_prefs(context).getBoolean("show_icons", True))
    except Exception as error:
        _log("prefs read", error)
        return True


def _set_show_icons(context, value):
    try:
        _prefs(context).edit().putBoolean("show_icons", bool(value)).apply()
        return True
    except Exception as error:
        _log("prefs write", error)
        return False


def _fmt_size(size):
    try:
        size = float(size)
    except Exception:
        return "?"
    if size >= 1048576:
        return "%.1fMB" % (size / 1048576.0)
    if size >= 1024:
        return "%.0fKB" % (size / 1024.0)
    return "%dB" % int(size)


def _fmt_time(ms):
    try:
        if not ms:
            return "-"
        return time.strftime("%Y-%m-%d", time.localtime(float(ms) / 1000.0))
    except Exception:
        return "-"


def _drawable_to_bitmap(drawable, size):
    from android.graphics import Bitmap, Canvas
    bitmap = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888)
    canvas = Canvas(bitmap)
    drawable.setBounds(0, 0, size, size)
    drawable.draw(canvas)
    return bitmap


def _icon_worker_loop():
    """单线程后台解析图标：失败只记日志，绝不抛到界面。"""
    while True:
        with _ICON_LOCK:
            item = _ICON_QUEUE.pop(0) if _ICON_QUEUE else None
        if item is None:
            time.sleep(0.2)
            continue
        pkg, context, image_view = item
        try:
            bitmap = _ICON_CACHE.get(pkg)
            if bitmap is None:
                pm = context.getPackageManager()
                info = pm.getApplicationInfo(pkg, 0)
                bitmap = _drawable_to_bitmap(info.loadIcon(pm), _dp(context, 40))
                _ICON_CACHE[pkg] = bitmap
            _post(lambda b=bitmap, v=image_view: v.setImageBitmap(b))
        except BaseException as error:
            _note("icon:" + str(pkg), "图标解析失败", ok=False, detail=str(error)[:200])


def _enqueue_icon(pkg, context, image_view):
    try:
        with _ICON_LOCK:
            _ICON_QUEUE.append((pkg, context, image_view))
            if _ICON_WORKER[0] is None:
                worker = threading.Thread(target=_icon_worker_loop, name="dpm-icon", daemon=True)
                worker.start()
                _ICON_WORKER[0] = worker
    except BaseException as error:
        _log("enqueue icon", error)


def _java_list(value):
    """把 java.util.List 转成 Python 列表（Chaquopy 的 List 不支持 len/迭代）。"""
    try:
        return [value.get(index) for index in range(int(value.size()))]
    except Exception as error:
        _log("java list", error)
        return []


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


def _check_class():
    cls = _PROXIES.get("check")
    if cls is None:
        from android.widget import CompoundButton
        from java import dynamic_proxy

        class CheckProxy(dynamic_proxy(CompoundButton.OnCheckedChangeListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onCheckedChanged(self, _button, checked):
                if self.fn is not None:
                    try:
                        self.fn(bool(checked))
                    except BaseException as error:
                        _log("check", error)

        cls = _PROXIES["check"] = CheckProxy
    return cls


def _textwatch_class():
    cls = _PROXIES.get("textwatch")
    if cls is None:
        from android.text import TextWatcher
        from java import dynamic_proxy

        class WatchProxy(dynamic_proxy(TextWatcher)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def beforeTextChanged(self, _text, _start, _count, _after):
                pass

            def onTextChanged(self, _text, _start, _before, _count):
                pass

            def afterTextChanged(self, editable):
                if self.fn is not None:
                    try:
                        self.fn(str(editable))
                    except BaseException as error:
                        _log("textwatch", error)

        cls = _PROXIES["textwatch"] = WatchProxy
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


def _scroll_class():
    cls = _PROXIES.get("scroll")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class ScrollProxy(dynamic_proxy(View.OnScrollChangeListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onScrollChange(self, _view, _x, y, _old_x, _old_y):
                if self.fn is not None:
                    try:
                        self.fn(int(y))
                    except BaseException as error:
                        _log("scroll", error)

        cls = _PROXIES["scroll"] = ScrollProxy
    return cls


# ---------------------------------------------------------------- DPM 调用

def _admin():
    import feature_admin
    return feature_admin


def _dump(payload):
    try:
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except Exception:
        return str(payload)


def _call(op, fn, *args, **kwargs):
    """执行一次 feature_admin 调用：带耗时与结果日志，异常转成统一错误结构。"""
    kwargs.setdefault("return_json", False)
    started = time.time()
    try:
        payload = fn(*args, **kwargs)
    except BaseException as error:
        payload = {"ok": False, "op": op, "error": "%s: %s" % (type(error).__name__, error)}
    cost = (time.time() - started) * 1000.0
    ok = bool(isinstance(payload, dict) and payload.get("ok"))
    detail = _dump(payload)
    _note(op, ", ".join([str(item) for item in args]), ok=ok,
          detail="%.0fms %s" % (cost, detail))
    return payload


def _frozen_packages(raw):
    """已冻结（setApplicationHidden=true）的包名集合。

    未授权或任何异常一律返回空集：筛选属于附加功能，失败只降级，不影响列表。
    """
    frozen = set()
    try:
        admin = _admin()
        auth = admin.is_authorized(return_json=False)
        if not isinstance(auth, dict) or not auth.get("owner"):
            return frozen
        for info in raw:
            try:
                pkg = str(info.packageName)
                payload = admin.is_hidden(pkg, return_json=False)
                if isinstance(payload, dict) and payload.get("hidden"):
                    frozen.add(pkg)
            except BaseException as error:
                _log("is_hidden", error)
    except BaseException as error:
        _log("frozen scan", error)
    return frozen


# ---------------------------------------------------------------- 视图

def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
    return drawable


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


class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self._back_stamp = 0.0
        self._back_down = False
        self.apps_epoch = 0
        self._build()

    # ---------------- 基础控件
    def _text(self, text, size, color, bold=False):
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
        return view

    def _button(self, text, on_click, fill=_SOFT, fg=_INK, size=13, height=36, radius=10):
        from android.view import Gravity
        from android.widget import LinearLayout
        view = self._text(text, size, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, radius))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, height), 1.0))
        return view

    def _card(self):
        from android.widget import LinearLayout
        card = LinearLayout(self.context)
        card.setOrientation(LinearLayout.VERTICAL)
        card.setBackground(_rounded(self.context, _BAR_BG, 14))
        card.setPadding(_dp(self.context, 12), _dp(self.context, 9),
                        _dp(self.context, 12), _dp(self.context, 9))
        params = LinearLayout.LayoutParams(-1, -2)
        params.setMargins(0, _dp(self.context, 8), 0, 0)
        card.setLayoutParams(params)
        return card

    def _row(self, top=4):
        from android.view import Gravity
        from android.widget import LinearLayout
        row = LinearLayout(self.context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        row.setGravity(Gravity.CENTER_VERTICAL)
        params = LinearLayout.LayoutParams(-1, -2)
        params.setMargins(0, _dp(self.context, top), 0, 0)
        row.setLayoutParams(params)
        return row

    def _spacer(self, view):
        from android.widget import LinearLayout
        view.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.0))
        return view

    def _input(self, hint, text="", numeric=False, weight=1.4):
        from android.text import InputType
        from android.view import Gravity
        from android.widget import EditText, LinearLayout
        view = EditText(self.context)
        view.setHint(str(hint))
        if text:
            view.setText(str(text))
        view.setTextSize(14.0)
        view.setTextColor(_color(_INK))
        view.setHintTextColor(_color(_MUTED))
        view.setGravity(Gravity.CENTER_VERTICAL)
        view.setSingleLine(True)
        view.setInputType(InputType.TYPE_CLASS_NUMBER if numeric else InputType.TYPE_CLASS_TEXT)
        view.setBackground(_rounded(self.context, _SOFT, 10))
        view.setPadding(_dp(self.context, 10), _dp(self.context, 4),
                        _dp(self.context, 10), _dp(self.context, 4))
        view.setLayoutParams(LinearLayout.LayoutParams(0, _dp(self.context, 40), weight))
        return view

    def _mini_button(self, text, on_click, fill=_SOFT, fg=_INK, width=60):
        from android.view import Gravity
        from android.widget import LinearLayout
        view = self._text(text, 12, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, 8))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        params = LinearLayout.LayoutParams(_dp(self.context, width), _dp(self.context, 30))
        params.setMargins(0, _dp(self.context, 3), 0, 0)
        view.setLayoutParams(params)
        return view

    def _wide_button(self, text, on_click, fill=_SOFT, fg=_INK):
        from android.view import Gravity
        from android.widget import LinearLayout
        view = self._text(text, 12, fg, True)
        view.setGravity(Gravity.CENTER)
        view.setBackground(_rounded(self.context, fill, 10))
        view.setOnClickListener(_click_class()(on_click))
        view.setClickable(True)
        params = LinearLayout.LayoutParams(-1, _dp(self.context, 34))
        params.setMargins(0, _dp(self.context, 6), 0, 0)
        view.setLayoutParams(params)
        return view

    def _icon_slot(self):
        from android.widget import ImageView, LinearLayout
        view = ImageView(self.context)
        view.setBackground(_rounded(self.context, _SOFT, 9))
        view.setLayoutParams(LinearLayout.LayoutParams(_dp(self.context, 40), _dp(self.context, 40)))
        return view

    def _value(self, view):
        try:
            return str(view.getText()).strip()
        except Exception:
            return ""

    def _section(self, title, hint=None):
        card = self._card()
        card.addView(self._text(title, 14, _INK, True))
        if hint:
            view = self._text(hint, 11, _MUTED)
            view.setPadding(0, _dp(self.context, 2), 0, 0)
            card.addView(view)
        return card

    # ---------------- 后台执行
    def _run(self, op, func):
        def worker():
            try:
                func()
            finally:
                _post(self.render_log)
                _post(self.render_status)
        threading.Thread(target=worker, name="dpm-" + op[:20], daemon=True).start()

    def _job(self, op, fn, *args, **opts):
        """后台执行一次 DPM 调用；完成后刷新日志与状态卡。"""
        refresh = bool(opts.pop("refresh_status", False))
        after = opts.pop("after", None)
        extra = dict((key, value) for key, value in opts.items()
                     if value not in (None, "", [], {}))

        def worker():
            payload = None
            try:
                payload = _call(op, fn, *args, **extra)
                if refresh:
                    self._refresh_status_inline()
            finally:
                _post(self.render_log)
                _post(self.render_status)
                _post(lambda p=payload: self._show_result(op, p))
                if after is not None:
                    _post(lambda p=payload: after(p))

        threading.Thread(target=worker, name="dpm-job", daemon=True).start()

    def _show_result(self, op, payload):
        """底部日志之外，再把最近一次结果写进顶部悬浮行，并弹 toast。"""
        try:
            ok = bool(isinstance(payload, dict) and payload.get("ok"))
            if ok:
                text = "%s 成功" % op
            else:
                if isinstance(payload, dict):
                    detail = payload.get("error") or payload.get("message") or _dump(payload)
                else:
                    detail = str(payload)
                text = "%s 失败：%s" % (op, detail)
            self.result_note = text[:80]
            self.result_bad = not ok
            self._render_progress()
            if not ok:
                _toast(self.context, text[:120])
        except Exception as error:
            _log("show result", error)

    def _refresh_status_inline(self):
        payload = _call("status", _admin().status)
        auth = _call("is_authorized", _admin().is_authorized)
        self._sync = (payload, auth)

    # ---------------- 构建
    def _build(self):
        from android.view import ViewGroup
        from android.widget import LinearLayout, ScrollView

        context = self.context
        root = LinearLayout(context)
        root.setOrientation(LinearLayout.VERTICAL)
        root.setBackgroundColor(_color(_PAGE_BG))
        root.setLayoutParams(ViewGroup.LayoutParams(-1, -1))
        self.root = root

        scroll = ScrollView(context)
        scroll.setLayoutParams(LinearLayout.LayoutParams(-1, -1))
        body = LinearLayout(context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 12))
        body.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        scroll.addView(body)
        root.addView(scroll)
        self.body = body
        self.home_view = scroll

        head_bar = self._row(0)
        head_bar.setPadding(_dp(context, 4), _dp(context, 6), _dp(context, 4), 0)
        head_bar.addView(self._text("DPM 设备管理", 18, _INK, True))
        self.status_chip = self._text("查询中…", 12, _MUTED)
        self.status_chip.setGravity(17)
        head_bar.addView(self._spacer(self.status_chip))
        body.addView(head_bar)

        # 状态卡
        status_card = self._section("设备所有者状态", "status() / is_authorized()，打开页面自动刷新")
        self.status_view = self._text("查询中…", 12, _MUTED)
        self.status_view.setPadding(0, _dp(context, 4), 0, 0)
        status_card.addView(self.status_view)
        row = self._row(6)
        row.addView(self._button("刷新状态", self.on_status, _ACCENT, "#FFFFFF"))
        row.addView(self._button("清空日志", self.on_clear_log))
        status_card.addView(row)
        body.addView(status_card)

        # 应用冻结 / 挂起
        app_card = self._section("应用冻结 / 挂起", "hide=setApplicationHidden，suspend=setPackagesSuspended")
        row = self._row(6)
        self.pkg_input = self._input("包名", "com.termux")
        row.addView(self.pkg_input)
        app_card.addView(row)
        row = self._row(6)
        row.addView(self._button("冻结", self.on_hide, _SOFT, _INK))
        row.addView(self._button("解冻", self.on_unhide, _SOFT, _INK))
        row.addView(self._button("挂起", self.on_suspend, _SOFT, _INK))
        row.addView(self._button("解挂", self.on_unsuspend, _SOFT, _INK))
        app_card.addView(row)
        row = self._row(6)
        row.addView(self._button("查询冻结态", self.on_is_hidden))
        row.addView(self._button("查询挂起态", self.on_is_suspended))
        app_card.addView(row)
        body.addView(app_card)

        # 应用管理二级页
        apps_card = self._section("应用管理（二级页）", "全部应用信息 + 原始图标开关，流式加载逐个显示")
        row = self._row(6)
        row.addView(self._button("打开应用列表", self.on_open_apps, _ACCENT, "#FFFFFF"))
        apps_card.addView(row)
        body.addView(apps_card)

        # 权限
        perm_card = self._section("运行时权限", "grant/deny/reset 需 DO；策略会影响全设备")
        row = self._row(6)
        self.perm_pkg_input = self._input("包名", "com.qgb.xime")
        row.addView(self.perm_pkg_input)
        perm_card.addView(row)
        row = self._row(6)
        self.perm_input = self._input("权限名", "android.permission.CAMERA")
        row.addView(self.perm_input)
        perm_card.addView(row)
        row = self._row(6)
        row.addView(self._button("授予", self.on_grant))
        row.addView(self._button("拒绝", self.on_deny))
        row.addView(self._button("恢复默认", self.on_reset_permission))
        row.addView(self._button("查询状态", self.on_permission_state))
        perm_card.addView(row)
        row = self._row(6)
        row.addView(self._button("全部授予", lambda: self.on_policy(1), _SOFT, _WARN))
        row.addView(self._button("恢复询问", lambda: self.on_policy(0)))
        row.addView(self._button("全部拒绝", lambda: self.on_policy(2), _SOFT, _BAD))
        perm_card.addView(row)
        body.addView(perm_card)

        # 安装 / 卸载
        pm_card = self._section("安装 / 卸载 / 阻止卸载", "install 走 PackageInstaller 会话，需 DO")
        row = self._row(6)
        self.path_input = self._input("APK 绝对路径", "/sdcard/Download/x.apk")
        row.addView(self.path_input)
        pm_card.addView(row)
        row = self._row(6)
        row.addView(self._button("安装 APK", self.on_install))
        row.addView(self._button("卸载应用", self.on_uninstall))
        pm_card.addView(row)
        row = self._row(6)
        row.addView(self._button("禁止卸载", lambda: self.on_block_uninstall(True), _SOFT, _WARN))
        row.addView(self._button("允许卸载", lambda: self.on_block_uninstall(False)))
        row.addView(self._button("查询阻止", self.on_is_uninstall_blocked))
        pm_card.addView(row)
        body.addView(pm_card)

        # 设备控制
        ctrl_card = self._section("设备控制", "reboot 需 DO；wipe 需输入确认字")
        row = self._row(6)
        row.addView(self._button("立即锁屏", self.on_lock))
        row.addView(self._button("重启设备", self.on_reboot, _SOFT, _WARN))
        ctrl_card.addView(row)
        row = self._row(6)
        self.wipe_input = self._input("输入 WIPE 确认", "")
        row.addView(self.wipe_input)
        row.addView(self._button("恢复出厂", self.on_wipe, _SOFT, _BAD))
        ctrl_card.addView(row)
        body.addView(ctrl_card)

        # 系统 UI
        ui_card = self._section("系统界面 / 相机 / 截屏", "全部需 DO")
        row = self._row(6)
        row.addView(self._button("禁用状态栏", lambda: self.on_ui("set_status_bar_disabled", True)))
        row.addView(self._button("启用状态栏", lambda: self.on_ui("set_status_bar_disabled", False)))
        ui_card.addView(row)
        row = self._row(6)
        row.addView(self._button("禁用锁屏", lambda: self.on_ui("set_keyguard_disabled", True)))
        row.addView(self._button("启用锁屏", lambda: self.on_ui("set_keyguard_disabled", False)))
        ui_card.addView(row)
        row = self._row(6)
        row.addView(self._button("禁用相机", lambda: self.on_ui("set_camera_disabled", True)))
        row.addView(self._button("启用相机", lambda: self.on_ui("set_camera_disabled", False)))
        ui_card.addView(row)
        row = self._row(6)
        row.addView(self._button("禁止截屏", lambda: self.on_ui("set_screen_capture_disabled", True)))
        row.addView(self._button("允许截屏", lambda: self.on_ui("set_screen_capture_disabled", False)))
        ui_card.addView(row)
        body.addView(ui_card)

        # Kiosk
        kiosk_card = self._section("Kiosk 锁定任务", "set_lock_task_packages 只是授权白名单")
        row = self._row(6)
        self.kiosk_input = self._input("白名单包名，逗号分隔", "com.qgb.xime")
        row.addView(self.kiosk_input)
        kiosk_card.addView(row)
        row = self._row(6)
        row.addView(self._button("设置白名单", self.on_kiosk_set))
        row.addView(self._button("查询是否允许", self.on_kiosk_check))
        row.addView(self._button("清除白名单", self.on_kiosk_clear))
        kiosk_card.addView(row)
        row = self._row(6)
        self.feature_input = self._input("特性位 bitmask", "0", numeric=True)
        row.addView(self.feature_input)
        row.addView(self._button("设置特性位", self.on_kiosk_features))
        kiosk_card.addView(row)
        body.addView(kiosk_card)

        # 用户限制
        restr_card = self._section("用户限制 UserRestriction", "如 no_add_user / no_factory_reset")
        row = self._row(6)
        self.restr_input = self._input("限制 key", "no_add_user")
        row.addView(self.restr_input)
        restr_card.addView(row)
        row = self._row(6)
        row.addView(self._button("启用限制", lambda: self.on_restriction(True), _SOFT, _WARN))
        row.addView(self._button("解除限制", lambda: self.on_restriction(False)))
        row.addView(self._button("查询全部", self.on_restrictions))
        restr_card.addView(row)
        body.addView(restr_card)

        # Settings
        settings_card = self._section("Settings 白名单键", "只能改 adb_enabled 等系统白名单键")
        row = self._row(6)
        self.gkey_input = self._input("键", "adb_enabled")
        self.gval_input = self._input("值", "1", weight=0.9)
        row.addView(self.gkey_input)
        row.addView(self.gval_input)
        settings_card.addView(row)
        row = self._row(6)
        row.addView(self._button("写 Global", lambda: self.on_setting("global")))
        row.addView(self._button("写 Secure", lambda: self.on_setting("secure")))
        settings_card.addView(row)
        body.addView(settings_card)

        # 密码策略
        pwd_card = self._section("密码 / 锁屏策略", "set_required_password_complexity 需 Android 12+")
        row = self._row(6)
        self.pwd_input = self._input("最小长度", "6", numeric=True)
        row.addView(self.pwd_input)
        row.addView(self._button("设为最小长度", self.on_pwd_min))
        row.addView(self._button("设置复杂度 MEDIUM", lambda: self.on_pwd_complexity(2)))
        pwd_card.addView(row)
        row = self._row(6)
        self.info_input = self._input("锁屏提示文字", "捡到请联系 xxx")
        row.addView(self.info_input)
        row.addView(self._button("写入提示", self.on_lock_info))
        pwd_card.addView(row)
        body.addView(pwd_card)

        # 网络 / 其它
        net_card = self._section("网络 / 备份 / 其它", "set_location_enabled、VPN、WiFi MAC、BugReport")
        row = self._row(6)
        row.addView(self._button("关闭定位", lambda: self.on_flag("set_location_enabled", False)))
        row.addView(self._button("开启定位", lambda: self.on_flag("set_location_enabled", True)))
        net_card.addView(row)
        row = self._row(6)
        row.addView(self._button("关闭备份", lambda: self.on_flag("set_backup_service_enabled", False)))
        row.addView(self._button("开启备份", lambda: self.on_flag("set_backup_service_enabled", True)))
        net_card.addView(row)
        row = self._row(6)
        self.vpn_input = self._input("VPN 包名", "com.example.vpn")
        row.addView(self.vpn_input)
        net_card.addView(row)
        row = self._row(6)
        row.addView(self._button("设置常驻 VPN", self.on_vpn_set))
        row.addView(self._button("清除常驻 VPN", self.on_vpn_clear))
        net_card.addView(row)
        row = self._row(6)
        row.addView(self._button("读取 WiFi MAC", self.on_wifi_mac))
        row.addView(self._button("请求 BugReport", self.on_bug_report))
        net_card.addView(row)
        body.addView(net_card)

        # 通用反射
        call_card = self._section("通用反射 call()", 'types 可写 ["bool"] / ["int"] / ["strs"]，留空按值推断')
        row = self._row(6)
        self.method_input = self._input("方法名", "lockNow")
        row.addView(self.method_input)
        call_card.addView(row)
        row = self._row(6)
        self.args_input = self._input("参数，逗号分隔", "")
        self.types_input = self._input("types", "", weight=0.9)
        row.addView(self.args_input)
        row.addView(self.types_input)
        call_card.addView(row)
        row = self._row(6)
        row.addView(self._button("调用方法", self.on_reflect))
        call_card.addView(row)
        body.addView(call_card)

        # 日志
        log_card = self._section("日志")
        self.log_view = self._text("", 11, _MUTED)
        self.log_view.setPadding(0, _dp(context, 4), 0, 0)
        log_card.addView(self.log_view)
        body.addView(log_card)

    # ---------------- 渲染
    def render_log(self):
        if self._closed:
            return
        try:
            lines = []
            for entry in reversed(_LOG[-60:]):
                mark = "OK" if entry["ok"] else "ERR"
                lines.append("%s %s %s %s" % (entry["ts"], mark, entry["op"], entry["args"]))
                if entry["detail"]:
                    lines.append("    " + entry["detail"])
            self.log_view.setText("\n".join(lines) if lines else "（暂无日志）")
        except Exception as error:
            _log("render log", error)

    def _render_status_now(self):
        self._refresh_status_inline()
        _post(self.render_status)

    def render_status(self):
        if self._closed:
            return
        try:
            payload, auth = getattr(self, "_sync", ({}, {}))
            if not payload:
                return
            chip = "DO 已授权" if payload.get("is_device_owner") else (
                "仅 DeviceAdmin" if payload.get("is_admin") else "未授权")
            color = _OK if payload.get("is_device_owner") else (
                _WARN if payload.get("is_admin") else _BAD)
            self.status_chip.setText(chip)
            self.status_chip.setTextColor(_color(color))
            self.status_view.setText(
                "包名 %s · SDK %s\nadmin=%s owner=%s can_manage=%s\n授权：owner=%s admin=%s\n组件 %s" % (
                    payload.get("package"), payload.get("sdk"),
                    payload.get("is_admin"), payload.get("is_device_owner"),
                    payload.get("can_manage"),
                    auth.get("owner"), auth.get("admin"),
                    payload.get("admin_component")))
        except Exception as error:
            _log("render status", error)

    def on_status(self):
        self._run("status", self._render_status_now)

    def on_clear_log(self):
        del _LOG[:]
        self.render_log()

    # ---------------- 应用控制
    def on_hide(self):
        pkg = self._value(self.pkg_input)
        self._job("hide", _admin().hide, pkg)

    def on_unhide(self):
        pkg = self._value(self.pkg_input)
        self._job("unhide", _admin().unhide, pkg)

    def on_suspend(self):
        pkg = self._value(self.pkg_input)
        self._job("suspend", _admin().suspend, pkg)

    def on_unsuspend(self):
        pkg = self._value(self.pkg_input)
        self._job("unsuspend", _admin().unsuspend, pkg)

    def on_is_hidden(self):
        pkg = self._value(self.pkg_input)
        self._job("is_hidden", _admin().is_hidden, pkg)

    def on_is_suspended(self):
        pkg = self._value(self.pkg_input)
        self._job("is_suspended", _admin().is_suspended, pkg)

    # ---------------- 返回键
    def _on_key(self, _view, key_code, event):
        """返回键：二级页先回主界面；主界面把按键交还 Activity 默认退出。"""
        from android.view import KeyEvent

        if int(key_code) != int(KeyEvent.KEYCODE_BACK):
            return False
        if int(event.getAction()) == int(KeyEvent.ACTION_DOWN):
            self._back_down = self.handle_back()
            _note("back-key", "page=%s consumed=%s" % (_VIEW_STATE.get("page"), self._back_down), ok=True)
        return bool(self._back_down)

    def handle_back(self):
        """返回上一界面：二级页回主界面；主界面返回 False 由 Activity 关页面。"""
        now = time.time()
        if now - self._back_stamp < 0.15:  # 按键回调与系统回调可能同时到达，去重
            return True
        self._back_stamp = now
        if _VIEW_STATE.get("page") != "apps":
            return False
        self._show_main()
        return True

    def on_back_invoked(self):
        """API 33+ 系统返回回调：主界面自己关页面，避免手势返回无响应。"""
        _note("back-invoked", "page=%s" % _VIEW_STATE.get("page"), ok=True)
        if self.handle_back():
            return
        try:
            self.context.finish()
        except Exception as error:
            _log("back finish", error)

    # ---------------- 应用管理（二级页）
    def on_open_apps(self):
        self._show_apps()

    def _show_main(self):
        _VIEW_STATE["page"] = "main"
        self.apps_epoch += 1  # 作废仍在跑的扫描批次，避免回到主界面后继续写旧行
        try:
            self.root.removeAllViews()
            self.root.addView(self.home_view)
            self.root.requestFocus()
        except Exception as error:
            _log("show main", error)

    def _show_apps(self):
        from android.widget import CheckBox, LinearLayout, ScrollView

        context = self.context
        page = LinearLayout(context)
        page.setOrientation(LinearLayout.VERTICAL)
        page.setBackgroundColor(_color(_PAGE_BG))
        page.setLayoutParams(LinearLayout.LayoutParams(-1, -1))
        self.apps_page = page

        scroll = ScrollView(context)
        scroll.setLayoutParams(LinearLayout.LayoutParams(-1, -1))
        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 10), _dp(context, 6), _dp(context, 10), _dp(context, 12))
        scroll.addView(box)

        # 唯一置顶悬浮的一行：总数 + 当前显示数 + 最近一次操作反馈
        from android.text import TextUtils as _TextUtils
        self.pin_view = self._text("正在读取应用列表…", 11, _MUTED, True)
        self.pin_view.setSingleLine(True)
        self.pin_view.setEllipsize(_TextUtils.TruncateAt.END)
        self.pin_view.setBackgroundColor(_color(_BAR_BG))
        self.pin_view.setPadding(_dp(context, 10), _dp(context, 4),
                                 _dp(context, 10), _dp(context, 4))
        page.addView(self.pin_view)
        page.addView(scroll)
        self.result_note = ""
        self.result_bad = False

        self._apps = []
        self.app_rows = []
        self.app_query = ""
        self.apps_done = 0
        self.apps_total = 0
        self.app_scopes = list(getattr(self, "app_scopes", []) or [])
        self.app_states = list(getattr(self, "app_states", []) or [])
        self.sort_key = getattr(self, "sort_key", "pkg")
        self.sort_desc = getattr(self, "sort_desc", False)
        _VIEW_STATE["page"] = "apps"
        _install_back_invoked(self, context)  # 进入二级页时再注册一次，确保窗口已挂接

        head = self._row(2)
        head.addView(self._mini_button("返回", self._show_main, _SOFT, _INK, 54))
        title = self._text("应用管理", 17, _INK, True)
        title.setPadding(_dp(context, 10), 0, 0, 0)
        head.addView(title)
        self.apps_count = self._text("准备中…", 11, _MUTED)
        head.addView(self._spacer(self.apps_count))
        head.addView(self._mini_button("刷新", self.refresh_apps, _ACCENT, "#FFFFFF", 54))
        box.addView(head)

        tools = self._row(6)
        self.search_input = self._input("搜索名称 / 包名", "", weight=1.0)
        self.search_input.addTextChangedListener(_textwatch_class()(self.on_search))
        listener = getattr(self, "_key_listener", None)
        if listener is not None:
            # 搜索框会抢焦点，它必须自己也有返回键监听
            self.search_input.setOnKeyListener(listener)
        tools.addView(self.search_input)
        self.icon_check = CheckBox(context)
        self.icon_check.setText("原始图标")
        self.icon_check.setTextSize(12.0)
        self.icon_check.setTextColor(_color(_INK))
        self.icon_check.setChecked(_show_icons(context))
        self.icon_check.setOnCheckedChangeListener(_check_class()(self.on_toggle_icons))
        tools.addView(self.icon_check)
        box.addView(tools)

        scope_row = self._row(6)
        self.scope_buttons = {}
        for key, text in (("all", "全部"), ("system", "系统"), ("user", "普通"),
                          ("disabled", "已停用"), ("frozen", "已冻结")):
            button = self._mini_button(text, lambda k=key: self.on_filter(k), _SOFT, _INK, 56)
            self.scope_buttons[key] = button
            scope_row.addView(button)
        box.addView(scope_row)

        sort_row = self._row(6)
        self.sort_buttons = {}
        for key, text in (("label", "名字"), ("pkg", "包名"), ("size", "大小"),
                          ("install", "装时间"), ("update", "更时间")):
            button = self._mini_button(text, lambda k=key: self.on_sort(k), _SOFT, _INK, 56)
            self.sort_buttons[key] = button
            sort_row.addView(button)
        self.dir_button = self._mini_button("↓", self.on_sort_dir, _SOFT, _INK, 30)
        sort_row.addView(self.dir_button)
        box.addView(sort_row)
        self._paint_scope()
        self._paint_sort()

        self.rows_rendered = 0
        self.apps_list = LinearLayout(context)
        self.apps_list.setOrientation(LinearLayout.VERTICAL)
        self.apps_list.setLayoutParams(LinearLayout.LayoutParams(-1, -2))
        box.addView(self.apps_list)

        # 分页：只有滚动到底才追加下一页，避免一次建 300 行把主线程卡死
        self.footer = self._wide_button("加载更多", self._append_page)
        box.addView(self.footer)
        self.apps_scroll = scroll
        try:
            scroll.setOnScrollChangeListener(_scroll_class()(self._on_scroll))
        except BaseException as error:
            _log("scroll listener", error)

        self.root.removeAllViews()
        self.root.addView(page)
        self.root.requestFocus()
        self.refresh_apps()

    def refresh_apps(self):
        try:
            self.result_note = ""
            self.result_bad = False
            self.pin_view.setText("正在读取应用列表…")
            self.apps_count.setText("加载中…")
            self.apps_list.removeAllViews()
        except Exception as error:
            _log("refresh label", error)
        self._apps = []
        self.apps_done = 0
        self.apps_total = 0
        self.rows_rendered = 0
        self.apps_epoch += 1  # 新批次号：之前未跑完的扫描不得再写列表
        try:
            self.apps_list.removeAllViews()
            self.footer.setText("加载更多")
        except Exception as error:
            _log("refresh reset", error)

        def worker():
            epoch = self.apps_epoch
            pm = self.context.getPackageManager()
            try:
                raw = _java_list(pm.getInstalledApplications(0))
            except BaseException as error:
                _note("apps", "读取应用列表失败", ok=False, detail=str(error)[:300])
                raw = []
            try:
                raw.sort(key=lambda info: str(info.packageName).lower())
            except BaseException as error:
                _log("sort apps", error)
            self.apps_total = len(raw)
            frozen = _frozen_packages(raw)
            _post(self._render_progress)
            batch = []
            for info in raw:
                if epoch != self.apps_epoch:
                    return
                item = self._app_info(info, pm)
                self.apps_done += 1
                if item is not None:
                    item["frozen"] = item["pkg"] in frozen
                    self._apps.append(item)
                    batch.append(item)
                if len(batch) >= 4:
                    chunk = batch
                    batch = []
                    _post(lambda c=chunk, e=epoch: self._append_rows(c, e))
                if self.apps_done % 20 == 0:
                    _post(self._render_progress)
            if epoch != self.apps_epoch:
                return
            if batch:
                chunk = batch
                _post(lambda c=chunk, e=epoch: self._append_rows(c, e))
            _post(lambda e=epoch: self._apply_view(e))
            _note("apps", "扫描完成 %d 个应用" % len(self._apps), ok=True)
            _post(self.render_log)

        threading.Thread(target=worker, name="dpm-apps", daemon=True).start()

    def _app_info(self, info, pm):
        pkg = "?"
        try:
            pkg = str(info.packageName)
            try:
                label = str(info.loadLabel(pm))
            except BaseException:
                label = pkg
            version_name, version_code = "", 0
            first_install, last_update = 0, 0
            try:
                pi = pm.getPackageInfo(pkg, 0)
                version_name = str(pi.versionName or "")
                version_code = int(pi.versionCode)
                first_install = int(pi.firstInstallTime or 0)
                last_update = int(pi.lastUpdateTime or 0)
            except BaseException as error:
                _note("appinfo:" + pkg, "读取版本信息失败", ok=False, detail=str(error)[:160])
            source = str(info.sourceDir or "")
            try:
                size = os.path.getsize(source)
            except Exception:
                size = 0
            try:
                system = bool(info.flags & 1)
            except Exception:
                system = False
            return {
                "pkg": pkg,
                "label": label,
                "ver": version_name,
                "vercode": version_code,
                "size": size,
                "system": system,
                "enabled": bool(info.enabled),
                "target": int(info.targetSdkVersion),
                "uid": int(info.uid),
                "apk": source,
                "install": first_install,
                "update": last_update,
                "frozen": False,
            }
        except BaseException as error:
            _note("app:" + pkg, "读取应用信息失败", ok=False, detail=str(error)[:200])
            return None

    def _render_progress(self):
        """刷新顶部悬浮行：总数 + 当前显示数 + 最近一次操作反馈。"""
        if self._closed:
            return
        try:
            total = len(self._sorted_list())
            showing = getattr(self, "rows_rendered", 0)
            if self.apps_total and self.apps_done < self.apps_total:
                head = "共 %d 个应用，当前显示 %d 个（扫描中 %d/%d）" % (
                    total, showing, self.apps_done, self.apps_total)
            else:
                head = "共 %d 个应用，当前显示 %d 个" % (total, showing)
            note = getattr(self, "result_note", "")
            text = head + ("  ｜【%s】" % note if note else "")
            self.pin_view.setText(text[:160])
            self.pin_view.setTextColor(_color(_BAD if getattr(self, "result_bad", False) else _MUTED))
            try:
                self.apps_count.setText("%d 个" % total)
            except Exception:
                pass
        except Exception as error:
            _log("render progress", error)

    def _match(self, item):
        query = (self.app_query or "").strip().lower()
        if query and query not in item["label"].lower() and query not in item["pkg"].lower():
            return False
        scopes = getattr(self, "app_scopes", [])
        if "system" in scopes and not item["system"]:
            return False
        if "user" in scopes and item["system"]:
            return False
        states = getattr(self, "app_states", [])
        if "disabled" in states and item.get("enabled", True):
            return False
        if "frozen" in states and not item.get("frozen"):
            return False
        return True

    def _append_rows(self, chunk, epoch=None):
        """扫描过程中流式追加；只填满首页，剩余交给分页，保证主线程不吃满。"""
        if self._closed or getattr(self, "apps_list", None) is None:
            return
        if epoch is not None and epoch != self.apps_epoch:
            return
        for item in chunk:
            if not self._match(item):
                continue
            if self.rows_rendered >= _PAGE_SIZE:
                break
            try:
                self.apps_list.addView(self._app_row(item))
                self.rows_rendered += 1
            except BaseException as error:
                _note("row:" + str(item.get("pkg")), "构建应用行失败", ok=False,
                      detail=str(error)[:200])
        self._render_progress()
        self._update_footer()

    def _sorted_list(self):
        apps = [item for item in list(self._apps) if self._match(item)]
        key = getattr(self, "sort_key", "pkg")
        desc = bool(getattr(self, "sort_desc", False))
        try:
            if key == "label":
                apps.sort(key=lambda a: a["label"].lower(), reverse=desc)
            elif key == "pkg":
                apps.sort(key=lambda a: a["pkg"].lower(), reverse=desc)
            else:
                apps.sort(key=lambda a: a.get(key, 0) or 0, reverse=desc)
        except Exception as error:
            _log("sort apps", error)
        return apps

    def _append_page(self):
        """追加一页；每次最多 _PAGE_SIZE 行，滚动到底由 _on_scroll 自动触发。"""
        if self._closed or getattr(self, "apps_list", None) is None:
            return
        try:
            data = self._sorted_list()
            start = self.rows_rendered
            end = min(len(data), start + _PAGE_SIZE)
            for item in data[start:end]:
                try:
                    self.apps_list.addView(self._app_row(item))
                    self.rows_rendered += 1
                except BaseException as error:
                    _note("row:" + str(item.get("pkg")), "构建应用行失败", ok=False,
                          detail=str(error)[:200])
        except Exception as error:
            _log("append page", error)
        self._update_footer()

    def _apply_view(self, epoch=None):
        """筛选/排序/扫描完成后重建首页，不重建全部行。"""
        if self._closed or getattr(self, "apps_list", None) is None:
            return
        if epoch is not None and epoch != self.apps_epoch:
            return
        try:
            self.apps_list.removeAllViews()
            self.rows_rendered = 0
        except Exception as error:
            _log("apply view", error)
        self._append_page()
        self._render_progress()

    def _rebuild_rows(self):
        self._apply_view()

    def _update_footer(self):
        try:
            total = len(self._sorted_list())
            if self.rows_rendered >= total:
                self.footer.setText("已显示全部 %d 个应用" % total)
                self.footer.setClickable(False)
            else:
                self.footer.setText("加载更多（%d/%d）" % (self.rows_rendered, total))
                self.footer.setClickable(True)
        except Exception as error:
            _log("update footer", error)

    def _on_scroll(self, y):
        try:
            if getattr(self, "apps_list", None) is None:
                return
            total = len(self._sorted_list())
            if self.rows_rendered >= total:
                return
            child = self.apps_scroll.getChildAt(0)
            if child is None:
                return
            viewport = self.apps_scroll.getHeight()
            bottom = child.getMeasuredHeight() - viewport
            if y >= bottom - 400:
                self._append_page()
        except BaseException as error:
            _log("on scroll", error)

    def _paint_scope(self):
        scopes = getattr(self, "app_scopes", [])
        states = getattr(self, "app_states", [])
        for key, button in getattr(self, "scope_buttons", {}).items():
            if key == "all":
                active = not scopes and not states
            elif key in ("system", "user"):
                active = key in scopes
            else:
                active = key in states
            try:
                button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 8))
                button.setTextColor(_color("#FFFFFF" if active else _INK))
            except Exception as error:
                _log("paint scope", error)

    def _paint_sort(self):
        key_now = getattr(self, "sort_key", "pkg")
        for key, button in getattr(self, "sort_buttons", {}).items():
            active = key == key_now
            try:
                button.setBackground(_rounded(self.context, _ACCENT if active else _SOFT, 8))
                button.setTextColor(_color("#FFFFFF" if active else _INK))
            except Exception as error:
                _log("paint sort", error)
        try:
            self.dir_button.setText("↓" if getattr(self, "sort_desc", False) else "↑")
        except Exception as error:
            _log("paint dir", error)

    def on_filter(self, key):
        """筛选多选：全部清空范围；系统+普通等价全部；已停用/已冻结可叠加。"""
        if key == "all":
            self.app_scopes = []
            self.app_states = []
        elif key in ("system", "user"):
            scopes = list(getattr(self, "app_scopes", []))
            if key in scopes:
                scopes.remove(key)
            else:
                scopes.append(key)
            self.app_scopes = [] if len(scopes) >= 2 else scopes
        else:
            states = list(getattr(self, "app_states", []))
            if key in states:
                states.remove(key)
            else:
                states.append(key)
            self.app_states = states
        self._paint_scope()
        self._apply_view()

    def on_sort(self, key):
        self.sort_key = key
        self.sort_desc = key in ("size", "install", "update")
        self._paint_sort()
        self._apply_view()

    def on_sort_dir(self):
        self.sort_desc = not bool(getattr(self, "sort_desc", False))
        self._paint_sort()
        self._apply_view()

    def _app_row(self, item):
        from android.text import TextUtils
        from android.view import Gravity
        from android.widget import LinearLayout

        card = LinearLayout(self.context)
        card.setOrientation(LinearLayout.HORIZONTAL)
        card.setBackground(_rounded(self.context, _BAR_BG, 12))
        card.setPadding(_dp(self.context, 8), _dp(self.context, 8),
                        _dp(self.context, 8), _dp(self.context, 8))
        params = LinearLayout.LayoutParams(-1, -2)
        params.setMargins(0, 0, 0, _dp(self.context, 6))
        card.setLayoutParams(params)

        icon = self._icon_slot()
        card.addView(icon)
        if _show_icons(self.context):
            self._load_icon(item["pkg"], icon)

        info = LinearLayout(self.context)
        info.setOrientation(LinearLayout.VERTICAL)
        info.setPadding(_dp(self.context, 8), 0, _dp(self.context, 6), 0)
        info.setLayoutParams(LinearLayout.LayoutParams(0, -2, 1.0))

        label = item["label"] + ("（系统）" if item["system"] else "")
        info.addView(self._text(label, 13, _INK, True))
        info.addView(self._text(item["pkg"], 10, _MUTED))
        info.addView(self._text("v%s(%s) · %s · target %s · %s%s" % (
            item["ver"] or "?", item["vercode"], _fmt_size(item["size"]),
            item["target"], "启用" if item["enabled"] else "已停用",
            " · 已冻结" if item.get("frozen") else ""), 10, _MUTED))
        info.addView(self._text("装 %s · 更 %s · uid %s" % (
            _fmt_time(item["install"]), _fmt_time(item["update"]), item["uid"]), 10, _MUTED))
        apk_view = self._text("apk " + item["apk"], 9, _MUTED)
        apk_view.setSingleLine(True)
        apk_view.setEllipsize(TextUtils.TruncateAt.MIDDLE)
        info.addView(apk_view)
        card.addView(info)

        actions = LinearLayout(self.context)
        actions.setOrientation(LinearLayout.VERTICAL)
        actions.setGravity(Gravity.CENTER_HORIZONTAL)
        pkg = item["pkg"]
        actions.addView(self._mini_button("启用", lambda p=pkg: self.on_app_unhide(p), _SOFT, _OK, 56))
        actions.addView(self._mini_button("禁用", lambda p=pkg: self.on_app_hide(p), _SOFT, _WARN, 56))
        actions.addView(self._mini_button("卸载", lambda p=pkg: self.on_app_uninstall(p), _SOFT, _BAD, 56))
        card.addView(actions)
        return card

    def _load_icon(self, pkg, view):
        bitmap = _ICON_CACHE.get(pkg)
        if bitmap is not None:
            try:
                view.setImageBitmap(bitmap)
            except Exception as error:
                _log("icon cache", error)
            return
        _enqueue_icon(pkg, self.context, view)

    def on_search(self, text):
        self.app_query = text or ""
        if getattr(self, "apps_list", None) is None:
            return
        self._rebuild_rows()

    def on_toggle_icons(self, checked):
        ok = _set_show_icons(self.context, checked)
        _note("icons", "显示原始图标=%s" % bool(checked), ok=ok)
        _post(self.render_log)
        if getattr(self, "apps_list", None) is not None:
            self._rebuild_rows()

    def on_app_unhide(self, pkg):
        self._job("启用:" + pkg, _admin().unhide, pkg, after=self._after_hidden)

    def on_app_hide(self, pkg):
        self._job("禁用:" + pkg, _admin().hide, pkg, after=self._after_hidden)

    def _after_hidden(self, payload):
        """冻结/解冻成功后同步本地标记；「已冻结」筛选下立即重排，避免残留行。"""
        try:
            if not (isinstance(payload, dict) and payload.get("ok")):
                return
            pkg = payload.get("package")
            for item in self._apps:
                if item["pkg"] == pkg:
                    item["frozen"] = bool(payload.get("hidden"))
            self._apply_view()
        except Exception as error:
            _log("after hidden", error)

    def on_app_uninstall(self, pkg):
        def second():
            def do():
                self._job("卸载:" + pkg, _admin().uninstall, pkg)

            _confirm(self.context, "再次确认", "真的要卸载 %s 吗？数据会一并清除。" % pkg,
                     do, "卸载")

        _confirm(self.context, "卸载应用", "即将卸载 %s，是否继续？" % pkg, second, "继续")

    # ---------------- 权限
    def on_grant(self):
        self._job("grant", _admin().grant, self._value(self.perm_pkg_input),
                  self._value(self.perm_input))

    def on_deny(self):
        self._job("deny", _admin().deny, self._value(self.perm_pkg_input),
                  self._value(self.perm_input))

    def on_reset_permission(self):
        self._job("reset_permission", _admin().reset_permission,
                  self._value(self.perm_pkg_input), self._value(self.perm_input))

    def on_permission_state(self):
        self._job("permission_state", _admin().permission_state,
                  self._value(self.perm_pkg_input), self._value(self.perm_input))

    def on_policy(self, policy):
        self._job("set_permission_policy", _admin().set_permission_policy, policy)

    # ---------------- 安装卸载
    def on_install(self):
        path = self._value(self.path_input)
        self._job("install", _admin().install, path)

    def on_uninstall(self):
        pkg = self._value(self.pkg_input)
        self._job("uninstall", _admin().uninstall, pkg)

    def on_block_uninstall(self, blocked):
        pkg = self._value(self.pkg_input)
        self._job("block_uninstall", _admin().block_uninstall, pkg, blocked)

    def on_is_uninstall_blocked(self):
        pkg = self._value(self.pkg_input)
        self._job("is_uninstall_blocked", _admin().is_uninstall_blocked, pkg)

    # ---------------- 设备控制
    def on_lock(self):
        self._job("lock", _admin().lock)

    def on_reboot(self):
        def go():
            self._job("reboot", _admin().reboot)
        _confirm(self.context, "重启设备", "确认立即重启这台设备？", go)

    def on_wipe(self):
        confirm = self._value(self.wipe_input)

        def go():
            self._job("wipe", _admin().wipe, confirm)

        _confirm(self.context, "恢复出厂", "将清空所有数据，DO 也随之消失，确定继续？", go, "恢复出厂")

    # ---------------- 系统 UI
    def on_ui(self, method, flag):
        fn = getattr(_admin(), method)
        self._job(method, fn, flag)

    # ---------------- Kiosk
    def on_kiosk_set(self):
        packages = [item.strip() for item in self._value(self.kiosk_input).split(",") if item.strip()]
        self._job("set_lock_task_packages", _admin().set_lock_task_packages, packages)

    def on_kiosk_check(self):
        pkg = self._value(self.kiosk_input).split(",")[0].strip()
        self._job("is_lock_task_permitted", _admin().is_lock_task_permitted, pkg)

    def on_kiosk_clear(self):
        self._job("clear_lock_task_packages", _admin().clear_lock_task_packages)

    def on_kiosk_features(self):
        value = self._value(self.feature_input) or "0"
        try:
            bitmask = int(value)
        except ValueError:
            bitmask = 0
        self._job("set_lock_task_features", _admin().set_lock_task_features, bitmask)

    # ---------------- 用户限制
    def on_restriction(self, disabled):
        key = self._value(self.restr_input)
        self._job("set_user_restriction", _admin().set_user_restriction, key, disabled)

    def on_restrictions(self):
        self._job("user_restrictions", _admin().user_restrictions)

    # ---------------- Settings
    def on_setting(self, kind):
        key = self._value(self.gkey_input)
        value = self._value(self.gval_input)
        fn = _admin().set_global if kind == "global" else _admin().set_secure
        self._job("set_" + kind, fn, key, value)

    # ---------------- 密码策略
    def on_pwd_min(self):
        raw = self._value(self.pwd_input) or "0"
        try:
            length = int(raw)
        except ValueError:
            length = 0
        self._job("set_password_min_length", _admin().set_password_min_length, length)

    def on_pwd_complexity(self, complexity):
        self._job("set_required_password_complexity",
                  _admin().set_required_password_complexity, complexity)

    def on_lock_info(self):
        self._job("set_lock_screen_info", _admin().set_lock_screen_info,
                  self._value(self.info_input))

    # ---------------- 网络 / 其它
    def on_flag(self, method, flag):
        fn = getattr(_admin(), method)
        self._job(method, fn, flag)

    def on_vpn_set(self):
        self._job("set_always_on_vpn", _admin().set_always_on_vpn,
                  self._value(self.vpn_input), True)

    def on_vpn_clear(self):
        self._job("clear_always_on_vpn", _admin().clear_always_on_vpn)

    def on_wifi_mac(self):
        self._job("wifi_mac", _admin().wifi_mac)

    def on_bug_report(self):
        self._job("request_bug_report", _admin().request_bug_report)

    # ---------------- 反射
    def on_reflect(self):
        method = self._value(self.method_input)
        raw_args = self._value(self.args_input)
        raw_types = self._value(self.types_input)
        args = [item.strip() for item in raw_args.split(",") if item.strip() != ""]
        types = [item.strip() for item in raw_types.split(",") if item.strip() != ""]
        kwargs = {"types": types} if types else {}
        self._job("call:" + method, _admin().call, method, *args, **kwargs)

    def dispose(self):
        self._closed = True


# ---------------------------------------------------------------- 入口

def _install_back_handler(page):
    """返回键挂到内容根视图：根视图自己持有焦点，按键先经过它（子视图有焦点时不会冒泡到父视图）。"""
    try:
        root = page.root
        listener = _key_class()(page._on_key)
        page._key_listener = listener
        root.setFocusable(True)
        root.setFocusableInTouchMode(True)
        root.setOnKeyListener(listener)
        root.requestFocus()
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

            def onBackStarted(self, _event):
                pass

            def onBackProgressed(self, _event):
                pass

            def onBackCancelled(self):
                pass

        proxy = BackInvokedProxy(page.on_back_invoked)
        page._back_callback = proxy

        def register():
            try:
                dispatcher = context.getOnBackInvokedDispatcher()
                if dispatcher is None:
                    _note("back register", "dispatcher=None", ok=False)
                    return
                dispatcher.registerOnBackInvokedCallback(
                    int(dispatcher_cls.PRIORITY_OVERLAY), proxy)
                page._back_dispatcher = dispatcher
                _note("back register", "priority=overlay", ok=True)
            except BaseException as error:
                _log("back register", error)

        register()
        _post(register)  # onCreate 期间窗口可能还未挂接，onCreate 返回后再注册一次兜底
    except Exception as error:
        _log("install back invoked", error)


def build_view(context):
    """FeedbackActivity.onCreate 主线程调用：只建 View，状态查询在后台。"""
    page = _Page(context)
    _ACTIVE.clear()
    _ACTIVE["page"] = page
    _note("build_view", "page=%s" % _VIEW_STATE.get("page"), ok=True)
    page.render_log()
    _install_back_handler(page)
    _install_back_invoked(page, context)
    if _VIEW_STATE.get("page") == "apps":
        # Activity 被系统重建（如包变更触发的配置变化）时，回到之前停留的二级页
        page._show_apps()
    else:
        page.on_status()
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


def shortcut_open(application_context, args="{}"):
    """桌面图标目标：后台线程拉起 FeedbackActivity 的 feature_dpm 页面。

    ShortcutActionActivity 调用签名是 func(applicationContext, argsJson)，没有 Activity，
    所以必须自己拼 Intent 并加 FLAG_ACTIVITY_NEW_TASK。
    """
    try:
        label = "DPM"
        try:
            payload = json.loads(args) if isinstance(args, str) else (args or {})
            if isinstance(payload, dict) and str(payload.get("label") or "").strip():
                label = str(payload.get("label")).strip()
        except Exception:
            pass
        from android.content import Intent
        from android.net import Uri
        from com.kingzcheung.xime.ui.feedback import FeedbackActivity

        intent = Intent(application_context, FeedbackActivity)
        intent.setData(Uri.parse("xime://feature/feature_dpm"))
        # CLEAR_TASK：热更新后强制重建页面，否则会复用上一次的旧 View
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_CLEAR_TASK))
        intent.putExtra("python_module", "feature_dpm")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        _note("shortcut_open", args, ok=True, detail="已拉起 feature_dpm 页面")
        return "opened"
    except BaseException as exc:
        _note("shortcut_open", args, ok=False, detail=str(exc))
        return "error: %s: %s" % (type(exc).__name__, exc)


def status():
    """RPC：只读当前 DPM 授权状态。"""
    payload = _call("status", _admin().status)
    return json.dumps(payload, ensure_ascii=False)


def log_text():
    """RPC：读取最近日志（纯文本）。"""
    return "\n".join("%s %s %s %s" % (item["ts"], "OK" if item["ok"] else "ERR",
                                      item["op"], item["args"]) for item in _LOG[-60:])
