"""安全键盘演示页：全部界面元素由 Python 调用 Android 原生控件绘制。

界面参照安装应用时的锁屏密码弹窗 + 安全键盘截图：
上方安装页、中间密码弹窗（6 个圆点）、底部 4x3 安全键盘。
只做界面与点击反馈，不校验真实密码。

约束沿用 feature_feedback.py：
- build_view 在主线程执行，只建 View，不做耗时操作；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- dynamic_proxy 类全进程只建一次并缓存。
"""
import json
import os
import threading
import time

_PROXIES = {}
_STATE_LOCK = threading.RLock()

_PAGE_BG = "#FFFFFF"
_TITLE = "#111114"
_MUTED = "#6C6C72"
_LINE = "#E6E6EA"
_ACCENT = "#2F6BEA"

_DOT_RING = "#C9C9CE"
_DOT_FILL = "#1B1B1E"
_HINT = "#55555C"

_KEY_BG = "#F4F4F8"
_KEY_SIDE_BG = "#ECECF1"
_KEY_PRESS = "#DADAE2"
_KEY_TEXT = "#17171A"

_DIALOG_BG = "#FFFFFF"
_CANCEL_BG = "#EFEFF3"
_BANNER_BG = "#E9F2FF"
_BANNER_TILE = "#D9E8FF"
_BANNER_STRIP = "#4A78E8"

_PASSWORD_FILE = "secure_keyboard_password.jsonl"


def _dp(context, value):
    return int(value * context.getResources().getDisplayMetrics().density + 0.5)


def _color(value):
    from android.graphics import Color
    return Color.parseColor(value)


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    try:
        from android.util import Log
        Log.e("xime-secure-keyboard", detail[:500])
    except Exception:
        print(detail[:500])


def _click_class():
    cls = _PROXIES.get("click")
    if cls is None:
        from android.view import View
        from java import dynamic_proxy

        class OnClickProxy(dynamic_proxy(View.OnClickListener)):
            def __init__(self, fn=None):
                super().__init__()
                self.fn = fn

            def onClick(self, view):
                if self.fn is not None:
                    try:
                        self.fn()
                    except BaseException as error:
                        _log("click", error)

        cls = _PROXIES["click"] = OnClickProxy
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
                if self.fn is None:
                    return False
                try:
                    return bool(self.fn(view, event))
                except BaseException as error:
                    _log("touch", error)
                    return False

        cls = _PROXIES["touch"] = OnTouchProxy
    return cls


def _rounded(context, color, radius_dp, stroke_color=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(color))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke_color is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke_color))
    return drawable


def _dot_drawable(context, filled):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.OVAL)
    if filled:
        drawable.setColor(_color(_DOT_FILL))
    else:
        drawable.setColor(_color("#00000000"))
        drawable.setStroke(_dp(context, 1.2), _color(_DOT_RING))
    return drawable


def _password_path(context):
    try:
        import runtime_pip
        base_dir = runtime_pip.FILES_DIR
    except Exception:
        base_dir = context.getFilesDir().getAbsolutePath()
    return os.path.join(base_dir, _PASSWORD_FILE)


def _save_password(context, digits):
    text = "".join(digits)
    path = _password_path(context)
    record = {
        "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "password": text,
    }
    try:
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        print("[secure-keyboard] password saved: %s" % text)
    except Exception as error:
        _log("save password", error)
    return path


def read_passwords(limit=20):
    """读取已保存的密码记录，供 RPC 查看。"""
    import runtime_pip
    path = os.path.join(runtime_pip.FILES_DIR, _PASSWORD_FILE)
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as stream:
        lines = stream.read().splitlines()[-limit:]
    records = []
    for line in lines:
        try:
            records.append(json.loads(line))
        except Exception:
            pass
    return records


def _finish_after_save(context):
    try:
        context.finish()
    except Exception as error:
        _log("finish", error)


def _style_window(context):
    """把状态栏/导航栏改成白底深色图标，贴近截图观感。"""
    try:
        from android.os import Build
        window = context.getWindow()
        window.setStatusBarColor(_color("#FFFFFF"))
        window.setNavigationBarColor(_color("#FFFFFF"))
        decor = window.getDecorView()
        flags = int(decor.getSystemUiVisibility())
        if int(Build.VERSION.SDK_INT) >= 23:
            flags |= 0x00002000  # SYSTEM_UI_FLAG_LIGHT_STATUS_BAR
        if int(Build.VERSION.SDK_INT) >= 26:
            flags |= 0x00000010  # SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR
        decor.setSystemUiVisibility(flags)
    except Exception as error:
        _log("style window", error)


def _press_feedback(normal, pressed):
    from android.view import MotionEvent

    def handle(view, event):
        action = event.getAction()
        if action == MotionEvent.ACTION_DOWN:
            view.setBackground(pressed)
        elif action in (MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL):
            view.setBackground(normal)
        return False

    return handle


def _key(context, label, size, action=None, side=False):
    from android.graphics import Typeface
    from android.view import Gravity
    from android.widget import TextView

    view = TextView(context)
    view.setText(label)
    view.setTextSize(size)
    view.setTextColor(_color(_KEY_TEXT))
    view.setGravity(Gravity.CENTER)
    view.setTypeface(Typeface.DEFAULT, Typeface.NORMAL)
    view.setIncludeFontPadding(False)
    normal = _rounded(context, _KEY_SIDE_BG if side else _KEY_BG, 6)
    pressed = _rounded(context, _KEY_PRESS, 6)
    view.setBackground(normal)
    view.setClickable(True)
    view.setOnTouchListener(_touch_class()(_press_feedback(normal, pressed)))
    if action is not None:
        view.setOnClickListener(_click_class()(action))
    return view


def _refresh_dots(context, state):
    digits = state["digits"]
    for index, dot in enumerate(state["dots"]):
        dot.setBackground(_dot_drawable(context, index < len(digits)))


def _append_digit(context, state, digit):
    with _STATE_LOCK:
        if len(state["digits"]) >= len(state["dots"]):
            return
        state["digits"].append(str(digit))
        complete = len(state["digits"]) == len(state["dots"])
    _refresh_dots(context, state)
    if complete:
        _save_password(context, state["digits"])
        _finish_after_save(context)


def _remove_digit(context, state):
    with _STATE_LOCK:
        if not state["digits"]:
            return
        state["digits"].pop()
    _refresh_dots(context, state)


def _confirm(context, state):
    from android.widget import Toast
    filled = len(state["digits"])
    if filled >= len(state["dots"]):
        Toast.makeText(context, "密码已输入，等待验证", Toast.LENGTH_SHORT).show()
    else:
        Toast.makeText(context, "请输入 6 位密码", Toast.LENGTH_SHORT).show()


def _build_dialog(context, state):
    from android.view import Gravity, ViewGroup
    from android.widget import LinearLayout, TextView

    match = ViewGroup.LayoutParams.MATCH_PARENT
    wrap = ViewGroup.LayoutParams.WRAP_CONTENT

    card = LinearLayout(context)
    card.setOrientation(LinearLayout.VERTICAL)
    card.setBackground(_rounded(context, _DIALOG_BG, 18))
    card.setPadding(_dp(context, 20), _dp(context, 22), _dp(context, 20), _dp(context, 18))
    card.setElevation(float(_dp(context, 10)))
    card.setClickable(True)

    dots_row = LinearLayout(context)
    dots_row.setOrientation(LinearLayout.HORIZONTAL)
    dots_row.setGravity(Gravity.CENTER)
    for _ in range(6):
        dot = TextView(context)
        dot.setBackground(_dot_drawable(context, False))
        params = LinearLayout.LayoutParams(_dp(context, 13), _dp(context, 13))
        params.leftMargin = _dp(context, 12)
        params.rightMargin = _dp(context, 12)
        dots_row.addView(dot, params)
        state["dots"].append(dot)
    card.addView(dots_row, LinearLayout.LayoutParams(match, wrap))

    hint = TextView(context)
    hint.setText("输入锁屏密码继续") #安装应用
    hint.setTextSize(14)
    hint.setTextColor(_color(_HINT))
    hint.setGravity(Gravity.CENTER)
    hint.setIncludeFontPadding(False)
    hint_params = LinearLayout.LayoutParams(match, wrap)
    hint_params.topMargin = _dp(context, 16)
    card.addView(hint, hint_params)

    cancel = TextView(context)
    cancel.setText("取消")
    cancel.setTextSize(16)
    cancel.setTextColor(_color(_ACCENT))
    cancel.setGravity(Gravity.CENTER)
    cancel.setIncludeFontPadding(False)
    cancel.setBackground(_rounded(context, _CANCEL_BG, 12))
    cancel.setClickable(True)
    cancel.setOnClickListener(_click_class()(lambda: context.finish()))
    cancel_params = LinearLayout.LayoutParams(match, _dp(context, 46))
    cancel_params.topMargin = _dp(context, 18)
    card.addView(cancel, cancel_params)

    return card


def _build_keyboard(context, state):
    from android.view import Gravity, View, ViewGroup
    from android.widget import LinearLayout, TextView

    match = ViewGroup.LayoutParams.MATCH_PARENT
    wrap = ViewGroup.LayoutParams.WRAP_CONTENT

    panel = LinearLayout(context)
    panel.setOrientation(LinearLayout.VERTICAL)
    panel.setBackgroundColor(_color(_PAGE_BG))

    divider = View(context)
    divider.setBackgroundColor(_color(_LINE))
    panel.addView(divider, LinearLayout.LayoutParams(match, max(1, _dp(context, 0.6))))

    header = LinearLayout(context)
    header.setOrientation(LinearLayout.HORIZONTAL)
    header.setGravity(Gravity.CENTER_VERTICAL)
    header.setPadding(_dp(context, 16), 0, _dp(context, 10), 0)
    panel.addView(header, LinearLayout.LayoutParams(match, _dp(context, 44)))

    icon = TextView(context)
    icon.setText("\u2328")
    icon.setTextSize(18)
    icon.setTextColor(_color("#333338"))
    icon.setIncludeFontPadding(False)
    header.addView(icon, LinearLayout.LayoutParams(wrap, wrap))

    title = TextView(context)
    title.setText("安全键盘")
    title.setTextSize(16)
    title.setTextColor(_color(_TITLE))
    title.setIncludeFontPadding(False)
    title_params = LinearLayout.LayoutParams(wrap, wrap)
    title_params.leftMargin = _dp(context, 8)
    header.addView(title, title_params)

    spacer = View(context)
    header.addView(spacer, LinearLayout.LayoutParams(0, 1, 1.0))

    hide = TextView(context)
    hide.setText("\u2304")
    hide.setTextSize(18)
    hide.setTextColor(_color("#333338"))
    hide.setGravity(Gravity.CENTER)
    hide.setIncludeFontPadding(False)
    hide.setBackground(_rounded(context, "#FFFFFF", 9, "#DCDCE2", 1))
    hide.setClickable(True)
    header.addView(hide, LinearLayout.LayoutParams(_dp(context, 30), _dp(context, 30)))

    grid = LinearLayout(context)
    grid.setOrientation(LinearLayout.VERTICAL)
    grid.setBackgroundColor(_color(_PAGE_BG))
    grid.setPadding(_dp(context, 1), _dp(context, 1), _dp(context, 1), _dp(context, 3))
    panel.addView(grid, LinearLayout.LayoutParams(match, wrap))
    state["grid"] = grid

    rows = (
        ("1", "2", "3"),
        ("4", "5", "6"),
        ("7", "8", "9"),
        ("\u2713", "0", "\u232b"),
    )
    for row_index, labels in enumerate(rows):
        row = LinearLayout(context)
        row.setOrientation(LinearLayout.HORIZONTAL)
        row_params = LinearLayout.LayoutParams(match, _dp(context, 54))
        if row_index:
            row_params.topMargin = _dp(context, 1)
        grid.addView(row, row_params)

        for column, label in enumerate(labels):
            side = row_index == 3 and column in (0, 2)
            if label.isdigit():
                size = 26
                action = (lambda digit: lambda: _append_digit(context, state, digit))(label)
            elif label == "\u232b":
                size = 22
                action = lambda: _remove_digit(context, state)
            else:
                size = 23
                action = lambda: _confirm(context, state)
            key = _key(context, label, size, action, side)
            key_params = LinearLayout.LayoutParams(0, match, 1.0)
            key_params.leftMargin = _dp(context, 1)
            key_params.rightMargin = _dp(context, 1)
            row.addView(key, key_params)

    def toggle_grid():
        visible = grid.getVisibility() == View.VISIBLE
        grid.setVisibility(View.GONE if visible else View.VISIBLE)
        hide.setText("\u2303" if visible else "\u2304")

    hide.setOnClickListener(_click_class()(toggle_grid))

    return panel


def _build_page(context):
    from android.graphics import Typeface
    from android.view import Gravity, View, ViewGroup
    from android.widget import LinearLayout, TextView

    match = ViewGroup.LayoutParams.MATCH_PARENT
    wrap = ViewGroup.LayoutParams.WRAP_CONTENT

    page = LinearLayout(context)
    page.setOrientation(LinearLayout.VERTICAL)
    page.setBackgroundColor(_color(_PAGE_BG))

    banner = LinearLayout(context)
    banner.setOrientation(LinearLayout.VERTICAL)
    banner.setBackground(_rounded(context, _BANNER_BG, 16))
    banner.setPadding(_dp(context, 10), _dp(context, 8), _dp(context, 10), _dp(context, 8))
    banner_params = LinearLayout.LayoutParams(match, wrap)
    banner_params.setMargins(_dp(context, 14), _dp(context, 10), _dp(context, 14), 0)
    page.addView(banner, banner_params)

    tiles = LinearLayout(context)
    tiles.setOrientation(LinearLayout.HORIZONTAL)
    for _ in range(3):
        tile = TextView(context)
        tile.setBackground(_rounded(context, _BANNER_TILE, 10))
        tile_params = LinearLayout.LayoutParams(0, _dp(context, 68), 1.0)
        tile_params.setMargins(_dp(context, 3), 0, _dp(context, 3), 0)
        tiles.addView(tile, tile_params)
    banner.addView(tiles, LinearLayout.LayoutParams(match, wrap))

    strip = TextView(context)
    strip.setText("快速扫描生成免费二维码")
    strip.setTextSize(15)
    strip.setTextColor(_color("#FFFFFF"))
    strip.setGravity(Gravity.CENTER)
    strip.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
    strip.setBackground(_rounded(context, _BANNER_STRIP, 10))
    strip.setIncludeFontPadding(False)
    strip_params = LinearLayout.LayoutParams(match, _dp(context, 34))
    strip_params.topMargin = _dp(context, 8)
    banner.addView(strip, strip_params)

    app_row = LinearLayout(context)
    app_row.setOrientation(LinearLayout.HORIZONTAL)
    app_row.setGravity(Gravity.CENTER_VERTICAL)
    app_row.setPadding(_dp(context, 16), _dp(context, 14), _dp(context, 16), _dp(context, 6))
    page.addView(app_row, LinearLayout.LayoutParams(match, wrap))

    logo = TextView(context)
    logo.setText("福")
    logo.setTextSize(20)
    logo.setTextColor(_color("#FFFFFF"))
    logo.setGravity(Gravity.CENTER)
    logo.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
    logo.setBackground(_rounded(context, _ACCENT, 12))
    logo.setIncludeFontPadding(False)
    app_row.addView(logo, LinearLayout.LayoutParams(_dp(context, 46), _dp(context, 46)))

    name_box = LinearLayout(context)
    name_box.setOrientation(LinearLayout.VERTICAL)
    name_params = LinearLayout.LayoutParams(0, wrap, 1.0)
    name_params.leftMargin = _dp(context, 12)
    app_row.addView(name_box, name_params)

    name = TextView(context)
    name.setText("蚂蚁阿福")
    name.setTextSize(20)
    name.setTextColor(_color(_TITLE))
    name.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
    name.setIncludeFontPadding(False)
    name_box.addView(name, LinearLayout.LayoutParams(wrap, wrap))

    meta = TextView(context)
    meta.setText("\u2193 9217万  |  112MB")
    meta.setTextSize(12)
    meta.setTextColor(_color("#8A8A8E"))
    meta.setIncludeFontPadding(False)
    meta_params = LinearLayout.LayoutParams(wrap, wrap)
    meta_params.topMargin = _dp(context, 5)
    name_box.addView(meta, meta_params)

    desc = TextView(context)
    desc.setText("健康是福，健康的事就找…")
    desc.setTextSize(13)
    desc.setTextColor(_color("#3C3C43"))
    desc.setIncludeFontPadding(False)
    desc_params = LinearLayout.LayoutParams(wrap, wrap)
    desc_params.topMargin = _dp(context, 3)
    name_box.addView(desc, desc_params)

    install = TextView(context)
    install.setText("安装")
    install.setTextSize(15)
    install.setTextColor(_color("#FFFFFF"))
    install.setGravity(Gravity.CENTER)
    install.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
    install.setBackground(_rounded(context, _ACCENT, 18))
    install.setIncludeFontPadding(False)
    install.setPadding(_dp(context, 18), _dp(context, 7), _dp(context, 18), _dp(context, 7))
    app_row.addView(install, LinearLayout.LayoutParams(wrap, wrap))

    line = View(context)
    line.setBackgroundColor(_color("#F0F0F2"))
    line_params = LinearLayout.LayoutParams(match, max(1, _dp(context, 0.6)))
    line_params.setMargins(_dp(context, 16), _dp(context, 8), _dp(context, 16), 0)
    page.addView(line, line_params)

    detail = TextView(context)
    detail.setText("了解详情")
    detail.setTextSize(13)
    detail.setTextColor(_color(_ACCENT))
    detail.setTypeface(Typeface.DEFAULT, Typeface.BOLD)
    detail.setIncludeFontPadding(False)
    detail.setPadding(_dp(context, 16), _dp(context, 12), 0, 0)
    page.addView(detail, LinearLayout.LayoutParams(match, wrap))

    return page


def build_view(context):
    from android.view import Gravity, ViewGroup
    from android.widget import FrameLayout, LinearLayout

    match = ViewGroup.LayoutParams.MATCH_PARENT
    wrap = ViewGroup.LayoutParams.WRAP_CONTENT

    _style_window(context)

    state = {"digits": [], "dots": [], "grid": None}

    root = LinearLayout(context)
    root.setOrientation(LinearLayout.VERTICAL)
    root.setBackgroundColor(_color(_PAGE_BG))
    root.setLayoutParams(ViewGroup.LayoutParams(match, match))

    area = FrameLayout(context)
    root.addView(area, LinearLayout.LayoutParams(match, 0, 1.0))

    area.addView(_build_page(context), FrameLayout.LayoutParams(match, match))

    dialog_params = FrameLayout.LayoutParams(match, wrap)
    dialog_params.gravity = Gravity.BOTTOM | Gravity.CENTER_HORIZONTAL
    dialog_params.setMargins(_dp(context, 14), 0, _dp(context, 14), _dp(context, 12))
    area.addView(_build_dialog(context, state), dialog_params)

    root.addView(_build_keyboard(context, state), LinearLayout.LayoutParams(match, wrap))

    return root


def release_page(context=None):
    """Activity 销毁时调用；当前页面没有跨页状态需要解绑。"""
    pass


def shortcut_open(application_context, args="{}"):
    """ShortcutActionActivity 动作入口：打开 FeedbackActivity 的安全键盘演示页。"""
    try:
        label = "安全键盘"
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
        intent.setData(Uri.parse("xime://feature/ui_6pw_HONOR_137"))
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.putExtra("python_module", "ui_6pw_HONOR_137")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        return "error: %s: %s" % (type(exc).__name__, exc)
