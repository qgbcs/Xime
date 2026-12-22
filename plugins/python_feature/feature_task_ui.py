"""任务管理：纯 Python 原生页面，展示并操作 task_manager 里的全部任务。

参照 feature_dpm.py / feature_filebrowser.py / feature_midea.py 的约定：
- build_view 在 FeedbackActivity.onCreate 的主线程执行，只建 View；
- task_manager 的查询、运行、暂停、删除全部丢后台线程，结果用 _post 回主线程；
- 所有 JVM->Python 回调都包 try/except，异常只记日志，绝不穿透杀进程；
- 同一种接口的 dynamic_proxy 类全进程只建一次并缓存。

页面结构：
- 一级页：统计条 + 搜索/筛选 + 任务卡片列表（调度、运行统计、代码体量一览）；
- 二级页：单个任务的全部字段、最近结果、最近触发、最近历史与完整代码
  （任务代码可能上万字节，只在二级页整体展示，列表页只给字节数）。

桌面图标由 RpcUiController.createActionShortcut 固定，目标函数是 shortcut_open()。
"""
import json
import threading
import time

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

# 详情页字段分组：键 -> 中文标签；未列出的键统一落到「其它字段」，保证不漏。
_FIELD_GROUPS = (
    ("基本信息", (
        ("kind", "类型"), ("enabled", "启用"), ("group", "分组"),
        ("priority", "优先级"), ("tags", "标签"), ("gen", "代数"),
        ("version", "版本"), ("func", "执行函数"), ("template", "模板"),
        ("created", "创建时间"), ("updated", "更新时间"),
    )),
    ("调度", (
        ("interval", "间隔秒"), ("at", "定时"), ("cron", "cron"),
        ("events", "事件"), ("debounce", "去抖秒"),
        ("misfire_grace", "补跑宽限秒"), ("catchup", "补跑"),
        ("coalesce", "合并"), ("coalesce_mode", "合并方式"),
        ("dedupe", "去重秒"), ("idem", "幂等键"),
        ("persist_events", "事件持久化"), ("backend", "调度后端"),
        ("when", "条件 when"), ("schema", "校验 schema"),
        ("constraints", "约束 constraints"),
    )),
    ("执行 / 重试", (
        ("timeout", "超时秒"), ("retry", "重试次数"),
        ("retry_delay", "重试间隔秒"), ("retry_max_delay", "重试上限秒"),
        ("depends_on", "依赖任务"), ("then", "后置任务"),
    )),
    ("运行统计", (
        ("run_count", "运行次数"), ("fail_count", "失败次数"),
        ("timeout_count", "超时次数"), ("skip_count", "跳过次数"),
        ("consecutive_failures", "连续失败"), ("sched_fail_count", "排程失败"),
        ("total_ms", "累计耗时ms"), ("last_run", "上次运行"),
        ("last_status", "上次状态"), ("last_duration_ms", "上次耗时ms"),
        ("last_event", "上次事件"), ("last_attempt", "上次尝试"),
        ("last_skip_reason", "上次跳过原因"), ("next_epoch", "下次epoch"),
        ("next_time", "下次时间"), ("last_error", "上次错误"),
    )),
)

# 这些键在详情页有专门分组/卡片，不重复进「其它字段」
_COVERED_KEYS = ("id", "task_id", "code", "last_result", "last_payload")

# LocationEventMonitor 的 20 个 GPS/围栏/活动事件；其阈值是全局配置，不在任务字段里
_LOCATION_EVENTS = frozenset((
    "location_provider_enabled", "location_provider_disabled",
    "location_changed", "location_moved", "location_still",
    "location_first_fix", "location_lost", "location_accuracy_changed",
    "geofence_enter", "geofence_exit", "geofence_dwell",
    "activity_changed", "activity_started", "activity_stopped",
    "gnss_started", "gnss_first_fix", "gnss_stopped",
    "satellite_status_changed", "significant_motion", "distance_travelled",
))

# location_events.json 字段标签与单位（未列出的键仍会全部显示在下方）
_LOCATION_CONFIG_FIELDS = (
    ("move_meters", "移动触发阈值 move_meters", "m"),
    ("still_meters", "静止阈值 still_meters", "m"),
    ("still_seconds", "静止判定 still_seconds", "s"),
    ("lost_seconds", "丢失判定 lost_seconds", "s"),
    ("distance_travelled_interval_m", "累计里程步长", "m"),
    ("min_time_ms", "最小定位间隔", "ms"),
    ("min_distance_m", "最小定位距离", "m"),
    ("max_accuracy_m", "最大精度误差", "m"),
    ("accuracy_delta_m", "精度变化阈值", "m"),
    ("changed_min_ms", "位置变化节流", "ms"),
    ("tick_ms", "tick 间隔", "ms"),
    ("satellite_interval_ms", "卫星统计间隔", "ms"),
    ("providers", "定位 provider", ""),
    ("significant_motion", "显著运动传感器", ""),
    ("activity", "活动阈值 activity", ""),
    ("fences", "围栏 fences", ""),
)

# 常见位置事件的触发语义提示（对应全局阈值）
_LOCATION_EVENT_HINTS = {
    "location_moved": "location_moved：距上次触发锚点 ≥ max(move_meters, 两处精度和)",
    "location_still": "location_still：位移小于 still_meters 且持续 still_seconds",
    "location_lost": "location_lost：超过 lost_seconds 无有效定位",
    "location_accuracy_changed": "location_accuracy_changed：精度变化 ≥ accuracy_delta_m",
    "distance_travelled": "distance_travelled：累计位移每满 distance_travelled_interval_m 触发一次",
    "location_changed": "location_changed：受 min_time_ms / changed_min_ms 节流",
}

_KIND_LABEL = {
    "interval": "间隔", "cron": "cron", "daily": "每日",
    "at": "定时", "event": "事件",
}
_KIND_COLOR = {
    "interval": _ACCENT, "cron": "#7C3AED", "daily": "#0891B2",
    "at": _WARN, "event": _OK,
}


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
        Log.e("xime-task", detail[:500])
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


def _value_text(value):
    """字段值统一转成一行可读文本。"""
    if value is None:
        return "—"
    if value is True:
        return "是"
    if value is False:
        return "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        if not value:
            return "—"
        return ", ".join(_value_text(item) for item in value)
    if isinstance(value, dict):
        if not value:
            return "—"
        return _dump(value)
    text = str(value)
    return text if text.strip() else "—"


def _pretty(value):
    """长文本/字典：尽量格式化成多行 JSON，失败退回原文。"""
    if value is None:
        return ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
        except Exception:
            return str(value)
    text = str(value)
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        try:
            return json.dumps(json.loads(stripped), ensure_ascii=False,
                              indent=2, sort_keys=True)
        except Exception:
            return text
    return text


def _number_text(value):
    """数字去掉无意义的小数尾巴：100.0 -> 100。"""
    if isinstance(value, bool):
        return _value_text(value)
    if isinstance(value, (int, float)):
        try:
            number = float(value)
            if number == int(number):
                return str(int(number))
            return ("%g" % number)
        except Exception:
            return _value_text(value)
    return _value_text(value)


def _with_unit(value, unit):
    text = _number_text(value)
    if not unit or text == "—":
        return text
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return "%s %s" % (text, unit)
    return text


def _location_source_snapshot():
    """读取 LocationEventMonitor 的全局配置与运行态；失败只降级返回错误文本。"""
    try:
        from java import jclass
        cls = jclass("com.kingzcheung.xime.task.LocationEventMonitor")
        raw_config = cls.getConfig()
        raw_state = cls.getState()
        config = json.loads(raw_config) if raw_config else {}
        state = json.loads(raw_state) if raw_state else {}
        return config, state, None
    except BaseException as exc:
        return None, {}, "%s: %s" % (type(exc).__name__, exc)


def _schedule_text(task):
    """列表页一行调度摘要。"""
    kind = str(task.get("kind") or "")
    parts = []
    if task.get("interval") is not None:
        parts.append("每 %s 秒" % task.get("interval"))
    if task.get("cron"):
        parts.append("cron %s" % task.get("cron"))
    if task.get("at"):
        parts.append("%s %s" % ("每日" if kind == "daily" else "定时", task.get("at")))
    events = task.get("events") or []
    if events:
        head = ", ".join([str(item) for item in events[:4]])
        if len(events) > 4:
            head += " 等 %d 个" % len(events)
        parts.append("事件 " + head)
    if not parts:
        parts.append(kind or "无调度")
    return " · ".join(parts)


def _run_text(task):
    """列表页一行运行统计。"""
    items = ["跑 %s" % (task.get("run_count") or 0),
             "失败 %s" % (task.get("fail_count") or 0)]
    if task.get("timeout_count"):
        items.append("超时 %s" % task.get("timeout_count"))
    if task.get("last_run"):
        cost = task.get("last_duration_ms")
        items.append("上次 %s #%s%s" % (
            str(task.get("last_run"))[5:], task.get("last_status") or "?",
            "" if cost is None else " %sms" % cost))
    if task.get("next_time"):
        items.append("下次 %s" % str(task.get("next_time"))[5:])
    return " · ".join(items)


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


# ---------------------------------------------------------------- 视图工具

def _rounded(context, fill, radius_dp, stroke=None, stroke_dp=0):
    from android.graphics.drawable import GradientDrawable
    drawable = GradientDrawable()
    drawable.setShape(GradientDrawable.RECTANGLE)
    drawable.setColor(_color(fill))
    drawable.setCornerRadius(float(_dp(context, radius_dp)))
    if stroke is not None and stroke_dp:
        drawable.setStroke(_dp(context, stroke_dp), _color(stroke))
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


def _task_manager():
    import task_manager
    return task_manager


# ---------------------------------------------------------------- 页面

class _Page:
    def __init__(self, context):
        self.context = context
        self._closed = False
        self.tasks = {}
        self.order = []
        self.metrics = {}
        self.filter = "all"
        self.query = ""
        self.detail_id = None
        self.detail_task = {}
        self.detail_history = []
        self.detail_location = None
        self.detail_location_state = {}
        self.detail_location_error = None
        self.op_text = ""
        self._detail_token = 0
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
                        _dp(self.context, 12), _dp(self.context, 9))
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
        name.setLayoutParams(_lp(_dp(self.context, 96), -2))
        row.addView(name)
        text = self._text(value, 12, _INK)
        text.setTextIsSelectable(True)
        text.setLayoutParams(_lp(0, -2, 1.0))
        row.addView(text)
        return row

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
        bar.setBackgroundColor(_color(_BAR_BG))
        bar.setPadding(_dp(context, 12), 0, _dp(context, 12), 0)
        root.addView(bar, _lp(-1, _dp(context, 48)))

        title = self._text("任务管理", 17, _INK, True)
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

        # 搜索 + 刷新 + 筛选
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
        self.search.setHint("搜索 id / 分组 / 事件 / 函数")
        self.search.setTextSize(13.0)
        self.search.setTextColor(_color(_INK))
        self.search.setHintTextColor(_color(_MUTED))
        self.search.setSingleLine(True)
        self.search.setBackground(_rounded(context, _SOFT, 9))
        self.search.setPadding(_dp(context, 10), _dp(context, 4),
                               _dp(context, 10), _dp(context, 4))
        self.search.addTextChangedListener(_watcher_class()(self._on_query))
        search_row.addView(self.search, _lp(0, _dp(context, 38), 1.0))

        self.btn_refresh = self._text("刷新", 13, _ACCENT, True)
        self.btn_refresh.setGravity(17)
        self.btn_refresh.setBackground(_rounded(context, _SOFT, 9))
        self.btn_refresh.setOnClickListener(_click_class()(self.reload))
        self.btn_refresh.setClickable(True)
        refresh_params = _lp(_dp(context, 54), _dp(context, 38))
        refresh_params.setMargins(_dp(context, 6), 0, 0, 0)
        search_row.addView(self.btn_refresh, refresh_params)

        filters = self._row(6)
        tools.addView(filters)
        self.filter_buttons = {}
        for key, label in (("all", "全部"), ("enabled", "启用"),
                           ("disabled", "暂停"), ("running", "有运行记录")):
            button = self._button(label, lambda k=key: self.set_filter(k),
                                  size=12, height=32)
            self.filter_buttons[key] = button
            filters.addView(button)

        # 列表（一级页内容）
        self.list_scroll = ScrollView(context)
        self.list_scroll.setBackgroundColor(_color(_PAGE_BG))
        box = LinearLayout(context)
        box.setOrientation(LinearLayout.VERTICAL)
        box.setPadding(_dp(context, 10), 0, _dp(context, 10), _dp(context, 12))
        self.list_scroll.addView(box, _lp(-1, -2))
        self.list_box = box

        # 内容容器：一级页放列表，二级页整体替换成详情
        container = LinearLayout(context)
        container.setOrientation(LinearLayout.VERTICAL)
        container.addView(self.list_scroll, _lp(-1, 0, 1.0))
        root.addView(container, _lp(-1, 0, 1.0))
        self.container = container

        # 底部状态条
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
        """把返回键挂到内容根视图：二级页时先回列表，否则交给 Activity。"""
        try:
            listener = _key_class()(self._on_key)
            self.root.setFocusable(True)
            self.root.setFocusableInTouchMode(True)
            self.root.setOnKeyListener(listener)
            self.root.requestFocus()
            self.search.setOnKeyListener(listener)
        except Exception as error:
            _log("install back handler", error)
        # API 33+ 手势返回：注册系统 Back 回调，避免 Activity 直接 finish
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
        except Exception as error:
            _log("key handler", error)
        return False

    def handle_back(self):
        if self.detail_id:
            self.close_detail()
            return
        try:
            self.context.finish()
        except Exception as error:
            _log("finish", error)

    # ---------------- 数据加载
    def reload(self):
        """后台读任务列表与运行指标，回主线程重画列表。"""
        if self._closed:
            return
        self._set_status("加载中…", _MUTED)

        def worker():
            tasks, metrics, error = {}, {}, None
            try:
                tm = _task_manager()
                data = tm.list_tasks(page_size=0)
                if isinstance(data, dict):
                    tasks = data
                metrics = tm.metrics() or {}
            except BaseException as exc:
                error = "%s: %s" % (type(exc).__name__, exc)

            def apply():
                if self._closed:
                    return
                if error:
                    self.chip_summary.setText("读取失败")
                    self._set_status("读取失败：" + error[:160], _BAD)
                    return
                self.tasks = tasks
                self.metrics = metrics
                self.order = sorted(
                    self.tasks,
                    key=lambda tid: (-int((self.tasks.get(tid) or {}).get("priority") or 0), tid))
                self.render_list()

            _post(apply)

        threading.Thread(target=worker, name="task-reload", daemon=True).start()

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

    def _match(self, tid, task):
        if self.filter == "enabled" and not task.get("enabled", True):
            return False
        if self.filter == "disabled" and task.get("enabled", True):
            return False
        if self.filter == "running" and not (task.get("run_count") or 0):
            return False
        if not self.query:
            return True
        haystack = " ".join([
            str(tid), str(task.get("group") or ""), str(task.get("func") or ""),
            str(task.get("kind") or ""),
            " ".join([str(item) for item in (task.get("events") or [])]),
        ]).lower()
        return self.query in haystack

    # ---------------- 一级页渲染
    def render_list(self):
        if self._closed or self.detail_id:
            return
        try:
            box = self.list_box
            box.removeAllViews()
            rows = [(tid, self.tasks[tid]) for tid in self.order
                    if isinstance(self.tasks.get(tid), dict) and self._match(tid, self.tasks[tid])]
            total = len(self.tasks)
            enabled = sum(1 for item in self.tasks.values()
                          if isinstance(item, dict) and item.get("enabled", True))
            counters = (self.metrics or {}).get("counters") or {}
            self.chip_summary.setText("%d 个任务 · 启用 %d · 累计运行 %s" % (
                total, enabled, counters.get("runs", 0)))
            self._refresh_filter_style()
            if not rows:
                hint = self._text("没有匹配的任务", 13, _MUTED)
                hint.setGravity(17)
                hint.setPadding(0, _dp(self.context, 28), 0, 0)
                box.addView(hint)
                self._set_status("共 %d 个任务，当前筛选 0 个" % total, _MUTED)
                return
            for tid, task in rows:
                box.addView(self._task_card(tid, task))
            self._set_status("共 %d 个任务，显示 %d 个 · 点卡片看全部详情，长按可直接运行"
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

    def _task_card(self, tid, task):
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
        card.setOnClickListener(_click_class()(lambda: self.open_detail(tid)))
        card.setOnLongClickListener(_long_click_class()(lambda: self._long_press(tid)))

        head = LinearLayout(context)
        head.setOrientation(LinearLayout.HORIZONTAL)
        head.setGravity(Gravity.CENTER_VERTICAL)
        card.addView(head)

        name = self._text(tid, 15, _INK, True)
        head.addView(self._spacer(name))

        kind = str(task.get("kind") or "")
        if kind:
            head.addView(self._chip(_KIND_LABEL.get(kind, kind),
                                    _KIND_COLOR.get(kind, _MUTED)))

        enabled = bool(task.get("enabled", True))
        head.addView(self._chip("启用" if enabled else "暂停", _OK if enabled else _MUTED))

        arrow = self._text("›", 18, _MUTED)
        arrow.setPadding(_dp(context, 6), 0, 0, 0)
        head.addView(arrow)

        sched = self._text(_schedule_text(task), 11, _MUTED)
        sched.setPadding(0, _dp(context, 3), 0, 0)
        card.addView(sched)

        run = self._text(_run_text(task), 11, _MUTED)
        run.setPadding(0, _dp(context, 2), 0, 0)
        card.addView(run)

        meta = ["代码 %s B" % (task.get("code_bytes") or 0)]
        if task.get("func"):
            meta.append("函数 %s" % task.get("func"))
        if task.get("group"):
            meta.append("分组 %s" % task.get("group"))
        if task.get("priority"):
            meta.append("优先级 %s" % task.get("priority"))
        if task.get("depends_on"):
            meta.append("依赖 %d" % len(task.get("depends_on") or []))
        if task.get("then"):
            meta.append("后置 %d" % len(task.get("then") or []))
        extra = self._text(" · ".join(meta), 10.5,
                           _BAD if task.get("last_error") else _MUTED)
        extra.setPadding(0, _dp(context, 2), 0, 0)
        card.addView(extra)
        return card

    def _long_press(self, tid):
        """长按卡片：确认后立即运行一次。"""
        _confirm(self.context, "运行一次", "立即执行任务 %s？" % tid,
                 lambda: self._run_task(tid), "运行")

    # ---------------- 二级页（详情）
    def open_detail(self, tid):
        if self.detail_id != tid:
            self.op_text = ""
        self.detail_id = tid
        self.detail_task = self.tasks.get(tid) or {}
        self.detail_history = []
        self.detail_location = None
        self.detail_location_state = {}
        self.detail_location_error = None
        self._detail_token += 1
        token = self._detail_token
        self._set_main_chrome(False)
        self.render_detail()

        def worker():
            task, history, error = {}, [], None
            loc_cfg, loc_state, loc_error = None, {}, None
            try:
                tm = _task_manager()
                payload = tm.get_task(tid, include_code=True) or {}
                if isinstance(payload, dict) and isinstance(payload.get("task"), dict):
                    task = payload["task"]
                elif isinstance(payload, dict) and payload.get("ok"):
                    task = payload
                else:
                    error = _dump(payload)[:200]
                try:
                    hist = tm.history(tid, 12) or {}
                    history = hist.get("entries") or []
                except BaseException as exc:
                    _log("history", exc)
                task_events = set(str(item) for item in (task.get("events") or []))
                if task_events & _LOCATION_EVENTS:
                    loc_cfg, loc_state, loc_error = _location_source_snapshot()
            except BaseException as exc:
                error = "%s: %s" % (type(exc).__name__, exc)

            def apply():
                if self._closed or self.detail_id != tid or self._detail_token != token:
                    return
                if error:
                    self._fill_detail_error(error)
                    return
                self.detail_task = task
                self.detail_history = history
                self.detail_location = loc_cfg
                self.detail_location_state = loc_state or {}
                self.detail_location_error = loc_error
                self.render_detail()

            _post(apply)

        threading.Thread(target=worker, name="task-detail", daemon=True).start()

    def close_detail(self):
        self.detail_id = None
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

    def _fill_detail_error(self, error):
        view = self._new_detail_view()
        if view is None:
            return
        view.addView(self._detail_bar(self.detail_id))
        text = self._text("读取任务详情失败：\n" + str(error), 12, _BAD)
        text.setPadding(_dp(self.context, 14), _dp(self.context, 12),
                        _dp(self.context, 14), _dp(self.context, 12))
        view.addView(text)

    def _detail_bar(self, tid):
        from android.widget import LinearLayout

        context = self.context
        inset = _status_inset(context)
        bar = LinearLayout(context)
        bar.setOrientation(LinearLayout.HORIZONTAL)
        bar.setBackgroundColor(_color(_BAR_BG))
        bar.setPadding(_dp(context, 4), inset, _dp(context, 10), 0)
        bar.setLayoutParams(_lp(-1, _dp(context, 48) + inset))

        back = self._text("←", 21, _INK, True)
        back.setGravity(17)
        back.setLayoutParams(_lp(_dp(context, 40), -1))
        back.setOnClickListener(_click_class()(self.close_detail))
        bar.addView(back)

        title = self._text(tid, 15, _INK, True)
        title.setSingleLine(True)
        title.setPadding(_dp(context, 4), 0, _dp(context, 6), 0)
        bar.addView(self._spacer(title))

        enabled = bool(self.detail_task.get("enabled", True))
        bar.addView(self._chip("启用" if enabled else "暂停", _OK if enabled else _MUTED))
        return bar

    def render_detail(self):
        if self._closed or not self.detail_id:
            return
        try:
            from android.widget import ScrollView
            task = self.detail_task or {}
            tid = self.detail_id
            view = self._new_detail_view()
            if view is None:
                return
            view.addView(self._detail_bar(tid))

            # 操作栏
            actions = self._row(6)
            actions.setBackgroundColor(_color(_BAR_BG))
            actions.setPadding(_dp(self.context, 10), _dp(self.context, 4),
                               _dp(self.context, 10), _dp(self.context, 8))
            actions.addView(self._button("运行一次", lambda: self._run_task(tid),
                                         _ACCENT, "#FFFFFF"))
            if task.get("enabled", True):
                actions.addView(self._button("暂停", lambda: self._set_enabled(tid, False),
                                             _SOFT, _WARN))
            else:
                actions.addView(self._button("恢复", lambda: self._set_enabled(tid, True),
                                             _SOFT, _OK))
            actions.addView(self._button("复制代码", lambda: self._copy_code(tid)))
            actions.addView(self._button("删除", lambda: self._remove(tid), _SOFT, _BAD))
            view.addView(actions)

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

            overview = self._section("概览", "字段与 task_manager.get_task() 完全一致")
            overview.addView(self._field_row("任务 id", tid))
            overview.addView(self._field_row("类型", "%s（%s）" % (
                _KIND_LABEL.get(str(task.get("kind")), task.get("kind") or "—"),
                task.get("kind") or "—")))
            overview.addView(self._field_row("调度", _schedule_text(task)))
            overview.addView(self._field_row("状态", "启用" if task.get("enabled", True) else "暂停"))
            overview.addView(self._field_row("运行", _run_text(task)))
            code_text = str(task.get("code") or "")
            overview.addView(self._field_row("代码体量", "%d 字节 / %d 行" % (
                len(code_text), len(code_text.splitlines()))))
            body.addView(overview)

            for title, rows in self._group_rows(task):
                card = self._section(title, "%d 个字段" % len(rows))
                for label, value in rows:
                    card.addView(self._field_row(label, _value_text(value)))
                body.addView(card)

            self._render_event_sources(body, task)

            result_text = _pretty(task.get("last_result"))
            if result_text:
                card = self._section("最近结果 last_result",
                                     "%d 字符（可能被 task_manager 截断）" % len(result_text))
                card.addView(self._mono_block(result_text))
                body.addView(card)

            payload = task.get("last_payload")
            if payload not in (None, {}, []):
                card = self._section("最近触发 last_payload")
                card.addView(self._mono_block(_pretty(payload)))
                body.addView(card)

            card = self._section("最近历史", "task_manager.history() 最多 12 条")
            if self.detail_history:
                card.addView(self._mono_block(self._history_text(), _MUTED))
            else:
                empty = self._text("（暂无历史记录）", 11, _MUTED)
                empty.setPadding(0, _dp(self.context, 4), 0, 0)
                card.addView(empty)
            body.addView(card)

            card = self._section("完整代码", "%d 字节 / %d 行%s" % (
                len(code_text), len(code_text.splitlines()),
                "" if code_text else "（该任务调用已注册函数，无内联代码）"))
            if code_text:
                card.addView(self._mono_block(code_text))
            else:
                card.addView(self._text("func = %s" % _value_text(task.get("func")),
                                        12, _INK, mono=True))
            body.addView(card)
        except Exception as error:
            _log("render detail", error)

    def _render_event_sources(self, body, task):
        """展示任务订阅事件的外部事件源配置（如 LocationEventMonitor 全局阈值）。

        任务定义里只有事件名，像 location_moved 的 100m 属于全局配置
        files/location_events.json，不在 task_manager.get_task() 字段中，
        所以必须单独从事件源读取，避免详情页看起来少了参数。
        """
        events = [str(item) for item in (task.get("events") or []) if item]
        if not events:
            return
        location_events = [item for item in events if item in _LOCATION_EVENTS]
        if not location_events:
            return
        card = self._section(
            "事件源配置 · 位置事件（全局）",
            "LocationEventMonitor 全局参数，同一事件的所有订阅任务共享；任务本身不保存阈值")
        if self.detail_location_error:
            card.addView(self._field_row("读取失败", self.detail_location_error))
            body.addView(card)
            return
        config = self.detail_location or {}
        state = self.detail_location_state or {}
        if state:
            card.addView(self._field_row(
                "监听状态", "运行中" if state.get("running") else "未运行"))
            subscribed = state.get("subscribed") or []
            card.addView(self._field_row(
                "已订阅", "、".join(str(item) for item in subscribed) or "—"))
            if state.get("pending") is not None:
                card.addView(self._field_row("待发队列", "%s 条" % state.get("pending")))
        for event_name in location_events:
            hint = _LOCATION_EVENT_HINTS.get(event_name)
            if hint:
                view = self._text(hint, 11, _MUTED)
                view.setPadding(0, _dp(self.context, 4), 0, 0)
                card.addView(view)
        if not config:
            card.addView(self._field_row("配置", "（未读到位置事件配置）"))
            body.addView(card)
            return
        covered = set()
        for key, label, unit in _LOCATION_CONFIG_FIELDS:
            covered.add(key)
            if key in config:
                card.addView(self._field_row(label, _with_unit(config.get(key), unit)))
        for key in sorted(config):
            if key not in covered:
                card.addView(self._field_row(str(key), _value_text(config.get(key))))
        body.addView(card)

    def _new_body(self):
        from android.widget import LinearLayout
        body = LinearLayout(self.context)
        body.setOrientation(LinearLayout.VERTICAL)
        body.setPadding(_dp(self.context, 10), 0, _dp(self.context, 10), _dp(self.context, 14))
        body.setLayoutParams(_lp(-1, -2))
        return body

    def _history_text(self):
        lines = []
        for entry in reversed(self.detail_history):
            if not isinstance(entry, dict):
                lines.append(str(entry))
                continue
            cost = entry.get("duration_ms")
            lines.append("%s  %s  %s  %s" % (
                entry.get("time") or entry.get("ts") or "",
                entry.get("status") or "", entry.get("event") or "",
                "-" if cost is None else "%sms" % cost))
            output = entry.get("output")
            if output:
                lines.append("    " + str(output).replace("\n", "\n    ")[:600])
            if entry.get("error"):
                lines.append("    错误: " + str(entry.get("error"))[:600])
        return "\n".join(lines)

    def _group_rows(self, task):
        """按固定分组输出字段；未列入分组的键补到「其它字段」，保证详情完整。"""
        covered = set(_COVERED_KEYS)
        groups = []
        for title, fields in _FIELD_GROUPS:
            rows = []
            for key, label in fields:
                covered.add(key)
                if key in task:
                    rows.append((label, task.get(key)))
            groups.append((title, rows))
        others = [(key, task[key]) for key in sorted(task) if key not in covered]
        groups.append(("其它字段", others))
        return [item for item in groups if item[1]]

    # ---------------- 操作
    def _show_detail_result(self, op, payload):
        text = "%s %s → %s" % (_now_text(), op, _dump(payload))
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
        self._set_status("%s %s" % (_now_text(), op), _OK if ok else _BAD)

    def _call(self, op, fn, *args):
        """后台执行一次 task_manager 调用；异常收敛成 {ok:False,error}。"""
        try:
            payload = fn(*args)
        except BaseException as exc:
            payload = {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc),
                       "op": op}
        if not isinstance(payload, dict):
            payload = {"ok": True, "result": payload}
        return payload

    def _run_task(self, tid):
        def worker():
            payload = self._call("run_now", _task_manager().run_now, tid)

            def apply():
                if self._closed:
                    return
                if self.detail_id == tid:
                    self._show_detail_result("run_now", payload)
                self.reload()

            _post(apply)

        threading.Thread(target=worker, name="task-run", daemon=True).start()

    def _set_enabled(self, tid, enabled):
        def worker():
            tm = _task_manager()
            fn = tm.resume_task if enabled else tm.pause_task
            payload = self._call("resume_task" if enabled else "pause_task", fn, tid)

            def apply():
                if self._closed:
                    return
                if self.detail_id == tid:
                    self._show_detail_result("resume" if enabled else "pause", payload)
                    self.open_detail(tid)
                self.reload()

            _post(apply)

        threading.Thread(target=worker, name="task-toggle", daemon=True).start()

    def _remove(self, tid):
        def go():
            def worker():
                payload = self._call("remove_task", _task_manager().remove_task, tid)

                def apply():
                    if self._closed:
                        return
                    if isinstance(payload, dict) and payload.get("ok", True):
                        self.close_detail()
                        self._set_status("%s 已删除 %s" % (_now_text(), tid), _OK)
                    elif self.detail_id == tid:
                        self._show_detail_result("remove_task", payload)

                _post(apply)

            threading.Thread(target=worker, name="task-remove", daemon=True).start()

        _confirm(self.context, "删除任务",
                 "删除 %s 后其代码与调度一并移除，确定？" % tid, go, "删除")

    def _copy_code(self, tid):
        text = str((self.detail_task or {}).get("code") or "")

        def apply():
            try:
                if not text:
                    _toast(self.context, "该任务没有内联代码")
                    return
                from android.content import ClipData, Context
                manager = self.context.getSystemService(Context.CLIPBOARD_SERVICE)
                manager.setPrimaryClip(ClipData.newPlainText("task %s" % tid, text))
                if self.detail_id == tid:
                    self._show_detail_result("复制代码", {"ok": True, "bytes": len(text)})
            except Exception as error:
                _log("copy code", error)
                _toast(self.context, "复制失败：" + str(error)[:60])

        _post(apply)

    def dispose(self):
        self._closed = True
        self.detail_id = None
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
    """桌面图标目标：后台线程拉起 FeedbackActivity 的 feature_task_ui 页面。

    ShortcutActionActivity 调用签名是 func(applicationContext, argsJson)，没有 Activity，
    所以必须自己拼 Intent 并加 FLAG_ACTIVITY_NEW_TASK。
    """
    try:
        label = "任务"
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
        intent.setData(Uri.parse("xime://feature/feature_task_ui"))
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK)
                        | int(Intent.FLAG_ACTIVITY_MULTIPLE_TASK))
        intent.putExtra("python_module", "feature_task_ui")
        intent.putExtra("python_module_label", label)
        application_context.startActivity(intent)
        return "opened"
    except BaseException as exc:
        _log("shortcut_open", exc)
        return "error: %s: %s" % (type(exc).__name__, exc)


def status():
    """RPC：只读任务总览，便于自动化核对。"""
    try:
        tm = _task_manager()
        tasks = tm.list_tasks(page_size=0) or {}
        ids = sorted(tasks) if isinstance(tasks, dict) else []
        return json.dumps({"ok": True, "ids": ids, "metrics": tm.metrics() or {}},
                          ensure_ascii=False)[:4000]
    except BaseException as exc:
        return json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)


def task_detail(task_id):
    """RPC：读取单个任务的完整详情（含代码）。"""
    try:
        return json.dumps(_task_manager().get_task(str(task_id), include_code=True),
                          ensure_ascii=False)
    except BaseException as exc:
        return json.dumps({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)},
                          ensure_ascii=False)
